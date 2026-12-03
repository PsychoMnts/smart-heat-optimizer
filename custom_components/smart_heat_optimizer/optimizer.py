"""Bounded joint model predictive control over real-time quarter-hour slots."""

from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise, product
from statistics import median

from .electricity import ElectricityModel, estimate_kw
from .model import Parameters, ThermalState, clamp, step
from .plant import (
    Plant,
    Thermostat,
    Zone,
    comfort_targets,
    distribute,
)

BEAM_WIDTH = 14
CALL_MARGIN = 0.18


@dataclass(frozen=True, slots=True)
class Slot:
    start: datetime
    hours: float
    price: float
    outside: float
    solar_kw: float
    confidence: float = 1.0


@dataclass(frozen=True, slots=True)
class PlanStep:
    slot: Slot
    targets: tuple[float, ...]
    rooms: tuple[float, ...]
    electricity_kwh: float
    auxiliary_kwh: float
    cost: float
    reason: str
    priority: tuple[bool, ...] = ()


@dataclass(frozen=True, slots=True)
class Plan:
    steps: tuple[PlanStep, ...]
    cost: float
    baseline_cost: float
    autonomy: tuple[float, ...]
    preheat_savings: float | None = None


@dataclass(slots=True)
class Node:
    states: tuple[ThermalState, ...]
    targets: tuple[float, ...]
    unlock: tuple[float, ...]
    on: bool
    objective: float = 0.0
    cost: float = 0.0
    decision: PlanStep | None = None
    parent: "Node | None" = None
    warming: float = 0.0
    priority_used: tuple[bool, ...] = ()


def thermostat_signal(air: float, target: float) -> float:
    """Approximate thermostat proportional demand inside the control band."""
    return clamp((target - air + CALL_MARGIN) / 0.65, 0.0, 1.0)


def thermostat_load(
    zones: tuple[Zone, ...],
    rooms: tuple[float, ...],
    targets: tuple[float, ...],
    source_zone: int | None,
) -> tuple[float, tuple[float, ...]]:
    """Compute shared thermostat demand from a candidate setpoint vector."""
    signals = tuple(
        thermostat_signal(air, target)
        for air, target in zip(rooms, targets, strict=True)
    )
    return distribute(zones, signals, source_zone)


def _transition(
    node: Node,
    targets: tuple[float, ...],
    slot: Slot,
    zones: tuple[Zone, ...],
    models: tuple[Parameters, ...],
    plant: Plant,
    minimum_seconds: float,
    reason: str,
    electric: ElectricityModel | None = None,
) -> Node:
    rooms = tuple(state.air for state in node.states)
    signal, flows = thermostat_load(zones, rooms, targets, plant.source_zone)
    compressor, auxiliary, base_kw = plant.output(signal, slot.outside)
    power = estimate_kw(
        electric,
        plant.meter_limit,
        base_kw,
        slot.outside,
        rooms,
        targets,
        node.warming,
        signal,
    )
    electricity = power * slot.hours
    solar = min(electricity, slot.solar_kw * slot.hours)
    cost = (electricity - solar) * slot.price + solar * plant.export_price
    states = tuple(
        step(
            model,
            state,
            rooms,
            slot.outside,
            flow * (compressor + auxiliary),
            slot.hours,
        )
        for model, state, flow in zip(models, node.states, flows, strict=True)
    )
    changed = tuple(
        abs(a - b) > 0.01 for a, b in zip(targets, node.targets, strict=True)
    )
    timestamp = slot.start.timestamp()
    unlock = tuple(
        timestamp + minimum_seconds if change else old
        for change, old in zip(changed, node.unlock, strict=True)
    )
    on = signal > 0.05
    discomfort = 0.0
    for zone, state, model in zip(zones, states, models, strict=True):
        air = state.air
        discomfort += 0.10 * (zone.comfort - air) ** 2 * (1.3 - 0.3 * model.confidence)
        discomfort += 6 * (
            max(0.0, zone.lower - air) ** 2 + max(0.0, air - zone.upper) ** 2
        )

    # A distant/extended forecast makes a deep setback less attractive.
    uncertainty = 1 - slot.confidence
    discomfort += uncertainty * sum(
        0.30 * abs(zone.comfort - state.air) + 0.18 * max(0.0, zone.comfort - target)
        for zone, state, target in zip(zones, states, targets, strict=True)
    )
    ratio = electric.aux_ratio if electric and electric.aux_ratio is not None else 1.0
    estimated_auxiliary = min(power, auxiliary * ratio) * slot.hours
    priority = tuple(
        change and timestamp < until
        for change, until in zip(changed, node.unlock, strict=True)
    )
    priority_used = tuple(
        used if not change else bypass
        for used, change, bypass in zip(
            node.priority_used, changed, priority, strict=True
        )
    )
    objective = (
        node.objective
        + cost
        + discomfort * slot.hours
        + 0.035 * (on and not node.on)
        + 0.012 * sum(changed)
        + 0.22 * estimated_auxiliary
    )
    decision = PlanStep(
        slot,
        targets,
        tuple(state.air for state in states),
        electricity,
        estimated_auxiliary,
        cost,
        reason,
        priority,
    )
    return Node(
        states,
        targets,
        unlock,
        on,
        objective,
        node.cost + cost,
        decision,
        node,
        (sum(state.air for state in states) - sum(rooms)) / len(rooms) / slot.hours,
        priority_used,
    )


