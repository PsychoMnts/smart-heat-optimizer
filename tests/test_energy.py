"""Meter accounting and training regressions."""

from dataclasses import asdict

import pytest

from custom_components.smart_heat_optimizer.electricity import (
    ElectricityModel,
    fit_electricity,
    load_features,
)
from custom_components.smart_heat_optimizer.energy import (
    MeterHistory,
    Reading,
    aggregate_meters,
    meter_pairs,
    summarize,
)


def test_paired_meters_prefer_counters_without_double_counting():
    pairs = meter_pairs(
        {"power_entity": "p1", "energy_entity": "e1", "power_entity_2": "p2"}
    )
    values = aggregate_meters(
        pairs,
        {
            "p1": [Reading(0, 900, "W")],
            "e1": [Reading(0, 2000, "Wh"), Reading(900, 2.5, "kWh")],
            "p2": [Reading(0, 1, "kW"), Reading(1350, 500, "W")],
        },
        0,
        1800,
        5,
    )
    assert values == pytest.approx({0: 0.75, 900: 0.4125})


def test_counter_reset_noise_and_impossible_jumps():
    pairs = (("p", "e"),)
    readings = {
        "e": [
            Reading(i * 900, value, "kWh")
            for i, value in enumerate([100, 100.2, 0.1, 0.3, 0.29, 0.3, 0.4, 20, 20.25])
        ],
        "p": [Reading(900, 1.5, "kW"), Reading(1800, "unavailable", "kW")],
    }
    assert aggregate_meters(pairs, readings, 0, 7200, 5) == pytest.approx(
        {
            0: 0.2,
            900: 0.375,
            1800: 0.2,
            4500: 0.1,
            6300: 0.25,
        }
    )


def test_missing_circuit_or_stale_power_leave_slots_unknown():
    readings = {"a": [Reading(0, 1, "kW")], "b": [Reading(900, 500, "W")]}
    assert aggregate_meters(
        (("a", None), ("b", None)), readings, 0, 5400, 8
    ) == pytest.approx({900: 0.375, 1800: 0.375, 2700: 0.375})
    assert (
        aggregate_meters(
            ((None, "sparse"),),
            {
                "sparse": [Reading(0, 500, "Wh"), Reading(7200, 2500, "Wh")],
            },
            0,
            7200,
            8,
        )
        == {}
    )


def test_cost_cop_and_error_use_only_matching_intervals():
    history = MeterHistory(
        {0: 1.5, 900: 1, 1800: 0.2}, {0: 4.5, 2700: 1}, {0: (21,), 900: (20,)}
    )
    usage = summarize(
        history,
        0,
        3600,
        {"0": 0.4, "900": -0.10},
        {
            "0": {"kwh": 1.2, "targets": [21]},
            "900": {"kwh": 5, "targets": [21]},
        },
    )
    assert usage.actual_kwh == 2.7
    assert usage.actual_cost == 0.5
    assert (usage.measured_slots, usage.priced_slots, usage.elapsed_slots) == (3, 2, 4)
    assert usage.cop == 3
    assert usage.deviation == 0.3 and usage.compared_slots == 1
    assert (
        summarize(MeterHistory(history.electric, {}, {}), 0, 3600, {}, {}).cop is None
    )


def test_fit_reduces_held_out_error_and_can_recalibrate():
    rows = []
    for i in range(160):
        demand = (i % 7) / 6
        base = 2 * demand
        features = load_features(
            base, (i % 11) - 2, (20,), (20 + demand,), (i % 5) / 5, demand
        )
        rows.append((features, 0.12 + 1.4 * base))
    model = fit_electricity(rows, None, 10)
    assert model is not None
    assert model.rmse_kw < 0.08
    assert ElectricityModel.load(asdict(model)) == model
    updated = fit_electricity([(x, y + 0.5) for x, y in rows], model, 10)
    assert updated.predict(rows[0][0], 10) > model.predict(rows[0][0], 10) + 0.3
    assert fit_electricity(rows[:20], model, 10) == model


def test_shared_meter_only_adds_auxiliary_energy_when_outside_total():
    settings = {
        "shared_meter": True,
        "power_entity": "shared_w",
        "energy_entity": "shared_wh",
        "aux_power_entity": "backup_kw",
    }
    readings = {
        "shared_w": [Reading(0, 1000, "W")],
        "shared_wh": [Reading(0, 900, "Wh"), Reading(900, 1.4, "kWh")],
        "backup_kw": [Reading(0, 1.2, "kW")],
    }
    total = aggregate_meters(meter_pairs(settings), readings, 0, 900, 10)
    included = {**settings, "aux_in_total": True}
    assert total == pytest.approx({0: 0.8})
    assert aggregate_meters(
        meter_pairs(included), readings, 0, 900, 10
    ) == pytest.approx({0: 0.5})
    duplicate = {**settings, "aux_power_entity": "shared_w"}
    assert aggregate_meters(meter_pairs(duplicate), readings, 0, 900, 10) == {}


def test_degraded_fit_keeps_the_accepted_electric_model():
    old = ElectricityModel((0, 1, 0, 0, 0, 0), 120, 0.07, 0.9)
    rows = [((1, 1, 0, 0, 0, 0), 0.3 if i % 2 else 1.7) for i in range(120)]
    assert fit_electricity(rows, old, 8) == old


def test_auxiliary_calibration_retains_previous_fit_on_worse_validation():
    from custom_components.smart_heat_optimizer.electricity import fit_auxiliary_ratio

    stable = [(2, 1)] * 12
    assert fit_auxiliary_ratio(stable, None) == 0.5
    recent_shift = [(2, 2)] * 9 + [(2, 1)] * 3
    assert fit_auxiliary_ratio(recent_shift, 0.5) == 0.5
