"""Bounded joint model predictive control over real-time quarter-hour slots."""

from dataclasses import dataclass
from datetime import datetime
from itertools import product
from statistics import median

from .electricity import ElectricityModel, estimate_kw
from .model import Parameters, ThermalState, clamp, step
from .plant import (
    Plant,
    Thermostat,
    Zone,
    comfort_targets,
    distribute,
    recovery_targets,
)

BEAM_WIDTH = 14
CALL_MARGIN = 0.18
SAFETY_MARGIN = 0.3


@dataclass(frozen=True, slots=True)
class Slot:
    start: datetime
    hours: float
    price: float
    outside: float
    solar_kw: float


@dataclass(frozen=True, slots=True)
class PlanStep:
    slot: Slot
    targets: tuple[float, ...]
    rooms: tuple[float, ...]
    electricity_kwh: float
    auxiliary_kwh: float
    cost: float
    reason: str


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
        discomfort += 80 * max(0.0, zone.safety + SAFETY_MARGIN - air) ** 2

    objective = (
        node.objective
        + cost
        + discomfort * slot.hours
        + 0.035 * (on and not node.on)
        + 0.012 * sum(changed)
        + 0.22 * auxiliary * slot.hours
    )
    decision = PlanStep(
        slot,
        targets,
        tuple(state.air for state in states),
        electricity,
        auxiliary * slot.hours,
        cost,
        reason,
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
    )


def _actions(
    node: Node,
    slot: Slot,
    zones: tuple[Zone, ...],
    thermostats: tuple[Thermostat, ...],
    normal: tuple[float, ...],
    cheap: float,
    high: float,
    extreme: float,
    allow_preheat: bool,
) -> tuple[tuple[tuple[float, ...], ...], bool]:
    timestamp = slot.start.timestamp()
    suppress = slot.price >= extreme
    choices = []
    for zone, thermostat, state, target, unlock, comfort in zip(
        zones, thermostats, node.states, node.targets, node.unlock, normal, strict=True
    ):
        if slot.price >= extreme:
            reduced = thermostat.target_for(zone.safety, 1)
            if thermostat_signal(state.air, reduced) > 0:
                reduced = comfort
                suppress = False
            choices.append((target if timestamp < unlock else reduced,))
        elif timestamp < unlock:
            choices.append((target,))
        else:
            options = [comfort]
            if allow_preheat and slot.price <= cheap:
                options.append(thermostat.target_for(zone.upper, -1))
            if slot.price > cheap:
                options.append(thermostat.target_for(zone.lower, 1))
            if cheap < slot.price < high and (allow_preheat or target <= comfort):
                options.append(target)
            choices.append(tuple(dict.fromkeys(options)))
    return tuple(choices), suppress


def _held_targets(
    node: Node, slot: Slot, targets: tuple[float, ...]
) -> tuple[float, ...]:
    """Apply the same per-zone lock to a predicted safety recovery."""
    timestamp = slot.start.timestamp()
    return tuple(
        current if timestamp < unlocked else requested
        for current, unlocked, requested in zip(
            node.targets, node.unlock, targets, strict=True
        )
    )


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
) -> Plan:
    """Search joint target sequences, and simulate identical conditions at fixed comfort."""
    if not slots:
        raise ValueError("No current price and forecast")
    normal = comfort_targets(zones, thermostats)
    starting = tuple(
        t.target if t.target is not None else target
        for t, target in zip(thermostats, normal, strict=True)
    )
    root = Node(
        initial, starting, unlock, any(t.heating for t in thermostats), warming=warming
    )
    baseline = root
    beam = [root]
    minimum_seconds = settings["min_change_minutes"] * 60
    cheap, high, extreme = (
        settings[key] for key in ("cheap_price", "high_price", "extreme_price")
    )
    for index, slot in enumerate(slots):
        baseline = _transition(
            baseline, normal, slot, zones, models, plant, 0, "comfort", electric
        )
        candidates = {}
        next_prices = [future.price for future in slots[index + 1 : index + 17]]
        if next_prices:
            # Give near-future heat savings a value so early preheating survives pruning.
            opportunity = min(
                0.6, max(0.0, (max(next_prices) + median(next_prices)) / 2)
            )
        else:
            opportunity = min(0.35, max(0.08, slot.price))
        energy_value = opportunity / plant.cop(slot.outside)
        for node in beam:
            choices, suppress = _actions(
                node,
                slot,
                zones,
                thermostats,
                normal,
                cheap,
                high,
                extreme,
                allow_preheat,
            )
            rooms = tuple(state.air for state in node.states)
            urgent = (slot.price >= extreme and not suppress) or any(
                air <= zone.safety + SAFETY_MARGIN
                for air, zone in zip(rooms, zones, strict=True)
            )
            if urgent:
                recovery = recovery_targets(
                    zones, thermostats, plant.source_zone, rooms
                )
                choices = tuple(
                    (target,) for target in _held_targets(node, slot, recovery)
                )
            for targets in product(*choices):
                if urgent:
                    reason = "safety"
                elif suppress and all(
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
                safety_risk = any(
                    after.air < z.safety + SAFETY_MARGIN
                    and after.air < before.air + 0.02
                    for z, before, after in zip(
                        zones, node.states, trial.states, strict=True
                    )
                )
                if safety_risk and not urgent:
                    recovery = _held_targets(
                        node,
                        slot,
                        recovery_targets(zones, thermostats, plant.source_zone, rooms),
                    )
                    trial = _transition(
                        node,
                        recovery,
                        slot,
                        zones,
                        models,
                        plant,
                        minimum_seconds,
                        "safety",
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
    if allow_preheat and any(item.reason == "preheat" for item in ordered):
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
        )
        savings = alternative.cost - cost
        if electric is not None and savings <= 0.0001:
            return Plan(
                alternative.steps, alternative.cost, baseline.cost, autonomy, savings
            )
        return Plan(ordered, cost, baseline.cost, autonomy, savings)
    return Plan(ordered, cost, baseline.cost, autonomy)