def priority_target(
    zone: Zone,
    thermostat: Thermostat,
    room: float,
    current: float,
    *,
    extreme: bool,
    stable_extreme: bool,
) -> float | None:
    """One bounded priority action; normal thermostat control protects the room."""
    floor = thermostat.target_for(zone.safety, 1)
    if current < floor - 0.05:
        return floor
    if extreme:
        return floor if stable_extreme and current > floor + 0.05 else None
    comfort = thermostat.target_for(zone.comfort)
    if room < zone.lower - 0.3 and current < comfort - 0.05:
        return comfort
    return None


def _actions(
    node: Node,
    slot: Slot,
    zones: tuple[Zone, ...],
    thermostats: tuple[Thermostat, ...],
    normal: tuple[float, ...],
    cheap: float,
    high: float,
    extreme: float,
    can_preheat: bool,
    can_hold_preheat: bool,
    enabled: tuple[bool, ...],
    priority: bool,
    stable_extreme: bool,
) -> tuple[tuple[float, ...], ...]:
    timestamp = slot.start.timestamp()
    choices = []
    for zone, thermostat, state, target, unlock, comfort, tuned, used in zip(
        zones,
        thermostats,
        node.states,
        node.targets,
        node.unlock,
        normal,
        enabled,
        node.priority_used,
        strict=True,
    ):
        if timestamp < unlock:
            alternate = (
                priority_target(
                    zone,
                    thermostat,
                    state.air,
                    target,
                    extreme=slot.price >= extreme,
                    stable_extreme=stable_extreme,
                )
                if tuned and priority and not used
                else None
            )
            choices.append((target if alternate is None else alternate,))
        elif not tuned:
            choices.append((comfort,))
        elif slot.price >= extreme:
            choices.append((thermostat.target_for(zone.safety, 1),))
        else:
            options = [comfort]
            if can_preheat:
                upper = thermostat.target_for(zone.upper, -1)
                options.extend(
                    (
                        min(
                            upper, thermostat.target_for(comfort + thermostat.increment)
                        ),
                        upper,
                    )
                )
            if slot.price > cheap:
                options.append(thermostat.target_for(zone.lower, 1))
            if (can_hold_preheat and target > comfort) or (
                cheap < slot.price < high and target <= comfort
            ):
                options.append(target)
            choices.append(tuple(dict.fromkeys(options)))
    return tuple(choices)


def _heuristic(
    node: Node,
    zones: tuple[Zone, ...],
    models: tuple[Parameters, ...],
    energy_value: float,
) -> float:
    stored_value = sum(
        (
            clamp(state.air - zone.comfort, -2, 1) * min(p.air_capacity, 1.5)
            + clamp(state.mass - zone.comfort, -2, 1) * min(p.mass_capacity * 0.12, 1.2)
            + min(state.emitter_kw * p.delay, 0.75) * 0.45
        )
        * energy_value
        for state, zone, p in zip(node.states, zones, models, strict=True)
    )
    return node.objective - stored_value


def _autonomy(
    states: tuple[ThermalState, ...],
    zones: tuple[Zone, ...],
    models: tuple[Parameters, ...],
    slots: tuple[Slot, ...],
) -> tuple[float, ...]:
    remaining = [
        state.air >= zone.lower for state, zone in zip(states, zones, strict=True)
    ]
    autonomy = [0.0] * len(zones)
    for slot in slots:
        rooms = tuple(state.air for state in states)
        states = tuple(
            step(p, s, rooms, slot.outside, 0.0, slot.hours)
            for p, s in zip(models, states, strict=True)
        )
        for index, (air, state, zone) in enumerate(
            zip(rooms, states, zones, strict=True)
        ):
            if remaining[index]:
                if state.air < zone.lower:
                    autonomy[index] += slot.hours * clamp(
                        (air - zone.lower) / (air - state.air), 0, 1
                    )
                    remaining[index] = False
                else:
                    autonomy[index] += slot.hours
        if not any(remaining):
            break
    return tuple(round(value, 2) for value in autonomy)


