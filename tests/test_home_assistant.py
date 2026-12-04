"""Exercise the integration with Home Assistant's actual config and service APIs."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant, State, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import recorder as recorder_helpers
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component

from custom_components.smart_heat_optimizer.const import DEFAULTS, DOMAIN, ZONE_DEFAULTS
from custom_components.smart_heat_optimizer.coordinator import HeatCoordinator
from custom_components.smart_heat_optimizer.dashboard import set_comfort
from custom_components.smart_heat_optimizer.data import DataSource
from custom_components.smart_heat_optimizer.energy import MeterHistory


@pytest.fixture
async def hass(tmp_path):
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parents[1] / "custom_components",
        target_is_directory=True,
    )
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    loader.async_setup(instance)

    instance.config_entries = config_entries.ConfigEntries(instance, {})
    await bootstrap.async_load_base_functionality(instance)
    assert await async_setup_component(instance, "homeassistant", {})
    if initialize := getattr(recorder_helpers, "async_initialize_recorder", None):
        initialize(instance)
    assert await async_setup_component(instance, "recorder", {"recorder": {}})
    await instance.async_start()
    try:
        yield instance
    finally:
        await instance.async_stop(force=True)


def set_thermostat(hass, room, target, *, current=21, mode="heat"):
    hass.states.async_set(
        f"climate.{room}",
        mode,
        {
            "temperature": target,
            "current_temperature": current,
            "hvac_action": "idle",
            "supported_features": 1,
            "min_temp": 5,
            "max_temp": 35,
            "target_temp_step": 0.5,
        },
    )


def set_prices(hass, price):
    now = datetime.now(UTC)
    rows = [
        {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(),
            "price": price,
        }
    ]
    hass.states.async_set("sensor.tariff", str(price), {"data": rows})


def create_entry(settings, *, state=config_entries.ConfigEntryState.SETUP_IN_PROGRESS):
    from types import MappingProxyType

    return config_entries.ConfigEntry(
        domain=DOMAIN,
        title="Smart Heat Optimizer",
        source="user",
        version=1,
        minor_version=1,
        data=settings,
        options=None,
        unique_id=None,
        state=state,
        subentries_data=None,
        discovery_keys=MappingProxyType({}),
    )


def settings(*, simulation=True):
    return {
        **DEFAULTS,
        "simulation": simulation,
        "price_entity": "sensor.tariff",
        "weather_entity": "weather.local",
        "override_entity": "input_boolean.heat_hold",
        "zones": [
            {"entity_id": "climate.living", **ZONE_DEFAULTS, "open_loop": True},
            {
                "entity_id": "climate.bath",
                **ZONE_DEFAULTS,
                "comfort": 20,
                "lower": 19,
                "upper": 21,
                "emitter": "radiator",
            },
        ],
    }


def setup_entities(hass):
    set_thermostat(hass, "living", 21)
    set_thermostat(hass, "bath", 20, current=20)
    set_prices(hass, 0.80)
    hass.states.async_set("input_boolean.heat_hold", "off")
    hass.states.async_set(
        "weather.local", "cloudy", {"temperature": 5, "temperature_unit": "°C"}
    )

    async def forecasts(call):
        assert call.data["type"] == "hourly"
        start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        return {
            "weather.local": {
                "forecast": [
                    {
                        "datetime": (start + timedelta(hours=i)).isoformat(),
                        "temperature": 5,
                    }
                    for i in range(1, 5)
                ]
            }
        }

    hass.services.async_register(
        "weather", "get_forecasts", forecasts, supports_response=SupportsResponse.ONLY
    )
    calls = []

    async def set_temperature(call):
        entity = call.data["entity_id"]
        room = (entity[0] if isinstance(entity, list) else entity).split(".")[1]
        set_thermostat(
            hass, room, call.data["temperature"], current=21 if room == "living" else 20
        )
        calls.append((room, call.data["temperature"]))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    return calls


async def test_flow_setup_sensors_options_and_unload(hass):
    initial = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert initial["step_id"] == "user"
    global_data = {
        **DEFAULTS,
        "climate_entities": ["climate.living", "climate.bath"],
        "price_entity": "sensor.tariff",
        "weather_entity": "weather.local",
    }
    flow_id = initial["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow_id, {**global_data, "cheap_price": 0.9}
    )
    assert result["errors"] == {"base": "price_order"}
    result = await hass.config_entries.flow.async_configure(flow_id, global_data)
    assert result["step_id"] == "zone"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {**ZONE_DEFAULTS, "comfort": 22.5}
    )
    assert result["errors"] == {"base": "temperature_order"}
    result = await hass.config_entries.flow.async_configure(flow_id, ZONE_DEFAULTS)
    assert result["description_placeholders"]["entity"] == "climate.bath"
    result = await hass.config_entries.flow.async_configure(
        flow_id,
        {
            **ZONE_DEFAULTS,
            "comfort": 20,
            "lower": 19,
            "upper": 21,
            "emitter": "radiator",
        },
    )
    assert result["step_id"] == "topology"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"source_entity": "climate.living"}
    )
    assert result["type"] == "create_entry"
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert len(hass.states.async_all("sensor")) == 12
    assert entry.runtime_data.data.reason == "missing_thermostat"
    assert not await entry.runtime_data.source.async_history(datetime.now(UTC))

    options = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = options["flow_id"]
    assert options["step_id"] == "init"
    assert (await hass.config_entries.options.async_configure(flow_id, global_data))[
        "step_id"
    ] == "zone"
    assert (await hass.config_entries.options.async_configure(flow_id, ZONE_DEFAULTS))[
        "step_id"
    ] == "zone"
    assert (await hass.config_entries.options.async_configure(flow_id, ZONE_DEFAULTS))[
        "step_id"
    ] == "topology"
    result = await hass.config_entries.options.async_configure(flow_id, {})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["simulation"] is True
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert all(
        state.state == "unavailable" for state in hass.states.async_all("sensor")
    )


async def test_live_events_manual_override_fallback_and_persistence(hass, monkeypatch):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    calls = setup_entities(hass)
    entry = create_entry(settings(simulation=False))
    coordinator = HeatCoordinator(hass, entry)
    coordinator.models = tuple(replace(p, confidence=0.8) for p in coordinator.priors)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_start()
    assert coordinator.data.reason == "extreme_pause"
    assert calls == [("living", 16), ("bath", 16)]

    hass.states.async_set("input_boolean.heat_hold", "on")
    await hass.async_block_till_done()
    assert coordinator.data.reason == "manual_override"
    assert len(calls) == 2

    hass.states.async_set("input_boolean.heat_hold", "off")
    await hass.async_block_till_done()
    set_thermostat(hass, "bath", 22, current=20)
    await hass.async_block_till_done()
    assert coordinator.data.reason == "manual_override"
    assert calls == [("living", 16), ("bath", 16)]
    assert hass.states.get("climate.bath").attributes["temperature"] == 22

    await coordinator.async_stop()
    stored = await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_load()
    assert stored["control"]["climate.bath"]["expected"] == 22
    assert (
        stored["control"]["climate.bath"]["override_until"]
        > datetime.now(UTC).timestamp()
    )

    restored = HeatCoordinator(hass, entry)
    await restored.async_config_entry_first_refresh()
    assert restored.data.reason == "manual_override"
    await restored.async_stop()


async def test_simulation_and_partial_actuation_failure(hass, monkeypatch):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    calls = setup_entities(hass)
    sim = HeatCoordinator(hass, create_entry(settings()))
    await sim.async_config_entry_first_refresh()
    assert sim.data.reason == "simulation"
    assert sim.data.plan.steps[0].reason == "extreme_pause"
    assert calls == []
    await sim.async_stop()

    async def fail_bath(call):
        target = call.data["temperature"]
        if "climate.bath" in call.data["entity_id"]:
            raise HomeAssistantError("test rejection")
        calls.append(target)
        set_thermostat(hass, "living", target)

    hass.services.async_register("climate", "set_temperature", fail_bath)
    live = HeatCoordinator(hass, create_entry(settings(simulation=False)))
    live.models = tuple(replace(p, confidence=0.8) for p in live.priors)
    await live.async_config_entry_first_refresh()
    assert live.data.reason == "actuation_error"
    assert calls == [16.0]

    hass.states.async_remove("sensor.tariff")
    await live.async_refresh()
    assert live.data.reason == "missing_prices"
    await live.async_stop()


async def test_tariff_event_and_lost_acknowledgement(hass, monkeypatch):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    calls = setup_entities(hass)

    async def ack_living_only(call):
        target = call.data["temperature"]
        if "climate.living" in call.data["entity_id"]:
            set_thermostat(hass, "living", target)
            calls.append(target)

    hass.services.async_register("climate", "set_temperature", ack_living_only)
    coordinator = HeatCoordinator(hass, create_entry(settings(simulation=False)))
    coordinator.models = tuple(replace(p, confidence=0.8) for p in coordinator.priors)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_start()
    assert calls == [16]
    assert coordinator._cancel_ack is not None
    coordinator.control.records["climate.bath"]["at"] -= 91
    set_prices(hass, 0.76)
    await hass.async_block_till_done()
    assert calls == [16]
    assert hass.states.get("climate.bath").attributes["temperature"] == 20
    await coordinator.async_stop()


async def test_trained_models_restore_and_topology_changes_invalidate_them(
    hass, monkeypatch
):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "custom_components.smart_heat_optimizer.coordinator.fit",
        lambda samples, index, default, previous: replace(
            default, confidence=0.8, samples=200
        ),
    )
    entry = create_entry(settings())
    first = HeatCoordinator(hass, entry)
    await first.async_config_entry_first_refresh()
    await first._training
    assert all(model.samples == 200 for model in first.models)
    await first.async_stop()

    loaded = HeatCoordinator(hass, entry)
    await loaded._async_setup()
    assert loaded.models == first.models
    await loaded.async_stop()

    changed = HeatCoordinator(hass, entry)
    changed.settings["thermal_kw"] = 12.0
    await changed._async_setup()
    assert changed.models == changed.priors
    await changed.async_stop()


async def test_energy_config_rejects_duplicate_and_preserves_legacy_meter(
    hass, monkeypatch
):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        DataSource,
        "async_measurements",
        AsyncMock(return_value=MeterHistory({}, {}, {})),
    )
    initial = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    flow_id = initial["flow_id"]
    fields = {
        **DEFAULTS,
        "climate_entities": ["climate.living"],
        "price_entity": "sensor.tariff",
        "weather_entity": "weather.local",
        "power_entity": "sensor.legacy_power",
    }
    duplicate = await hass.config_entries.flow.async_configure(
        flow_id,
        {**fields, "power_entity_2": "sensor.legacy_power"},
    )
    assert duplicate["errors"] == {"power_entity_2": "duplicate_meter"}
    hass.states.async_set("sensor.wrong_unit", "4", {"unit_of_measurement": "kWh"})
    invalid = await hass.config_entries.flow.async_configure(
        flow_id,
        {**fields, "power_entity_2": "sensor.wrong_unit"},
    )
    assert invalid["errors"] == {"power_entity_2": "invalid_meter_unit"}
    await hass.config_entries.flow.async_configure(flow_id, fields)
    await hass.config_entries.flow.async_configure(flow_id, ZONE_DEFAULTS)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    entry = result["result"]
    await hass.async_block_till_done()
    original_signature = entry.runtime_data._model_signature()
    assert entry.runtime_data.source.meters == (("sensor.legacy_power", None),)
    assert (
        hass.states.get("sensor.smart_heat_optimizer_measured_electricity_today")
        is not None
    )
    assert hass.states.get("sensor.smart_heat_optimizer_measured_cop_today") is None
    options = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = options["flow_id"]
    await hass.config_entries.options.async_configure(
        flow_id,
        {
            **fields,
            "energy_entity": "sensor.first_energy",
            "power_entity_2": "sensor.second_power",
            "thermal_entity": "sensor.delivered_heat",
        },
    )
    await hass.config_entries.options.async_configure(flow_id, ZONE_DEFAULTS)
    await hass.config_entries.options.async_configure(flow_id, {})
    await hass.async_block_till_done()
    assert entry.runtime_data._model_signature() == original_signature
    assert entry.runtime_data.source.meters == (
        ("sensor.legacy_power", "sensor.first_energy"),
        ("sensor.second_power", None),
    )
    assert hass.states.get("sensor.smart_heat_optimizer_measured_cop_today") is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_meter_sensors_use_archived_tariffs_and_thermal_scope(hass, monkeypatch):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    setup_entities(hass)
    now = datetime.now(UTC)
    # Build a portable fixture with the coordinator's own local-day boundary.
    entry = create_entry(
        {
            **settings(),
            "energy_entity": "sensor.electric",
            "thermal_entity": "sensor.thermal",
        }
    )
    coordinator = HeatCoordinator(hass, entry)
    midnight, _, _ = coordinator.day_bounds(now)
    tick = int(midnight.timestamp())
    price = {
        "start": midnight.isoformat(),
        "end": (midnight + timedelta(days=1)).isoformat(),
        "price": 0.35,
    }
    hass.states.async_set("sensor.tariff", "0.35", {"data": [price]})
    measured = MeterHistory({tick: 0.5}, {tick: 1.5}, {tick: (21.0, 20.0)})
    monkeypatch.setattr(
        DataSource, "async_measurements", AsyncMock(return_value=measured)
    )
    await coordinator.async_config_entry_first_refresh()
    await coordinator._meter_task
    # Drive midnight-independent accounting for a known completed interval.
    coordinator._update_usage(midnight + timedelta(minutes=15))
    assert coordinator.usage.actual_kwh == 0.5
    assert coordinator.usage.actual_cost == 0.175
    assert coordinator.usage.cop == 3.0
    hass.states.async_remove("sensor.tariff")
    await coordinator.async_stop()

    loaded = HeatCoordinator(hass, entry)
    await loaded._async_setup()
    loaded._meter_history = measured
    loaded._update_usage(midnight + timedelta(minutes=15))
    assert loaded.usage.actual_cost == 0.175
    await loaded.async_stop()


async def test_recorder_reads_electric_and_heat_in_the_same_quarter(hass, monkeypatch):
    coordinator = HeatCoordinator(
        hass,
        create_entry(
            {
                **settings(),
                "energy_entity": "sensor.electric",
                "power_entity_2": "sensor.second_power",
                "thermal_entity": "sensor.heat",
            }
        ),
    )
    tick = 1796212800
    start = datetime.fromtimestamp(tick, UTC)
    stop = start + timedelta(minutes=15)

    def state(entity, value, unit, time):
        return State(
            entity, str(value), {"unit_of_measurement": unit}, last_updated=time
        )

    history = {
        "sensor.electric": [
            state("sensor.electric", 2000, "Wh", start),
            state("sensor.electric", 2400, "Wh", stop),
        ],
        "sensor.second_power": [state("sensor.second_power", 0.4, "kW", start)],
        "sensor.heat": [state("sensor.heat", 6, "kW", start)],
    }
    for room, target in (("living", 21), ("bath", 20)):
        set_thermostat(hass, room, target)
        current = hass.states.get(f"climate.{room}")
        history[current.entity_id] = [
            State(
                current.entity_id, current.state, current.attributes, last_updated=start
            )
        ]
    monkeypatch.setattr(
        "custom_components.smart_heat_optimizer.data.get_significant_states",
        lambda *args, **kwargs: history,
    )
    readings = coordinator.source._measurements(stop, tick)
    assert readings.electric == pytest.approx({tick: 0.5})
    assert readings.thermal == pytest.approx({tick: 1.5})
    assert readings.targets == {tick: (21, 20)}
    await coordinator.async_shutdown()


@pytest.mark.parametrize(("day", "slots"), [(28, 92), (24, 100)])
async def test_tomorrow_cost_requires_full_local_day(hass, monkeypatch, day, slots):
    from zoneinfo import ZoneInfo

    from custom_components.smart_heat_optimizer.coordinator import Result
    from custom_components.smart_heat_optimizer.optimizer import Plan, PlanStep, Slot
    from custom_components.smart_heat_optimizer.sensor import ENERGY, HeatSensor

    coordinator = HeatCoordinator(hass, create_entry(settings()))
    coordinator.source.price_zone = ZoneInfo("Europe/Amsterdam")
    month = 3 if slots == 92 else 10
    bounds = coordinator.day_bounds(datetime(2026, month, day, 12, tzinfo=UTC))
    monkeypatch.setattr(coordinator, "day_bounds", lambda now: bounds)
    description = next(item for item in ENERGY if item.key == "predicted_cost_tomorrow")
    entity = HeatSensor(coordinator, description)
    steps = tuple(
        PlanStep(
            Slot(bounds[1] + timedelta(minutes=15 * idx), 0.25, 0.4, 5, 0),
            (21, 20),
            (21, 20),
            0.5,
            0,
            0.2,
            "comfort",
        )
        for idx in range(slots)
    )
    coordinator.data = Result("simulation", Plan(steps[:-1], 0, 0, (0, 0)))
    assert entity.native_value is None
    assert entity.extra_state_attributes["forecast_slots"] == slots - 1
    coordinator.data = Result("simulation", Plan(steps, 0, 0, (0, 0)))
    assert entity.native_value == pytest.approx(slots * 0.2)
    await coordinator.async_shutdown()


async def test_live_three_hour_lock_has_no_temperature_exception(hass, monkeypatch):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    calls = setup_entities(hass)
    config = settings(simulation=False)
    for zone in config["zones"]:
        zone["safety"] = 18
    entry = create_entry({**config, "min_change_minutes": 180})
    coordinator = HeatCoordinator(hass, entry)
    coordinator.models = tuple(replace(p, confidence=0.8) for p in coordinator.priors)
    await coordinator.async_config_entry_first_refresh()
    initial_calls = [("living", 18), ("bath", 18)]
    assert calls == initial_calls

    set_thermostat(hass, "bath", 18, current=17.9)
    await coordinator.async_refresh()
    assert coordinator.data.plan.steps[0].targets == (18, 18)
    assert calls == initial_calls

    hass.states.async_remove("sensor.tariff")
    await coordinator.async_refresh()
    assert coordinator.data.reason == "missing_prices"
    assert calls == initial_calls
    await coordinator.async_stop()

    loaded = HeatCoordinator(hass, entry)
    await loaded._async_setup()
    assert all(
        deadline > datetime.now(UTC).timestamp() + 10700
        for deadline in loaded.control.unlock(loaded.zones)
    )
    await loaded.async_stop()
    assert calls == initial_calls


async def test_dashboard_saves_comfort_without_reloading_or_resetting_the_hold(
    hass, monkeypatch
):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    entry = create_entry(
        {**settings(simulation=False), "min_change_minutes": 180},
        state=config_entries.ConfigEntryState.NOT_LOADED,
    )
    await hass.config_entries.async_add(entry)
    assert entry.state is config_entries.ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    coordinator.models = tuple(replace(p, confidence=0.8) for p in coordinator.priors)
    commands = setup_entities(hass)
    await hass.async_block_till_done()
    assert commands == [("living", 16), ("bath", 16)]

    message = {"id": 1, "entity_id": "climate.living", "temperature": 21.5}
    anonymous = Mock(user=SimpleNamespace(is_admin=False))
    with pytest.raises(Unauthorized):
        set_comfort(hass, anonymous, message)

    admin = Mock(user=SimpleNamespace(is_admin=True))
    for invalid in (19.9, 22.1, float("nan"), True):
        set_comfort(hass, admin, {**message, "temperature": invalid})
        assert admin.send_error.call_args.args[1] == "invalid_setpoint"
    set_comfort(hass, admin, {**message, "entity_id": "climate.unknown"})
    assert admin.send_error.call_args.args[1] == "invalid_setpoint"
    assert coordinator.zones[0].comfort == 21

    before = coordinator.control.unlock(coordinator.zones)
    signature = coordinator._model_signature()
    set_comfort(hass, admin, message)
    admin.send_result.assert_called_once_with(1, {"temperature": 21.5})
    await hass.async_block_till_done()
    assert entry.runtime_data is coordinator
    assert coordinator.control.unlock(coordinator.zones) == before
    assert coordinator._model_signature() == signature
    assert coordinator.zones[0].comfort == 21.5
    assert coordinator.zones[1].comfort == 20
    assert entry.options["zones"][0]["comfort"] == 21.5
    assert coordinator.data.plan.steps[0].targets == (16, 16)
    assert (
        coordinator.plan_payload(coordinator.data.plan)["zones"][0]["comfort"] == 21.5
    )
    assert commands == [("living", 16), ("bath", 16)]

    hass.states.async_remove("sensor.tariff")
    await hass.async_block_till_done()
    assert commands == [("living", 16), ("bath", 16)]
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.zones[0].comfort == 21.5
    assert entry.runtime_data.control.unlock(entry.runtime_data.zones) == before
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_training_uses_startup_history_and_incremental_window(hass, monkeypatch):
    from custom_components.smart_heat_optimizer.model import Sample

    def rows(now, start=None):
        cutoff = int(now.timestamp()) // 900 * 900
        return [
            Sample(cutoff - 900 * offset, (21, 20), 5, (0, 0), (False, False))
            for offset in range(5, 0, -1)
        ]

    history = AsyncMock(side_effect=rows)
    monkeypatch.setattr(DataSource, "async_history", history)
    entry = create_entry(settings(), state=config_entries.ConfigEntryState.NOT_LOADED)
    await hass.config_entries.async_add(entry)
    coordinator = entry.runtime_data
    await coordinator._training
    assert len(history.await_args.args) == 1
    assert coordinator.training_payload()["history_days"] == 30
    assert coordinator.training_reports["climate.living"]["rejected"] > 2000
    assert (
        coordinator.training_reports["climate.living"]["status"]
        == "insufficient_history"
    )

    first_end = coordinator._history_end
    next_hour = first_end + timedelta(hours=1)
    await coordinator._async_train(next_hour)
    assert history.await_args.args == (next_hour, first_end - timedelta(hours=1))
    assert coordinator.training_reports["climate.living"]["status"] == "awaiting_data"

    await hass.services.async_call(DOMAIN, "train", {}, blocking=True)
    await coordinator._training
    assert history.await_count == 3
    assert (
        coordinator.training_reports["climate.living"]["status"]
        == "insufficient_history"
    )
    assert (
        coordinator.training_payload()["next_training"] > datetime.now(UTC).timestamp()
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_v125_models_are_migrated_without_losing_thermal_training(hass):
    from dataclasses import asdict

    from custom_components.smart_heat_optimizer.electricity import ElectricityModel

    entry = create_entry({**settings(), "power_entity": "sensor.outdoor_power"})
    coordinator = HeatCoordinator(hass, entry)
    signature = coordinator._model_signature()
    old_signature = [*signature[:4], "sensor.outdoor_power", *signature[4:]]
    models = tuple(replace(p, confidence=0.8, samples=150) for p in coordinator.priors)
    electric = ElectricityModel((0, 1, 0, 0, 0, 0), 150, 0.1)
    await coordinator.store.async_save(
        {
            "signature": old_signature,
            "models": [asdict(model) for model in models],
            "electric_signature": [old_signature, [["sensor.outdoor_power", None]]],
            "electric_model": asdict(electric),
        }
    )
    await coordinator._async_setup()
    assert coordinator.models == models
    assert coordinator.electric == electric
    await coordinator.async_stop()

    changed = HeatCoordinator(hass, entry)
    changed.source.meters = (("sensor.total_power", None),)
    await changed._async_setup()
    assert changed.models == models
    assert changed.electric is None
    await changed.async_stop()


@pytest.mark.parametrize(
    ("only_source", "reason", "expected"),
    [
        (None, "partial_learning", [("living", 16)]),
        ("climate.bath", "learning", []),
    ],
)
async def test_partial_learning_respects_the_only_source_thermostat(
    hass, monkeypatch, only_source, reason, expected
):
    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    calls = setup_entities(hass)
    entry = create_entry({**settings(simulation=False), "source_entity": only_source})
    coordinator = HeatCoordinator(hass, entry)
    coordinator.models = (
        replace(coordinator.priors[0], confidence=0.8),
        coordinator.priors[1],
    )
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.data.reason == reason
    assert calls == expected
    await coordinator.async_stop()


async def test_provider_forecast_callback_updates_without_weather_state_change(hass):
    from homeassistant.components.weather.const import (
        DATA_COMPONENT,
        WeatherEntityFeature,
    )

    setup_entities(hass)
    source = HeatCoordinator(hass, create_entry(settings())).source
    provider = Mock(supported_features=WeatherEntityFeature.FORECAST_HOURLY)
    unsubscribe = Mock()
    provider.async_subscribe_forecast.return_value = unsubscribe
    hass.data[DATA_COMPONENT] = SimpleNamespace(get_entity=Mock(return_value=provider))
    on_change = Mock()
    source.async_watch_weather(on_change)
    period, deliver = provider.async_subscribe_forecast.call_args.args
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    assert period == "hourly"
    deliver([{"datetime": now.isoformat(), "temperature": 6}])
    deliver([{"datetime": now.isoformat(), "temperature": 6}])
    on_change.assert_called_once()
    assert source.weather_cache == ((now, 6),)
    source.async_unwatch_weather()
    unsubscribe.assert_called_once()


async def test_history_api_reads_models_and_overlays_measurements_on_immutable_run(
    hass, monkeypatch
):
    from custom_components.smart_heat_optimizer.archive import time_ms
    from custom_components.smart_heat_optimizer.dashboard import dashboard

    monkeypatch.setattr(DataSource, "async_history", AsyncMock(return_value=[]))
    entry = create_entry(settings(), state=config_entries.ConfigEntryState.NOT_LOADED)
    await hass.config_entries.async_add(entry)
    coordinator = entry.runtime_data
    await coordinator._training
    setup_entities(hass)
    await coordinator.async_refresh()
    assert coordinator.data.plan
    hs_api = dashboard.__wrapped__
    connection = Mock(user=SimpleNamespace(is_admin=True))
    await hs_api(hass, connection, {"id": 1, "mode": "planning"})
    payload = connection.send_result.call_args.args[1]
    assert payload["anchor"] and payload["forecast_steps"] > 0
    assert payload["summary"]["estimated_savings"] is None
    assert payload["summary"]["simulated_savings"] is not None
    assert payload["summary"]["cop"] is None
    assert payload["training"]["models"]["climate.living"]["rejected"] > 0

    day, tick, _ = coordinator.history_bounds(datetime.now(UTC), 1)[0]
    start = datetime.fromtimestamp(tick, UTC)
    archived = coordinator.plan_payload(coordinator.data.plan)
    first = {
        **archived["steps"][0],
        "start_ms": time_ms(start),
        "end_ms": time_ms(start + timedelta(minutes=15)),
        "energy": 0.1,
    }
    await hass.async_add_executor_job(
        coordinator.archive.append,
        start,
        day,
        "rolling",
        {**archived, "steps": [first]},
    )
    await hass.async_add_executor_job(
        coordinator.archive.save_actuals,
        {tick: {"energy": 0.2, "rooms": {"climate.living": 20.0}}},
    )
    await hs_api(hass, connection, {"id": 2, "mode": "runs", "day": day})
    run = connection.send_result.call_args.args[1][0]
    await hs_api(hass, connection, {"id": 3, "mode": "run", "id_of_run": run["id"]})
    payload = connection.send_result.call_args.args[1]
    assert payload["steps"][0]["energy"] == 0.1
    assert payload["observations"][tick]["energy"] == 0.2
    await hs_api(hass, connection, {"id": 4, "mode": "comparison", "days": 1})
    payload = connection.send_result.call_args.args[1]
    assert payload["quality_series"][0]["energy"]["percent"] == -50
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("outdoor", ["weather.local", "sensor.outdoor_temperature"])
async def test_training_reads_real_recorder_outdoor_states(hass, outdoor):
    from homeassistant.helpers.recorder import get_instance

    config = settings()
    if outdoor.startswith("sensor."):
        config["outdoor_entity"] = outdoor
        hass.states.async_set(outdoor, "5", {"unit_of_measurement": "°C"})
    else:
        hass.states.async_set(
            outdoor, "cloudy", {"temperature": 5, "temperature_unit": "°C"}
        )
    set_thermostat(hass, "living", 21)
    set_thermostat(hass, "bath", 20, current=20)
    await hass.async_block_till_done()
    await get_instance(hass).async_block_till_done()

    coordinator = HeatCoordinator(hass, create_entry(config))
    await coordinator._async_setup()
    now = datetime.now(UTC) + timedelta(hours=2)
    await coordinator._async_train(now)
    for zone in coordinator.zones:
        report = coordinator.training_reports[zone.entity_id]
        assert report["status"] == "insufficient_history"
        assert report["usable"] > 0
    assert coordinator.training_reports["electricity"]["status"] == "no_meter"
    await coordinator.async_stop()


async def test_training_distinguishes_recorder_timeout_from_missing_samples(
    hass, monkeypatch
):
    coordinator = HeatCoordinator(hass, create_entry(settings()))
    await coordinator._async_setup()
    now = datetime.now(UTC)
    history = AsyncMock(side_effect=[TimeoutError(), []])
    monkeypatch.setattr(coordinator.source, "async_history", history)

    await coordinator._async_train(now)
    failed = coordinator.training_reports["climate.living"]
    assert failed["status"] == "recorder_timeout"
    assert failed["last_checked"] == now.timestamp()

    await coordinator._async_train(now + timedelta(hours=1))
    recovered = coordinator.training_reports["climate.living"]
    assert recovered["status"] == "insufficient_history"
    assert recovered["usable"] == 0
    await coordinator.async_stop()
