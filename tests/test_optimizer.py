"""Joint planning and heat-flow regression tests."""

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.smart_heat_optimizer.const import DEFAULTS
from custom_components.smart_heat_optimizer.electricity import ElectricityModel
from custom_components.smart_heat_optimizer.model import ThermalState, prior
from custom_components.smart_heat_optimizer.optimizer import Slot, optimize
from custom_components.smart_heat_optimizer.plant import (
    Plant,
    Thermostat,
    Zone,
    distribute,
)

START = datetime(2026, 12, 2, 8, tzinfo=UTC)
ROOMS = (
    Zone("climate.woonkamer", 21, 20, 22, 16, "floor", 2, True),
    Zone("climate.badkamer", 20, 19, 21, 16, "radiator", 1, False),
)
PLANT = Plant(8.0, 4.0, 0.08, -5.0, 0.65, 0.0, None)


def solve(
    prices,
    *,
    air=(21.0, 20.0),
    pv=0.0,
    outside=5.0,
    unlock=(0, 0),
    plant=PLANT,
    electric=None,
    minimum=30,
):
    slots = tuple(
        Slot(START + timedelta(minutes=15 * idx), 0.25, cost, outside, pv)
        for idx, cost in enumerate(prices)
    )
    thermostats = tuple(
        Thermostat(value, zone.comfort, 5, 35, 0.5, "°C", True, False)
        for value, zone in zip(air, ROOMS, strict=True)
    )
    models = tuple(prior(zone.emitter, 2) for zone in ROOMS)
    return optimize(
        slots,
        ROOMS,
        thermostats,
        models,
        tuple(ThermalState(value, value) for value in air),
        plant,
        unlock,
        {**DEFAULTS, "min_change_minutes": minimum},
        electric,
    )


def test_extreme_price_pauses_both_zones_after_unlock():
    plan = solve([0.75])
    assert plan.steps[0].reason == "extreme_pause"
    assert plan.steps[0].targets == (16.0, 16.0)
    assert plan.steps[0].electricity_kwh == 0
    assert plan.cost < plan.baseline_cost


def test_safety_takes_precedence_over_extreme_price():
    plan = solve([0.75] * 4, air=(20.0, 16.2), outside=-10)
    assert plan.steps[0].reason == "safety"
    assert plan.steps[0].targets == (21.0, 20.0)
    assert plan.steps[0].electricity_kwh > 0
    assert plan.steps[0].auxiliary_kwh > 0


def test_cheap_preheat_and_expensive_setback():
    plan = solve([-0.10] * 8 + [0.55] * 12 + [0.20] * 4)
    assert any(step.reason == "preheat" for step in plan.steps[:8])
    assert any(step.reason == "setback" for step in plan.steps[8:20])
    assert plan.cost < plan.baseline_cost


def test_minimum_change_interval_and_pv():
    plan = solve([0.5] * 4, unlock=(START.timestamp() + 1800,) * 2)
    assert all(step.targets == (21, 20) for step in plan.steps[:2])
    plan = solve([0.28] * 4, air=(19.0, 18.0), pv=5.0)
    assert plan.baseline_cost == 0
    assert plan.steps[0].electricity_kwh > 0


def test_shared_source_and_passive_floor():
    demand, flow = distribute(ROOMS, (0.0, 1.0), None)
    assert demand == 1
    assert flow == pytest.approx((2 / 3, 1 / 3))
    assert distribute(ROOMS, (0.0, 1.0), 0) == (0.0, (0.0, 0.0))


def test_quantized_setpoints():
    thermostat = Thermostat(20, 20, 5, 34.8, 0.5, "°C", True, False)
    assert thermostat.target_for(20.3, -1) == 20
    assert thermostat.target_for(20.3, 1) == 20.5
    assert thermostat.target_for(40) == 34.5


def test_safety_can_call_the_sole_source_for_another_zone():
    plant = Plant(8.0, 4.0, 0.08, -5.0, 0.65, 0.0, 0)
    plan = solve([0.75], air=(21.1, 16.2), plant=plant)
    assert plan.steps[0].reason == "safety"
    assert plan.steps[0].targets == (21.5, 20.0)
    assert plan.steps[0].electricity_kwh > 0


def test_optimizer_uses_learned_electricity_in_cost_and_preheat_choice():
    learned = ElectricityModel((0.2, 1.0, 0, 0, 0, 0), 100, 0.1)
    pause = solve([0.75], electric=learned).steps[0]
    assert pause.targets == (16.0, 16.0)
    assert pause.electricity_kwh == pytest.approx(0.05)
    assert pause.cost == pytest.approx(0.0375)
    expensive = solve([0.18] * 8 + [0.55] * 12 + [0.20] * 4, electric=learned)
    assert expensive.preheat_savings < 0
    assert all(step.reason != "preheat" for step in expensive.steps)
    cheap = solve([0.04] * 8 + [0.55] * 12 + [0.20] * 4, electric=learned)
    assert cheap.preheat_savings > 0
    assert any(step.reason == "preheat" for step in cheap.steps)


def test_three_hour_hold_survives_tariff_fluctuations_and_predicted_cold():
    plan = solve(
        [0.85, 0.04, 0.46, 0.20] * 16,
        outside=0,
        minimum=180,
        unlock=(START.timestamp() + 5400, START.timestamp() + 10800),
    )
    for index, initial in enumerate((21, 20)):
        changes = []
        previous = initial
        for item in plan.steps:
            target = item.targets[index]
            if target != previous:
                changes.append(item.slot.start)
                previous = target
        limit = (90, 180)[index]
        assert not changes or changes[0] >= START + timedelta(minutes=limit)
        assert all(
            (second - first).total_seconds() >= 10800
            for first, second in itertools.pairwise(changes)
        )
