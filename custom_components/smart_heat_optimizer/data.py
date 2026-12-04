"""Home Assistant state, forecast and recorder adapters."""

from asyncio import shield, timeout
from bisect import bisect_right
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.weather.const import DATA_COMPONENT as WEATHER_COMPONENT
from homeassistant.components.weather.const import WeatherEntityFeature
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util

from .const import DEFAULTS, SLOT_SECONDS
from .energy import (
    HOURS,
    MAX_METER_GAP,
    METER_FIELDS,
    MeterHistory,
    Reading,
    aggregate_meters,
    auxiliary_meter,
    meter_pairs,
)
from .model import Sample, clamp
from .optimizer import Slot, thermostat_signal
from .plant import Plant, Thermostat, Zone, distribute
from .series import (
    Interval,
    celsius,
    make_slots,
    number,
    power_kw,
    price_intervals,
    solar_intervals,
    weather_points,
)


class MissingData(HomeAssistantError):
    """Inputs currently do not support safe optimization."""


def thermostat(state: State | None, unit: str) -> Thermostat:
    """Read a single-target climate entity; all internal temperatures are Celsius."""
    attrs = state.attributes if state else {}
    current = celsius(attrs.get("current_temperature"), unit)
    target = celsius(attrs.get("temperature"), unit)
    minimum = celsius(attrs.get("min_temp"), unit)
    maximum = celsius(attrs.get("max_temp"), unit)
    increment = number(attrs.get("target_temp_step")) or (1.0 if unit == "°F" else 0.5)
    increment *= 5 / 9 if unit == "°F" else 1
    features = number(attrs.get("supported_features")) or 0
    writable = bool(
        state
        and state.state in ("heat", "auto")
        and int(features) & ClimateEntityFeature.TARGET_TEMPERATURE
        and minimum is not None
        and maximum is not None
        and minimum < maximum
        and target is not None
        and 0 < increment <= 5
    )
    action = attrs.get("hvac_action")
    heating = (
        True if action == "heating" else False if action in ("idle", "off") else None
    )
    if current is not None and not -20 <= current <= 65:
        current = None
    return Thermostat(
        current,
        target,
        minimum if minimum is not None else 5.0,
        maximum if maximum is not None else 35.0,
        increment,
        unit,
        writable,
        heating,
    )


def outside_temperature(state: State | None, unit: str) -> float | None:
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    attrs = state.attributes
    # Recorder states expose the entity ID but may omit the derived domain.
    if state.entity_id.startswith("weather."):
        result = celsius(attrs.get("temperature"), attrs.get("temperature_unit", unit))
    else:
        result = celsius(state.state, attrs.get("unit_of_measurement", unit))
    return result if result is not None and -85 <= result <= 65 else None


