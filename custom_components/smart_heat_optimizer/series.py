"""Normalize external forecasts into UTC planning slots."""

import itertools
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from math import isfinite

from .const import SLOT_SECONDS
from .optimizer import Slot


def number(value: object) -> float | None:
    """Parse a finite numeric value from a state or attribute."""
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def timestamp(value: object) -> datetime | None:
    """Read an unambiguous ISO timestamp."""
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return result.astimezone(UTC) if result.tzinfo is not None else None


def celsius(value: object, unit: str) -> float | None:
    value = number(value)
    if value is None:
        return None
    if unit == "°F":
        return (value - 32) * 5 / 9
    if unit == "K":
        return value - 273.15
    return value


def power_kw(value: object, unit: str) -> float | None:
    value = number(value)
    scale = {"W": 0.001, "kW": 1.0, "MW": 1000.0}.get(unit)
    return (
        value * scale
        if value is not None and scale is not None and value >= 0
        else None
    )


@dataclass(frozen=True, slots=True)
class Interval:
    start: datetime
    end: datetime
    value: float


def _midnight(day: date, tz: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tz).astimezone(UTC)


def _records(rows: list, keys: tuple[str, ...]) -> list[Interval]:
    parsed = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = next((number(row[key]) for key in keys if key in row), None)
        start = timestamp(
            row.get("start")
            or row.get("startsAt")
            or row.get("start_time")
            or row.get("datetime")
        )
        end = timestamp(row.get("end") or row.get("endsAt") or row.get("end_time"))
        if value is not None and start is not None and (end is None or end > start):
            parsed[start] = (end, value)
    starts = sorted(parsed)
    observed = [
        int((end - start).total_seconds()) for start, (end, _) in parsed.items() if end
    ]
    observed += [int((b - a).total_seconds()) for a, b in itertools.pairwise(starts)]
    resolution = Counter(
        value for value in observed if value in (900, 1800, 3600)
    ).most_common(1)
    duration = timedelta(seconds=resolution[0][0] if resolution else SLOT_SECONDS)
    return [
        Interval(start, end or (start + duration), value)
        for start in starts
        for end, value in (parsed[start],)
    ]


def price_intervals(
    attrs: dict,
    now: datetime,
    tz: tzinfo,
    updated: datetime,
    multiplier: float = 1.0,
    offset: float = 0.0,
) -> tuple[Interval, ...]:
    """Accept timestamped tariffs and complete local-day Nord Pool lists."""
    unit = str(attrs.get("unit_of_measurement", "")).lower().replace(" ", "")
    scale = (
        0.001
        if unit.endswith("/mwh")
        else 0.01
        if unit.startswith(("ct", "cent", "¢", "c/"))
        else 1.0
    )
    day = now.astimezone(tz).date()
    result = []
    for days, group in enumerate(("today", "tomorrow")):
        values = attrs.get(f"raw_{group}") or attrs.get(group)
        if not isinstance(values, (list, tuple)) or not values:
            continue
        if isinstance(values[0], dict):
            result.extend(_records(values, ("price", "value", "total")))
        elif updated.astimezone(tz).date() == day and str(
            attrs.get("price_date", day)
        ) == str(day):
            start = _midnight(day + timedelta(days=days), tz)
            end = _midnight(day + timedelta(days=days + 1), tz)
            seconds, remainder = divmod(int((end - start).total_seconds()), len(values))
            if not remainder and seconds in (900, 3600):
                width = timedelta(seconds=seconds)
                for index, value in enumerate(values):
                    parsed_value = number(value)
                    if parsed_value is not None:
                        result.append(
                            Interval(
                                start + index * width,
                                start + (index + 1) * width,
                                parsed_value,
                            )
                        )
    for group in ("data", "prices", "forecast", "prices_today", "prices_tomorrow"):
        rows = attrs.get(group)
        if isinstance(rows, (list, tuple)):
            result.extend(_records(rows, ("price", "value", "total")))
    unique = {}
    for interval in result:
        adjusted = number(interval.value * scale * multiplier + offset)
        if adjusted is not None and abs(adjusted) <= 100:
            unique[interval.start] = Interval(interval.start, interval.end, adjusted)
    return tuple(unique[key] for key in sorted(unique))


def weather_points(rows: list, unit: str) -> tuple[tuple[datetime, float], ...]:
    """Read hourly weather observations and reject invalid temperatures."""
    values = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        start = timestamp(row.get("datetime"))
        temp = celsius(row.get("temperature"), unit)
        if start is not None and temp is not None and -85 <= temp <= 65:
            values[start] = temp
    return tuple(sorted(values.items()))


