"""Immutable forecast runs and compact, independent observation storage."""

import json
import sqlite3
import zlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .const import SLOT_SECONDS

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts (
    id INTEGER PRIMARY KEY,
    created_ms INTEGER NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS forecast_date ON forecasts(day, kind, id);
CREATE INDEX IF NOT EXISTS forecast_created ON forecasts(created_ms);
CREATE UNIQUE INDEX IF NOT EXISTS forecast_pin
    ON forecasts(day, kind) WHERE kind != 'rolling';
CREATE TABLE IF NOT EXISTS observations (
    tick INTEGER PRIMARY KEY, payload BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS model_training (
    timestamp INTEGER PRIMARY KEY, payload BLOB NOT NULL
);
"""


def _encode(data: dict) -> bytes:
    return zlib.compress(
        json.dumps(data, separators=(",", ":"), allow_nan=False).encode(), 3
    )


def _decode(data: bytes) -> dict:
    return json.loads(zlib.decompress(data))


def time_ms(value: datetime) -> int:
    """Serialize aware timestamps without losing the partial first interval."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("An aware timestamp is required")
    return round(value.timestamp() * 1000)


class Archive:
    """Manage a versioned SQLite file, with short transactions on executor threads."""

    def __init__(self, path: str | Path, retention: int) -> None:
        self.path = Path(path)
        self.retention = retention
        self._last_prune_day = -1

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self) -> None:
        """Create tables and let SQLite reclaim freed pages at later commits."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA auto_vacuum=FULL")
            db.executescript(SCHEMA)

    def prune(self, now: datetime) -> None:
        seconds = time_ms(now) // 1000
        if seconds // 86400 == self._last_prune_day:
            return
        cutoff = seconds - self.retention * 86400
        with self._connection() as db:
            db.execute("DELETE FROM forecasts WHERE created_ms < ?", (1000 * cutoff,))
            db.execute("DELETE FROM observations WHERE tick < ?", (cutoff,))
            db.execute("DELETE FROM model_training WHERE timestamp < ?", (cutoff,))
        self._last_prune_day = seconds // 86400

    def append(self, now: datetime, day: str, kind: str, payload: dict) -> None:
        """Append a rolling run or pin only the first forecast of a given kind/day."""
        self.prune(now)
        with self._connection() as db:
            db.execute(
                "INSERT INTO forecasts(created_ms, day, kind, payload) VALUES (?, ?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                (time_ms(now), day, kind, _encode(payload)),
            )

    def save_actuals(self, values: dict[int, dict]) -> None:
        """Update only observations, retaining earlier valid values across Recorder gaps."""
        if not values:
            return
        with self._connection() as db:
            old = dict(
                db.execute(
                    "SELECT tick,payload FROM observations WHERE tick BETWEEN ? AND ?",
                    (min(values), max(values)),
                )
            )
            updates = []
            for tick, measured in values.items():
                previous = _decode(old[tick]) if tick in old else {}
                merged = {**previous, **measured}
                merged["rooms"] = {
                    **previous.get("rooms", {}),
                    **measured.get("rooms", {}),
                }
                if merged != previous:
                    updates.append((tick, _encode(merged)))
            db.executemany("INSERT OR REPLACE INTO observations VALUES (?, ?)", updates)

    def published_prices(self, first: str, last: str) -> dict[str, float]:
        """Get original tariffs for backfilled measurements after an outage."""
        with self._connection() as db:
            return {
                str(tick_ms // 1000): price
                for (data,) in db.execute(
                    "SELECT payload FROM forecasts WHERE kind='tariff_publication' AND day BETWEEN ? AND ?",
                    (first, last),
                )
                for tick_ms, price in _decode(data)["tariffs"]
            }

    def observations(self, start: int, end: int) -> dict[int, dict]:
        """Get archived measurements without requiring a Recorder query."""
        with self._connection() as db:
            return {
                tick: _decode(data)
                for tick, data in db.execute(
                    "SELECT tick,payload FROM observations WHERE tick>=? AND tick<?",
                    (start, end),
                )
            }

    def observed_setpoints(self, start: int, end: int) -> dict[int, dict]:
        """Get stable, recorded setpoints for the elapsed part of today's chart."""
        return {
            tick: data.get("targets", {})
            for tick, data in self.observations(start, end).items()
        }

    def save_training(self, now: datetime, report: dict) -> None:
        """Save compact model evolution independently from Recorder."""
        with self._connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO model_training VALUES (?, ?)",
                (int(now.timestamp()), _encode(report)),
            )

    def training_series(self, start: int, end: int) -> list[dict]:
        """Get the most recent report of each UTC hour in the requested period."""
        with self._connection() as db:
            return [
                {"timestamp_ms": timestamp * 1000, **_decode(payload)}
                for timestamp, payload in db.execute(
                    "SELECT timestamp,payload FROM model_training WHERE timestamp IN "
                    "(SELECT MAX(timestamp) FROM model_training WHERE timestamp>=? AND timestamp<? "
                    "GROUP BY timestamp / 3600) ORDER BY timestamp",
                    (start, end),
                )
            ]

    def latest_actual(self) -> int | None:
        with self._connection() as db:
            return db.execute("SELECT MAX(tick) FROM observations").fetchone()[0]

    def _run(self, row) -> dict:
        run_id, created, day, kind, data = row
        return {
            **_decode(data),
            "id": run_id,
            "created_ms": created,
            "day": day,
            "kind": kind,
        }

    def run(self, run_id: int) -> dict | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT id,created_ms,day,kind,payload FROM forecasts WHERE id=?",
                (run_id,),
            ).fetchone()
        return self._run(row) if row else None

    def runs(self, day: str, before_id: int = 2**63 - 1) -> list[dict]:
        """List run metadata in pages of 100 without decompressing the plans."""
        with self._connection() as db:
            return [
                dict(zip(("id", "created_ms", "day", "kind"), row, strict=True))
                for row in db.execute(
                    "SELECT id,created_ms,day,kind FROM forecasts WHERE day=? AND id<? ORDER BY id DESC LIMIT 100",
                    (day, before_id),
                )
            ]

    def reference(self, day: str) -> dict | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT id,created_ms,day,kind,payload FROM forecasts WHERE day=? "
                "AND kind IN ('day_ahead','day_ahead_partial','rolling') ORDER BY kind,id LIMIT 1",
                (day,),
            ).fetchone()
        return self._run(row) if row else None

    def comparison(self, days: list[tuple[str, int, int]]) -> list[dict]:
        """Join fixed reference forecasts to observed quarter-hours."""
        if not days:
            return []
        with self._connection() as db:
            observations = dict(
                db.execute(
                    "SELECT tick,payload FROM observations WHERE tick>=? AND tick<?",
                    (days[0][1], days[-1][2]),
                )
            )
            result = []
            for day, start, end in days:
                row = db.execute(
                    "SELECT id,created_ms,day,kind,payload FROM forecasts WHERE day=? "
                    "AND kind IN ('day_ahead','day_ahead_partial','rolling') ORDER BY kind,id LIMIT 1",
                    (day,),
                ).fetchone()
                run = self._run(row) if row else None
                plan = (
                    {}
                    if run is None
                    else {
                        item["start_ms"] // 1000: item
                        for item in run["steps"]
                        if item["start_ms"] >= start * 1000
                        and item["end_ms"] <= end * 1000
                    }
                )
                zone_ids = [zone["id"] for zone in run["zones"]] if run else []
                for tick in range(start, end, SLOT_SECONDS):
                    forecast = plan.get(tick)
                    measured = (
                        _decode(observations[tick]) if tick in observations else {}
                    )
                    if not forecast and not measured:
                        continue
                    full = (
                        forecast
                        and forecast["start_ms"] <= tick * 1000 + 1
                        and forecast["end_ms"] == (tick + SLOT_SECONDS) * 1000
                    )
                    result.append(
                        {
                            "day": day,
                            "start_ms": tick * 1000,
                            "end_ms": (tick + SLOT_SECONDS) * 1000,
                            "pred_rooms": dict(
                                zip(zone_ids, forecast["rooms"], strict=True)
                            )
                            if forecast
                            else {},
                            "actual_rooms": measured.get("rooms", {}),
                            "pred_targets": dict(
                                zip(zone_ids, forecast["targets"], strict=True)
                            )
                            if forecast
                            else {},
                            "actual_targets": measured.get("targets", {}),
                            "pred_energy": forecast["energy"] if full else None,
                            "phase": forecast.get("reason") if forecast else None,
                            "price": forecast.get("price") if forecast else None,
                            "actual_energy": measured.get("energy"),
                            "pred_cost": forecast["tariff_cost"] if full else None,
                            "actual_cost": measured.get("cost"),
                        }
                    )
        return result

    @staticmethod
    def remove(path: str | Path) -> None:
        Path(path).unlink(missing_ok=True)