class DataSource:
    """Read existing integrations without contacting a remote endpoint."""

    def __init__(
        self, hass: HomeAssistant, settings: dict, zones: tuple[Zone, ...], plant: Plant
    ) -> None:
        self.hass = hass
        self.settings = settings
        self.zones = zones
        self.plant = plant
        self.unit = str(hass.config.units.temperature_unit)
        self.weather_cache = ()
        self.weather_cached_at = float("-inf")
        self.meters = meter_pairs(settings)
        self.auxiliary_meter = auxiliary_meter(settings)
        self._weather_entity = None
        self._weather_unsubscribe = None
        self.meter_ids = [settings[key] for key in METER_FIELDS if settings.get(key)]
        self.price_zone = dt_util.get_time_zone(hass.config.time_zone) or UTC

    def thermostats(self) -> tuple[Thermostat, ...]:
        """Get live thermostat snapshots in configuration order."""
        return tuple(
            thermostat(self.hass.states.get(zone.entity_id), self.unit)
            for zone in self.zones
        )

    def prices(self, now: datetime) -> tuple[Interval, ...]:
        """Read tariffs for both the optimizer and the consumption ledger."""
        price = self.hass.states.get(self.settings["price_entity"])
        if price is None or price.state in ("unknown", "unavailable"):
            return ()
        return price_intervals(
            price.attributes,
            now,
            self.price_zone,
            price.last_updated,
            self.settings["price_multiplier"],
            self.settings["price_offset"],
        )

    @callback
    def async_watch_weather(self, on_change) -> None:
        """Subscribe to the configured provider's hourly forecast updates."""
        component = self.hass.data.get(WEATHER_COMPONENT)
        source = (
            component.get_entity(self.settings["weather_entity"]) if component else None
        )
        if source is self._weather_entity:
            return
        self.async_unwatch_weather()
        if source is None or not (
            (source.supported_features or 0) & WeatherEntityFeature.FORECAST_HOURLY
        ):
            return
        self._weather_entity = source

        @callback
        def forecast_changed(forecast) -> None:
            weather = self.hass.states.get(self.settings["weather_entity"])
            unit = (
                weather.attributes.get("temperature_unit", self.unit)
                if weather
                else self.unit
            )
            points = weather_points(forecast or [], unit)
            if points != self.weather_cache:
                self.weather_cache = points
                self.weather_cached_at = monotonic() if points else float("-inf")
                on_change()

        self._weather_unsubscribe = source.async_subscribe_forecast(
            "hourly", forecast_changed
        )

    @callback
    def async_unwatch_weather(self) -> None:
        if self._weather_unsubscribe is not None:
            self._weather_unsubscribe()
            self._weather_unsubscribe = None
        self._weather_entity = None

    def live_power(self, pairs, now: datetime) -> float | None:
        """Read a simultaneous power measurement only if every circuit reports."""
        values = []
        for power, _ in pairs:
            state = self.hass.states.get(power) if power else None
            value = (
                power_kw(state.state, state.attributes.get("unit_of_measurement", ""))
                if state and (now - state.last_reported).total_seconds() <= 300
                else None
            )
            if value is None or value > self.plant.meter_limit:
                return None
            values.append(value)
        return sum(values) if values else None

    async def async_slots(self, now: datetime) -> tuple[Slot, ...]:
        """Collect forecasts and construct the contiguous planning horizon."""
        prices = self.prices(now)
        if not any(item.start <= now < item.end for item in prices):
            raise MissingData("missing_prices")
        weather_id = self.settings["weather_entity"]
        weather = self.hass.states.get(weather_id)
        if weather is None or weather.state in ("unknown", "unavailable"):
            raise MissingData("missing_weather")
        if monotonic() - self.weather_cached_at >= 30 * 60:
            try:
                async with timeout(20):
                    response = await self.hass.services.async_call(
                        "weather",
                        "get_forecasts",
                        {"type": "hourly"},
                        target={"entity_id": weather_id},
                        blocking=True,
                        return_response=True,
                    )
                forecasts = (
                    response.get(weather_id, {}).get("forecast") if response else None
                )
                if not forecasts:
                    raise MissingData("missing_weather")
                self.weather_cache = weather_points(
                    forecasts, weather.attributes.get("temperature_unit", self.unit)
                )
                self.weather_cached_at = monotonic()
            except (HomeAssistantError, TimeoutError) as error:
                raise MissingData("missing_weather") from error
        if not self.weather_cache:
            raise MissingData("missing_weather")
        outdoor = self.hass.states.get(
            self.settings.get("outdoor_entity") or weather_id
        )
        outside = outside_temperature(outdoor, self.unit)
        points = self.weather_cache
        if outside is not None:
            points = ((now, outside), *(entry for entry in points if entry[0] > now))
        solar_id = self.settings.get("solar_entity")
        solar_state = self.hass.states.get(solar_id) if solar_id else None
        solar = ()
        if solar_state is not None and solar_state.state not in (
            "unknown",
            "unavailable",
        ):
            solar = solar_intervals(solar_state.attributes, now)
        slots = make_slots(
            now,
            prices,
            points,
            solar,
            self.settings["extreme_price"],
            extend_weather=True,
        )
        if not slots:
            raise MissingData("missing_forecast")
        return slots

    def live_sample(self, now: datetime) -> Sample | None:
        """Capture a live observer input at the quarter-hour boundary."""
        outdoor = self.settings.get("outdoor_entity") or self.settings["weather_entity"]
        power = self._legacy_heat_proxy()
        ids = [
            *(zone.entity_id for zone in self.zones),
            outdoor,
            *([power] if power else []),
        ]
        tick = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
        return self._sample(
            tick,
            {entity_id: self.hass.states.get(entity_id) for entity_id in ids},
            outdoor,
            power,
        )

    def _legacy_heat_proxy(self) -> str | None:
        # Keep the existing thermal fit input for installations with one legacy meter.
        if not any(
            self.settings.get(key)
            for key in ("energy_entity", "power_entity_2", "energy_entity_2")
        ):
            return self.settings.get("power_entity")
        return None

    async def _async_recorder_job(self, job, *args):
        recorder = get_instance(self.hass)
        async with timeout(30):
            if not await shield(recorder.async_db_ready):
                raise MissingData("Recorder database is unavailable")
            return await recorder.async_add_executor_job(job, *args)

    async def async_history(
        self, now: datetime, start: datetime | None = None
    ) -> list[Sample]:
        """Read the configured history or an incremental Recorder window."""
        return await self._async_recorder_job(self._history, now, start)

    async def async_measurements(self, now: datetime, first: int) -> MeterHistory:
        """Read metered electricity, produced heat and applied thermostat targets."""
        return await self._async_recorder_job(self._measurements, now, first)

    def _readings(self, history: dict) -> dict[str, list[Reading]]:
        return {
            entity_id: [
                Reading(
                    state.last_updated.timestamp(),
                    state.state,
                    state.attributes.get("unit_of_measurement", ""),
                )
                for state in history.get(entity_id, ())
            ]
            for entity_id in self.meter_ids
        }

    def _measurements(self, now: datetime, first: int) -> MeterHistory:
        zone_ids = [zone.entity_id for zone in self.zones]
        history = get_significant_states(
            self.hass,
            datetime.fromtimestamp(first - MAX_METER_GAP, UTC),
            now,
            [*self.meter_ids, *zone_ids],
            significant_changes_only=False,
        )
        end = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
        readings = self._readings(history)
        electric = aggregate_meters(
            self.meters, readings, first, end, self.plant.meter_limit
        )
        thermal_id = self.settings.get("thermal_entity")
        thermal = {}
        if thermal_id:
            # One thermal entity can be a power gauge or an energy counter.
            thermal = aggregate_meters(
                ((thermal_id, thermal_id),),
                readings,
                first,
                end,
                self.plant.thermal_kw * 2,
            )
        targets = {}
        rooms = {}
        timelines = []
        for entity_id in zone_ids:
            states = [state for state in history.get(entity_id, ())]
            timelines.append(
                (
                    [state.last_updated.timestamp() for state in states],
                    [
                        thermostat(state, self.unit)
                        if state.state not in ("unknown", "unavailable")
                        else None
                        for state in states
                    ],
                )
            )
        for tick in range(first, end, SLOT_SECONDS):
            matched = []
            measured = {}
            for entity_id, (times, states) in zip(zone_ids, timelines, strict=True):
                initial = bisect_right(times, tick + 120) - 1
                last = bisect_right(times, tick + SLOT_SECONDS - 0.001)
                final = states[last - 1] if last else None
                if final is not None and final.current is not None:
                    measured[entity_id] = final.current
                reading = states[initial] if initial >= 0 else None
                if (
                    reading
                    and reading.writable
                    and all(
                        state is not None
                        and state.writable
                        and state.target == reading.target
                        for state in states[initial:last]
                    )
                ):
                    matched.append(reading.target)
            if measured:
                rooms[tick] = measured
            if len(matched) == len(zone_ids):
                targets[tick] = tuple(matched)
        auxiliary = self._auxiliary_history(readings, first, end)
        return MeterHistory(electric, thermal, targets, rooms, auxiliary)

    def _auxiliary_history(self, readings, first: int, end: int) -> dict[int, float]:
        return (
            aggregate_meters(
                (self.auxiliary_meter,),
                readings,
                first,
                end,
                self.plant.meter_limit,
            )
            if self.auxiliary_meter
            else {}
        )

    def _history(self, now: datetime, start: datetime | None = None) -> list[Sample]:
        outdoor = self.settings.get("outdoor_entity") or self.settings["weather_entity"]
        power = self._legacy_heat_proxy()
        ids = list(
            dict.fromkeys(
                [
                    *(z.entity_id for z in self.zones),
                    outdoor,
                    *self.meter_ids,
                ]
            )
        )
        start = start or now - timedelta(
            days=self.settings.get("training_days", DEFAULTS["training_days"])
        )
        history = get_significant_states(
            self.hass,
            start,
            now,
            ids,
            significant_changes_only=False,
        )
        states = {}
        events = sorted(
            (state.last_updated.timestamp(), entity_id, index, state)
            for entity_id, changes in history.items()
            for index, state in enumerate(changes)
        )
        first = (int(start.timestamp()) // SLOT_SECONDS + 1) * SLOT_SECONDS
        last = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
        readings = self._readings(history)
        electric = aggregate_meters(
            self.meters, readings, first, last, self.plant.meter_limit
        )
        auxiliary = self._auxiliary_history(readings, first, last)
        thermal_id = self.settings.get("thermal_entity")
        thermal = (
            aggregate_meters(
                ((thermal_id, thermal_id),),
                readings,
                first,
                last,
                self.plant.thermal_kw * 2,
            )
            if thermal_id
            else {}
        )
        samples = []
        cursor = 0
        block = []
        for tick in range(first, last + 1, 300):
            while cursor < len(events) and events[cursor][0] <= tick:
                _, entity_id, _, state = events[cursor]
                states[entity_id] = state
                cursor += 1
            if (tick - first) % SLOT_SECONDS == 0:
                if block and all(item is not None for item in block):
                    initial = block[0]
                    heat = tuple(
                        sum(item.heat[i] for item in block) / len(block)
                        for i in range(len(self.zones))
                    )
                    observed = tuple(
                        all(item.observed[i] for item in block)
                        for i in range(len(self.zones))
                    )
                    targets = (
                        initial.targets
                        if all(item.targets == initial.targets for item in block)
                        else None
                    )
                    measured = electric.get(initial.timestamp)
                    backup = auxiliary.get(initial.timestamp)
                    produced = thermal.get(initial.timestamp)
                    if produced is None and measured is not None:
                        resistive = min(measured, backup) if backup is not None else 0
                        produced = (measured - resistive) * self.plant.cop(
                            initial.outside
                        ) + resistive
                    if produced is not None:
                        total_heat = sum(heat)
                        if total_heat > 0.05:
                            kw = min(produced / HOURS, self.plant.thermal_kw * 1.5)
                            heat = tuple(value * kw / total_heat for value in heat)
                        elif produced > 0.1:
                            # Consumption with no zone call may be domestic hot water.
                            observed = (False,) * len(self.zones)
                    samples.append(
                        replace(
                            initial,
                            heat=heat,
                            observed=observed,
                            targets=targets,
                            available=tuple(
                                all(item.available[i] for item in block)
                                for i in range(len(self.zones))
                            ),
                            auxiliary_kw=backup / HOURS if backup is not None else None,
                            electricity_kw=measured / HOURS
                            if measured is not None
                            else None,
                        )
                    )
                block = []
            block.append(self._sample(tick, states, outdoor, power))
        if block and block[0] is not None:
            # Final endpoint anchors a training window and initializes the observer.
            samples.append(block[0])
        return samples

    def _sample(
        self, tick: int, states: dict, outdoor: str, power: str | None
    ) -> Sample | None:
        outside = outside_temperature(states.get(outdoor), self.unit)
        climates = [
            thermostat(states.get(zone.entity_id), self.unit) for zone in self.zones
        ]
        if outside is None or all(climate.current is None for climate in climates):
            return None
        signals = []
        for climate in climates:
            if climate.heating is not None:
                signals.append(float(climate.heating))
            elif (
                climate.current is not None
                and climate.target is not None
                and climate.writable
            ):
                signals.append(thermostat_signal(climate.current, climate.target))
            else:
                signals.append(0.0)
        source, flows = distribute(self.zones, tuple(signals), self.plant.source_zone)
        measured = states.get(power)
        kw = (
            power_kw(measured.state, measured.attributes.get("unit_of_measurement", ""))
            if measured
            else None
        )
        estimate = max(0.0, source * self.plant.thermal_kw)
        if kw is not None:
            estimate = clamp(
                kw * self.plant.cop(outside), 0.0, self.plant.thermal_kw * 1.5
            )
        elif outside > self.plant.aux_below:
            estimate = min(estimate, self.plant.capacity(outside))
        observed = tuple(
            climate.current is not None
            and climate.heating is not None
            and (
                self.plant.source_zone is None
                or climates[self.plant.source_zone].heating is not None
            )
            and (not power or kw is not None)
            and (kw is None or kw < 0.10 or source > 0)
            for climate in climates
        )
        return Sample(
            tick,
            tuple(
                climate.current if climate.current is not None else zone.comfort
                for zone, climate in zip(self.zones, climates, strict=True)
            ),
            outside,
            tuple(flow * estimate for flow in flows),
            observed,
            tuple(climate.target for climate in climates)
            if all(
                climate.writable and climate.current is not None for climate in climates
            )
            else None,
            available=tuple(climate.current is not None for climate in climates),
        )