def solar_intervals(attrs: dict, now: datetime) -> tuple[Interval, ...]:
    """Normalize either surplus PV forecast intervals or power by period start."""
    result = []
    for name in (
        "forecast",
        "detailedForecast",
        "detailedHourly",
        "detailedForecastToday",
        "detailedForecastTomorrow",
    ):
        rows = attrs.get(name)
        if isinstance(rows, (list, tuple)):
            solcast = [
                {
                    "start": row.get("period_start"),
                    "pv_estimate": row.get("pv_estimate"),
                }
                for row in rows
                if isinstance(row, dict) and row.get("period_start")
            ]
            result.extend(
                _records(solcast or rows, ("surplus_kw", "power_kw", "pv_estimate"))
            )
    # Some forecast sensors expose a direct mapping of ISO period starts to watts.
    watts = attrs.get("watts")
    if isinstance(watts, dict):
        for interval in _records(
            [{"start": key, "power": value} for key, value in watts.items()], ("power",)
        ):
            result.append(Interval(interval.start, interval.end, interval.value / 1000))
    return tuple(
        sorted(
            (item for item in result if item.end > now and 0 <= item.value <= 100),
            key=lambda item: item.start,
        )
    )


def _mean(
    intervals: tuple[Interval, ...],
    starts: list[datetime],
    start: datetime,
    end: datetime,
    *,
    complete: bool,
) -> float | None:
    cursor = start
    energy = 0.0
    while cursor < end:
        index = bisect_right(starts, cursor) - 1
        entry = intervals[index] if index >= 0 else None
        next_start = starts[index + 1] if index + 1 < len(starts) else end
        if entry is not None and cursor < entry.end:
            boundary = min(end, entry.end, next_start)
            energy += entry.value * (boundary - cursor).total_seconds()
        else:
            if complete:
                return None
            boundary = min(next_start, end)
        cursor = boundary
    return energy / (end - start).total_seconds()


def _outside(
    points: tuple[tuple[datetime, float], ...],
    times: list[datetime],
    midpoint: datetime,
) -> float | None:
    index = bisect_right(times, midpoint)
    if index == 0:
        return (
            points[0][1]
            if points and times[0] - midpoint <= timedelta(hours=1)
            else None
        )
    before, value = points[index - 1]
    if index == len(points):
        return value if midpoint - before <= timedelta(hours=1) else None
    after, following = points[index]
    if after - before > timedelta(minutes=90):
        return None
    return value + (following - value) * ((midpoint - before) / (after - before))


def make_slots(
    now: datetime,
    prices: tuple[Interval, ...],
    weather: tuple[tuple[datetime, float], ...],
    solar: tuple[Interval, ...],
    extreme: float,
    *,
    extend_weather: bool = False,
) -> tuple[Slot, ...]:
    """Keep contiguous tariffs and optionally carry weather forward at low confidence."""
    now = now.astimezone(UTC)
    start = now
    end = datetime.fromtimestamp(
        (int(now.timestamp()) // SLOT_SECONDS + 1) * SLOT_SECONDS, UTC
    )
    times = [entry[0] for entry in weather]
    price_starts = [entry.start for entry in prices]
    solar_starts = [entry.start for entry in solar]
    result = []
    last_outside = None
    last_price_end = max((period.end for period in prices), default=now)
    while end <= last_price_end:
        price = _mean(prices, price_starts, start, end, complete=True)
        outside = _outside(weather, times, start + (end - start) / 2)
        if price is None or (
            outside is None and (not extend_weather or last_outside is None)
        ):
            break
        horizon_hours = (start - now).total_seconds() / 3600
        confidence = max(0.35, 1 / (1 + horizon_hours / 24))
        if outside is None:
            outside = last_outside
            confidence *= 0.5
        else:
            last_outside = outside
        # Treat any extreme price transition within this decision interval conservatively.
        index = max(0, bisect_right(price_starts, start) - 1)
        if any(
            item.value >= extreme and item.end > start
            for item in prices[
                index : bisect_right(price_starts, end - timedelta(microseconds=1))
            ]
        ):
            price = max(price, extreme)
        pv = _mean(solar, solar_starts, start, end, complete=False)
        result.append(
            Slot(
                start,
                (end - start).total_seconds() / 3600,
                price,
                outside,
                pv,
                confidence,
            )
        )
        start, end = end, end + timedelta(seconds=SLOT_SECONDS)
    return tuple(result)


def quarter_prices(
    intervals: tuple[Interval, ...], start: int, end: int
) -> dict[str, float]:
    """Archive complete quarter-hour tariffs for measured cost accounting."""
    starts = [item.start for item in intervals]
    result = {}
    for tick in range(start, end, SLOT_SECONDS):
        left = datetime.fromtimestamp(tick, UTC)
        right = datetime.fromtimestamp(tick + SLOT_SECONDS, UTC)
        value = _mean(intervals, starts, left, right, complete=True)
        if value is not None:
            result[str(tick)] = value
    return result
