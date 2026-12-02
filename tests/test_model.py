"""Synthetic identification and persistence tests."""

from dataclasses import asdict, replace

import pytest

from custom_components.smart_heat_optimizer.model import (
    Parameters,
    Sample,
    ThermalState,
    fit,
    observe,
    prior,
    step,
)


def test_fit_reduces_held_out_error_and_preserves_a_valid_model():
    default = prior("radiator", 1)
    truth = replace(default, loss=0.22, delay=0.29)
    state = ThermalState(20, 20)
    samples = []
    for index in range(480):
        outside = 4 + (index // 48) % 4
        heat = 3.0 if index % 20 < 11 else 0.0
        rooms = (state.air,)
        samples.append(Sample(index * 900, rooms, outside, (heat,), (True,)))
        state = step(truth, state, rooms, outside, heat, 0.25)
    result = fit(samples, 0, default, default)
    assert result.confidence >= 0.45
    assert result.error < 0.45
    assert result.loss > default.loss
    assert result.samples > 100
    assert Parameters.load(asdict(result), 1) == result
    assert fit(samples[:20], 0, default, result) == result


def test_heat_delay_and_replay():
    model = prior("floor", 1)
    initial = ThermalState(21, 21)
    first = step(model, initial, (21,), 10, 4, 0.25)
    second = step(model, first, (first.air,), 10, 4, 0.25)
    assert 0 < first.emitter_kw < second.emitter_kw < 4
    result = observe(
        model,
        [Sample(900, (21,), 10, (4,), (True,)), Sample(1800, (21,), 10, (4,), (True,))],
        0,
        2100,
        20.9,
    )
    assert result.air == 20.9
    assert result.emitter_kw > 0
    assert observe(model, [], 0, 2100, 20.9) == ThermalState(20.9, 20.9)


def test_rejects_corrupt_model_and_no_excitation():
    model = prior("floor", 1)
    with pytest.raises(ValueError):
        Parameters.load({**asdict(model), "loss": -100}, 1)
    samples = [Sample(i * 900, (21,), 12, (0,), (True,)) for i in range(450)]
    assert fit(samples, 0, model, model) == model


def test_learns_heat_transfer_when_peer_temperature_varies():
    default = prior("radiator", 2)
    truth = replace(default, coupling=(0, 0.12))
    state = ThermalState(20, 20)
    samples = []
    for index in range(600):
        outside = 8 + (index // 48) % 4
        heat = 2.3 if index % 20 < 11 else 0
        peer = 15 if (index // 12) % 2 else 23
        rooms = (state.air, peer)
        samples.append(Sample(index * 900, rooms, outside, (heat, 0), (True, True)))
        state = step(truth, state, rooms, outside, heat, 0.25)
    result = fit(samples, 0, default, default)
    assert result.coupling[0] == 0
    assert result.coupling[1] > 0.05