def optimize(
    slots: tuple[Slot, ...],
    zones: tuple[Zone, ...],
    thermostats: tuple[Thermostat, ...],
    models: tuple[Parameters, ...],
    initial: tuple[ThermalState, ...],
    plant: Plant,
    unlock: tuple[float, ...],
    settings: dict,
    electric: ElectricityModel | None = None,
    warming: float = 0.0,
    *,
    allow_preheat: bool = True,
    enabled: tuple[bool, ...] = (),
    priority_used: tuple[bool, ...] = (),
) -> Plan:
    """Search joint target sequences, and simulate identical conditions at fixed comfort."""
    if not slots:
        raise ValueError("No current price and forecast")
    normal = comfort_targets(zones, thermostats)
    starting = tuple(
        t.target if t.target is not None else target
        for t, target in zip(thermostats, normal, strict=True)
    )
    enabled = enabled or (True,) * len(zones)
    root = Node(
        initial,
        starting,
        unlock,
        any(t.heating for t in thermostats),
        warming=warming,
        priority_used=priority_used or (False,) * len(zones),
    )
    baseline = root
    beam = [root]
    minimum_seconds = settings["min_change_minutes"] * 60
    cheap, high, extreme = (
        settings[key] for key in ("cheap_price", "high_price", "extreme_price")
    )
    next_peaks = [None] * len(slots)
    peak = None
    for index in range(len(slots) - 1, -1, -1):
        next_peaks[index] = peak
        if slots[index].price >= high:
            peak = slots[index]
    for index, slot in enumerate(slots):
        baseline = _transition(
            baseline, normal, slot, zones, models, plant, 0, "comfort", electric
        )
        candidates = {}
        peak = next_peaks[index]
        hours_to_peak = (peak.start - slot.start).total_seconds() / 3600 if peak else 0
        can_hold_preheat = allow_preheat and slot.price < high and peak is not None
        # A new boost must be able to end before the first expensive slot.
        can_preheat = can_hold_preheat and minimum_seconds <= hours_to_peak * 3600
        # Stored heat loses value over time even though the search covers all tariffs.
        near_prices = [future.price for future in slots[index + 1 : index + 5]]
        near_value = median(near_prices) if near_prices else slot.price
        peak_value = peak.price / (1 + hours_to_peak / 6) if peak else near_value
        opportunity = clamp(max(near_value, peak_value), 0.0, 0.6)
        energy_value = opportunity / plant.cop(slot.outside) * slot.confidence
        stable_extreme = (
            slot.price >= extreme
            and index + 1 < len(slots)
            and slots[index + 1].price >= extreme
        )
        for node in beam:
            choices = _actions(
                node,
                slot,
                zones,
                thermostats,
                normal,
                cheap,
                high,
                extreme,
                can_preheat,
                can_hold_preheat,
                enabled,
                settings.get("priority_overrides", False),
                stable_extreme,
            )
            rooms = tuple(state.air for state in node.states)
            for targets in product(*choices):
                if any(
                    previous < thermostat.target_for(zone.safety, 1) - 0.05
                    and target > previous + 0.05
                    for zone, thermostat, previous, target in zip(
                        zones, thermostats, node.targets, targets, strict=True
                    )
                ):
                    reason = "safety"
                elif slot.price >= extreme and all(
                    thermostat_signal(room, target) == 0
                    for room, target in zip(rooms, targets, strict=True)
                ):
                    reason = "extreme_pause"
                elif any(
                    target > comfort + 0.01
                    for target, comfort in zip(targets, normal, strict=True)
                ):
                    reason = "preheat"
                elif any(
                    target < comfort - 0.01
                    for target, comfort in zip(targets, normal, strict=True)
                ):
                    reason = "setback"
                else:
                    reason = "comfort"
                trial = _transition(
                    node,
                    targets,
                    slot,
                    zones,
                    models,
                    plant,
                    minimum_seconds,
                    reason,
                    electric,
                )
                key = (
                    trial.targets,
                    tuple(
                        max(0, round(until - slot.start.timestamp(), 3))
                        for until in trial.unlock
                    ),
                    tuple(
                        (round(s.air, 1), round(s.mass, 1), round(s.emitter_kw, 1))
                        for s in trial.states
                    ),
                    trial.on,
                    trial.priority_used,
                    round(trial.warming, 1) if electric is not None else 0,
                )
                incumbent = candidates.get(key)
                if incumbent is None or trial.objective < incumbent.objective:
                    candidates[key] = trial
        beam = sorted(
            candidates.values(),
            key=lambda node: _heuristic(node, zones, models, energy_value),
        )[:BEAM_WIDTH]
    result = beam[0]
    cost = result.cost
    decisions = []
    while result.decision is not None:
        decisions.append(result.decision)
        result = result.parent
    ordered = tuple(reversed(decisions))
    autonomy = _autonomy(initial, zones, models, slots)
    target_history = (starting, *(item.targets for item in ordered))
    if allow_preheat and any(
        current > comfort + 0.01 and current > previous + 0.01
        for before, after in pairwise(target_history)
        for previous, current, comfort in zip(before, after, normal, strict=True)
    ):
        alternative = optimize(
            slots,
            zones,
            thermostats,
            models,
            initial,
            plant,
            unlock,
            settings,
            electric,
            warming,
            allow_preheat=False,
            enabled=enabled,
            priority_used=priority_used,
        )
        savings = alternative.cost - cost
        if savings <= 0.0001:
            return Plan(
                alternative.steps, alternative.cost, baseline.cost, autonomy, savings
            )
        return Plan(ordered, cost, baseline.cost, autonomy, savings)
    return Plan(ordered, cost, baseline.cost, autonomy)
