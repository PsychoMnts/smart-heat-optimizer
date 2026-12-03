"""Meter aggregation and a calibrated electrical-load model."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from .const import SLOT_SECONDS
from .series import number, power_kw

HOURS = SLOT_SECONDS / 3600
MAX_METER_GAP = 3600
METER_FIELDS = (
    "power_entity",
    "energy_entity",
    "power_entity_2",
    "energy_entity_2",
    "thermal_entity",
    "aux_power_entity",
    "aux_energy_entity",
)


def meter_pairs(settings: Mapping) -> tuple[tuple[str | None, str | None], ...]:
    """Pair each circuit's gauges so power and counter are alternatives."""
    suffixes = ("",) if settings.get("shared_meter") else ("", "_2")
    circuits = (
        (settings.get("power_entity" + suffix), settings.get("energy_entity" + suffix))
        for suffix in suffixes
    )
    primary = tuple(pair for pair in circuits if any(pair))
    aux = auxiliary_meter(settings)
    return (
        (*primary, aux)
        if primary and aux and not settings.get("aux_in_total")
        else primary
    )


def auxiliary_meter(settings: Mapping) -> tuple[str | None, str | None] | None:
    """Identify a separate backup-heat circuit for telemetry."""
    pair = (settings.get("aux_power_entity"), settings.get("aux_energy_entity"))
    return pair if any(pair) else None


def energy_kwh(value: object, unit: str) -> float | None:
    """Normalize cumulative electrical or thermal energy."""
    value = number(value)
    scale = {"Wh": 0.001, "kWh": 1.0}.get(unit)
    return value * scale if value is not None and value >= 0 and scale else None


@dataclass(frozen=True, slots=True)
class Reading:
    timestamp: float
    value: object
    unit: str


def _meter_slots(
    readings: Sequence[Reading],
    first: int,
    end: int,
    limit: float,
    *,
    counter: bool,
) -> dict[int, float]:
    """Convert valid meter spans to complete quarter-hour energies."""
    parsed = [
        (r.timestamp, (energy_kwh if counter else power_kw)(r.value, r.unit))
        for r in readings
    ]
    if not counter and parsed and parsed[-1][0] < end:
        parsed.append((end, None))
    totals: dict[int, float] = {}
    covered: dict[int, float] = {}
    noise_floor = None
    for (start, a), (stop, b) in pairwise(parsed):
        duration = stop - start
        if a is None or duration <= 0:
            noise_floor = None
            continue
        if counter:
            if b is None or duration > MAX_METER_GAP:
                noise_floor = None
                continue
            if noise_floor is not None:
                if b >= noise_floor or b < noise_floor - 0.02:
                    noise_floor = None
                continue
            if b < a:
                # A tiny reversal is usually meter noise. Do not book the rebound.
                if a - b <= 0.02:
                    noise_floor = a
                continue  # A larger reset starts a new counter baseline.
            power = (b - a) * 3600 / duration
        else:
            power = a
            stop = min(stop, start + MAX_METER_GAP)
        if power > limit:
            continue
        cursor = max(start, first)
        stop = min(stop, end)
        while cursor < stop:
            tick = int(cursor) // SLOT_SECONDS * SLOT_SECONDS
            boundary = min(stop, tick + SLOT_SECONDS)
            seconds = boundary - cursor
            covered[tick] = covered.get(tick, 0) + seconds
            totals[tick] = totals.get(tick, 0) + power * seconds / 3600
            cursor = boundary
    return {
        tick: value
        for tick, value in totals.items()
        if covered[tick] >= SLOT_SECONDS - 0.1
    }


def aggregate_meters(
    pairs: tuple[tuple[str | None, str | None], ...],
    readings: Mapping[str, Sequence[Reading]],
    first: int,
    end: int,
    limit: float,
) -> dict[int, float]:
    """Sum complete circuit coverage and use the counter preferentially per circuit."""
    circuits = []
    used = set()
    for power, counter in pairs:
        ids = {entity_id for entity_id in (power, counter) if entity_id}
        if not ids or ids & used:
            return {}
        used.update(ids)
        from_power = _meter_slots(
            readings.get(power, ()), first, end, limit, counter=False
        )
        from_counter = _meter_slots(
            readings.get(counter, ()), first, end, limit, counter=True
        )
        circuits.append(from_power | from_counter)
    if not circuits:
        return {}
    complete = set.intersection(*(set(circuit) for circuit in circuits))
    return {tick: sum(circuit[tick] for circuit in circuits) for tick in complete}


@dataclass(frozen=True, slots=True)
class MeterHistory:
    electric: dict[int, float]
    thermal: dict[int, float]
    targets: dict[int, tuple[float, ...]]
    rooms: dict[int, dict[str, float]] = field(default_factory=dict)
    auxiliary: dict[int, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Usage:
    actual_kwh: float | None = None
    actual_cost: float | None = None
    measured_slots: int = 0
    priced_slots: int = 0
    elapsed_slots: int = 0
    cop: float | None = None
    cop_slots: int = 0
    deviation: float | None = None
    compared_slots: int = 0
    auxiliary_kwh: float | None = None


def summarize(
    history: MeterHistory,
    midnight: int,
    end: int,
    tariffs: Mapping[str, float],
    predictions: Mapping[str, dict],
) -> Usage:
    """Summarize measured coverage, priced kWh, matched COP and forecast error."""
    today = {
        tick: value
        for tick, value in history.electric.items()
        if midnight <= tick < end
    }
    priced = [
        value * tariffs[str(tick)]
        for tick, value in today.items()
        if str(tick) in tariffs
    ]
    cop_ticks = today.keys() & history.thermal.keys()
    thermal = sum(history.thermal[tick] for tick in cop_ticks)
    electric = sum(today[tick] for tick in cop_ticks)
    differences = []
    for key, forecast in predictions.items():
        tick = int(key)
        estimate = number(forecast.get("kwh"))
        measured = history.electric.get(tick)
        actual_targets = history.targets.get(tick)
        targets = forecast.get("targets")
        if (
            estimate is not None
            and measured is not None
            and actual_targets is not None
            and isinstance(targets, (list, tuple))
            and len(targets) == len(actual_targets)
            and all(
                abs(a - b) < 0.1 for a, b in zip(actual_targets, targets, strict=True)
            )
        ):
            differences.append(abs(estimate - measured))
    auxiliary = [
        value for tick, value in history.auxiliary.items() if midnight <= tick < end
    ]
    return Usage(
        round(sum(today.values()), 4) if today else None,
        round(sum(priced), 4) if priced else None,
        len(today),
        len(priced),
        (end - midnight) // SLOT_SECONDS,
        round(thermal / electric, 2) if electric >= 0.05 and thermal > 0 else None,
        len(cop_ticks),
        round(sum(differences) / len(differences), 4) if differences else None,
        len(differences),
        round(sum(auxiliary), 4) if auxiliary else None,
    )
