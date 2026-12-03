"""Regression cases for immutable history, DST timestamps and error metrics."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.smart_heat_optimizer.archive import Archive, time_ms
from custom_components.smart_heat_optimizer.validation import needs_refit, validate


def _plan(start, temperature=21, target=21, energy=0.5):
    return {
        "zones": [{"id": "climate.living"}],
        "steps": [
            {
                "start_ms": time_ms(start),
                "end_ms": time_ms(start.astimezone(UTC) + timedelta(minutes=15)),
                "rooms": [temperature],
                "targets": [target],
                "energy": energy,
                "tariff_cost": energy * 0.4,
            }
        ],
    }


def test_recalculations_and_first_full_day_ahead_survive_restart(tmp_path):
    path = tmp_path / "archive.sqlite"
    archive = Archive(path, 90)
    archive.initialize()
    start = datetime(2026, 12, 3, 0, tzinfo=UTC)
    created = start - timedelta(hours=12)
    archive.append(created, "2026-12-03", "day_ahead", _plan(start))
    archive.append(
        created + timedelta(minutes=15), "2026-12-03", "day_ahead", _plan(start, 23)
    )
    archive.append(start, "2026-12-03", "rolling", _plan(start, 22))
    archive.append(start, "2026-12-03", "rolling", _plan(start, 24))

    restored = Archive(path, 90)
    restored.initialize()
    runs = restored.runs("2026-12-03")
    assert len({run["id"] for run in runs}) == 3
    assert {run["created_ms"] for run in runs} == {time_ms(start), time_ms(created)}
    assert restored.reference("2026-12-03")["steps"][0]["rooms"] == [21]
    assert restored.run(runs[0]["id"])["steps"][0]["rooms"] == [24]
    assert restored.runs("2026-12-03", before_id=runs[0]["id"]) == runs[1:]


def test_dst_fold_and_partial_slot_are_stored_without_rebucketing(tmp_path):
    zone = ZoneInfo("Europe/Amsterdam")
    first = datetime(2026, 10, 25, 2, 0, 0, 325_000, tzinfo=zone)
    second = first.replace(fold=1)
    assert time_ms(second) - time_ms(first) == 3_600_000
    with pytest.raises(ValueError):
        time_ms(first.replace(tzinfo=None))
    archive = Archive(tmp_path / "dst.sqlite", 90)
    archive.initialize()
    archive.append(first, "2026-10-25", "rolling", _plan(first))
    archive.append(second, "2026-10-25", "rolling", _plan(second))
    for run in archive.runs("2026-10-25"):
        step = archive.run(run["id"])["steps"][0]
        assert step["start_ms"] == run["created_ms"]
        assert step["end_ms"] - step["start_ms"] == 900_000


def test_prune_removes_expired_forecasts_and_observations(tmp_path):
    archive = Archive(tmp_path / "expiry.sqlite", 30)
    archive.initialize()
    old = datetime(2026, 5, 1, tzinfo=UTC)
    new = old + timedelta(days=31)
    archive.append(old, "2026-05-01", "rolling", _plan(old))
    archive.save_actuals({int(old.timestamp()): {"energy": 0.4}})
    archive.append(new, "2026-06-01", "rolling", _plan(new))
    assert archive.reference("2026-05-01") is None
    assert archive.latest_actual() is None
    assert archive.reference("2026-06-01") is not None


def test_observations_are_joined_without_rewriting_forecasts(tmp_path):
    archive = Archive(tmp_path / "validation.sqlite", 90)
    archive.initialize()
    start = datetime(2026, 12, 2, tzinfo=UTC)
    tick = int(start.timestamp())
    data = _plan(start, 22)
    data["steps"] += _plan(start + timedelta(minutes=15), 20)["steps"]
    archive.append(start - timedelta(hours=3), "2026-12-02", "day_ahead", data)
    archive.save_actuals(
        {
            tick: {
                "rooms": {"climate.living": 20},
                "targets": {"climate.living": 21},
                "energy": 0.4,
                "cost": 0.16,
            },
            tick + 900: {
                "rooms": {"climate.living": 21},
                "targets": {"climate.living": 19},
                "energy": 0.8,
                "cost": 0.32,
            },
        }
    )
    archive.save_actuals({tick: {"rooms": {}}})
    rows = archive.comparison([("2026-12-02", tick, tick + 1800)])
    scores = validate(rows)
    room = scores["temperature"]["climate.living"]
    assert room == {
        "count": 2,
        "mae": 1.5,
        "rmse": 1.5811,
        "bias": 0.5,
        "percent": None,
    }
    assert scores["energy"]["percent"] == pytest.approx(-16.67)
    assert scores["cost"]["percent"] == pytest.approx(-16.67)
    assert validate(rows, applied_only=True)["energy"]["count"] == 1
    assert needs_refit(validate(rows * 9, applied_only=True)) is False
    assert needs_refit(validate(rows * 16, applied_only=True)) is True
    assert archive.reference("2026-12-02")["steps"] == data["steps"]


def test_training_history_is_compact_and_does_not_change_forecasts(tmp_path):
    archive = Archive(tmp_path / "training.sqlite", 30)
    archive.initialize()
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(hours=3)
    plan = _plan(start)
    archive.append(start, "2026-11-01", "rolling", plan)
    for minute, loss in [(0, 0.19), (15, 0.18), (60, 0.16)]:
        archive.save_training(
            start + timedelta(minutes=minute),
            {"parameters": {"climate.living": {"loss": loss}}},
        )
    history = archive.training_series(int(start.timestamp()), int(end.timestamp()))
    assert [row["timestamp_ms"] for row in history] == [
        time_ms(start + timedelta(minutes=15)),
        time_ms(start + timedelta(hours=1)),
    ]
    assert [row["parameters"]["climate.living"]["loss"] for row in history] == [
        0.18,
        0.16,
    ]
    assert archive.reference("2026-11-01")["steps"] == plan["steps"]
    new = start + timedelta(days=31)
    archive.append(new, "2026-12-02", "rolling", _plan(new))
    assert archive.training_series(int(start.timestamp()), int(end.timestamp())) == []
