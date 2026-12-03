"""Schedule forecast refreshes, model learning and thermostat control."""

import asyncio
import logging
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, time, timedelta
from functools import partial
from itertools import pairwise

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_utc_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .archive import Archive, time_ms
from .const import DEFAULTS, DOMAIN, SLOT_SECONDS
from .control import Control
from .data import DataSource, MissingData
from .electricity import (
    ElectricityModel,
    estimate_kw,
    fit_electricity,
    heating_rate,
    load_features,
)
from .energy import HOURS, MeterHistory, Usage, summarize
from .model import Parameters, Sample, fit, observe, prior
from .optimizer import Plan, PlanStep, optimize, thermostat_load
from .plant import Plant, Zone, comfort_targets
from .series import celsius, number, quarter_prices
from .validation import needs_refit, validate

_LOGGER = logging.getLogger(__name__)
MIN_CONFIDENCE = 0.45


@dataclass(frozen=True, slots=True)
class Result:
    reason: str
    plan: Plan | None = None


class HeatCoordinator(DataUpdateCoordinator[Result]):
    """Coordinate one installation with multiple heating zones."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN)
        self.settings = {**DEFAULTS, **(entry.options or entry.data)}
        self.zones = tuple(Zone(**zone) for zone in self.settings["zones"])
        source = self.settings.get("source_entity")
        source_zone = next(
            (i for i, zone in enumerate(self.zones) if zone.entity_id == source), None
        )
        self.plant = Plant(
            *(
                self.settings[key]
                for key in (
                    "thermal_kw",
                    "cop_at_7",
                    "cop_slope",
                    "aux_below",
                    "cold_capacity_fraction",
                    "export_price",
                )
            ),
            source_zone,
        )
        self.source = DataSource(hass, self.settings, self.zones, self.plant)
        self.store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self.archive = Archive(
            hass.config.path(".storage", f"{DOMAIN}.{entry.entry_id}.sqlite"),
            int(self.settings["retention_days"]),
        )
        self.archive_ready = False
        self._tariff_day: str | None = None
        self._forecast_day: str | None = None
        self._partial_forecast_day: str | None = None
        self._last_validation = 0.0
        self.validation_summary: dict = {}
        self.priors = tuple(prior(z.emitter, len(self.zones)) for z in self.zones)
        self.models = self.priors
        self.history: list[Sample] = []
        self.electric: ElectricityModel | None = None
        self.usage = Usage()
        self._meter_history = MeterHistory({}, {}, {})
        self._meter_task: asyncio.Task | None = None
        self._meter_tick = -1
        self._live_samples: dict[int, Sample] = {}
        self.payload = {}
        self.control: Control
        self._subscriptions: list[CALLBACK_TYPE] = []
        self._training: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._refresh_needed = False
        self._cancel_ack: CALLBACK_TYPE | None = None
        self._next_training = 0.0
        self._retry_after = 0.0
        self._explicit_hold = False
        self._closing = False

    @callback
    def async_set_comfort(self, entity_id: str, temperature: object) -> float:
        """Save the zone's reference setpoint and replan without reloading control."""
        index = next(
            (
                index
                for index, zone in enumerate(self.zones)
                if zone.entity_id == entity_id
            ),
            None,
        )
        if self._closing or index is None:
            raise ValueError("Deze zone is niet beschikbaar.")
        entry = self.config_entry
        options = dict(entry.options or entry.data)
        if {**DEFAULTS, **options} != self.settings:
            raise ValueError(
                "De integratie is bezig met herladen. Probeer het zo opnieuw."
            )
        zone = self.zones[index]
        value = number(temperature)
        if value is None or not zone.lower <= value <= zone.upper:
            raise ValueError(
                f"Kies een setpoint tussen {zone.lower:g} en {zone.upper:g} °C."
            )
        thermostat = self.source.thermostats()[index]
        if not zone.lower <= thermostat.target_for(value) <= zone.upper:
            raise ValueError(
                "De thermostaatstap valt buiten de ingestelde comfortgrenzen."
            )
        if value == zone.comfort:
            return value

        zones = list(self.zones)
        zones[index] = replace(zone, comfort=value)
        zone_options = [asdict(zone) for zone in zones]
        self.hass.config_entries.async_update_entry(
            entry, options={**options, "zones": zone_options}
        )
        self.settings["zones"] = zone_options
        self.zones = self.source.zones = tuple(zones)
        self.async_set_updated_data(Result("replanning"))
        self._async_queue()
        return value

    async def _async_setup(self) -> None:
        payload = await self.store.async_load()
        if isinstance(payload, dict):
            self.payload = payload
        if not isinstance(self.payload.get("control"), dict):
            self.payload["control"] = {}
        self.payload["control"] = {
            key: value
            for key, value in self.payload["control"].items()
            if isinstance(value, dict)
        }
        signature = self._model_signature()
        if self.payload.get("signature") == signature:
            try:
                self.models = tuple(
                    Parameters.load(item, len(self.zones))
                    for item in self.payload["models"]
                )
                if len(self.models) != len(self.zones):
                    self.models = self.priors
            except (KeyError, TypeError, ValueError, OverflowError):
                self.models = self.priors
        if self.payload.get("electric_signature") == self._electric_signature():
            try:
                self.electric = ElectricityModel.load(self.payload["electric_model"])
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        else:
            self.payload.pop("energy_predictions", None)
            self.payload.pop("electric_model", None)
        for key in ("energy_predictions", "energy_tariffs"):
            if not isinstance(self.payload.get(key), dict):
                self.payload[key] = {}
        self.payload["energy_predictions"] = {
            key: row
            for key, row in self.payload["energy_predictions"].items()
            if key.isdigit()
            and isinstance(row, dict)
            and isinstance(targets := row.get("targets"), list)
            and all(
                number(target) is not None and isinstance(target, (int, float))
                for target in targets
            )
        }
        self.payload["energy_tariffs"] = {
            key: parsed
            for key, value in self.payload["energy_tariffs"].items()
            if key.isdigit() and (parsed := number(value)) is not None
        }
        self.control = Control(self.hass, self.store, self.payload, self.settings)
        try:
            await self.hass.async_add_executor_job(self.archive.initialize)
            self.archive_ready = True
        except Exception:
            _LOGGER.warning("Could not initialize forecast archive", exc_info=True)

    def _model_signature(self) -> list:
        return [
            [
                [zone.entity_id, zone.emitter, zone.weight, zone.open_loop]
                for zone in self.zones
            ],
            *(
                self.settings.get(key)
                for key in (
                    "source_entity",
                    "weather_entity",
                    "outdoor_entity",
                    "power_entity",
                    "thermal_kw",
                    "cop_at_7",
                    "cop_slope",
                    "aux_below",
                    "cold_capacity_fraction",
                )
            ),
        ]

    def _electric_signature(self) -> list:
        return [self._model_signature(), [list(pair) for pair in self.source.meters]]

    def day_bounds(self, now: datetime) -> tuple[datetime, datetime, datetime]:
        """Get local calendar midnights, represented in UTC."""
        day = now.astimezone(self.source.price_zone).date()
        return tuple(
            datetime.combine(
                day + timedelta(days=i), time.min, self.source.price_zone
            ).astimezone(UTC)
            for i in range(3)
        )

    def history_bounds(self, now: datetime, days: int) -> list[tuple[str, int, int]]:
        today = now.astimezone(self.source.price_zone).date()
        midnights = [
            datetime.combine(
                today - timedelta(days=offset), time.min, self.source.price_zone
            )
            for offset in range(days, -1, -1)
        ]
        return [
            (start.date().isoformat(), int(start.timestamp()), int(end.timestamp()))
            for start, end in pairwise(midnights)
        ]

    def plan_payload(self, plan: Plan) -> dict:
        return {
            "zones": [
                {
                    "id": zone.entity_id,
                    "name": state.name
                    if (state := self.hass.states.get(zone.entity_id))
                    else zone.entity_id,
                    "lower": zone.lower,
                    "upper": zone.upper,
                    "comfort": zone.comfort,
                    "safety": zone.safety,
                }
                for zone in self.zones
            ],
            "simulation": self.settings["simulation"],
            "steps": [
                {
                    "start_ms": time_ms(step.slot.start),
                    "end_ms": time_ms(
                        step.slot.start + timedelta(hours=step.slot.hours)
                    ),
                    "price": round(step.slot.price, 6),
                    "power": round(step.electricity_kwh / step.slot.hours, 4),
                    "energy": round(step.electricity_kwh, 5),
                    "cost": round(step.cost, 5),
                    "tariff_cost": round(step.electricity_kwh * step.slot.price, 5),
                    "rooms": [round(value, 3) for value in step.rooms],
                    "targets": step.targets,
                    "reason": step.reason,
                }
                for step in plan.steps
            ],
        }

    async def _async_archive_plan(self, plan: Plan, created: datetime) -> None:
        if not self.archive_ready:
            return
        today, tomorrow, end = self.day_bounds(created)
        day = tomorrow.astimezone(self.source.price_zone).date().isoformat()
        payload = self.plan_payload(plan)

        def save():
            self.archive.append(
                created,
                today.astimezone(self.source.price_zone).date().isoformat(),
                "rolling",
                payload,
            )
            if self._forecast_day == day or self._tariff_day != day:
                return None
            start_ms, end_ms = time_ms(tomorrow), time_ms(end)
            steps = [
                step
                for step in payload["steps"]
                if start_ms <= step["start_ms"] < end_ms
            ]
            if (
                steps
                and steps[0]["start_ms"] == start_ms
                and steps[-1]["end_ms"] == end_ms
                and all(
                    before["end_ms"] == after["start_ms"]
                    for before, after in pairwise(steps)
                )
            ):
                self.archive.append(
                    created, day, "day_ahead", {**payload, "steps": steps}
                )
                return "day_ahead"
            if steps and self._partial_forecast_day != day:
                self.archive.append(
                    created, day, "day_ahead_partial", {**payload, "steps": steps}
                )
                return "day_ahead_partial"
            return None

        try:
            saved = await self.hass.async_add_executor_job(save)
            if saved == "day_ahead":
                self._forecast_day = day
            elif saved == "day_ahead_partial":
                self._partial_forecast_day = day
        except Exception:
            _LOGGER.warning("Could not archive forecast", exc_info=True)

    async def _async_archive_actuals(self, now: datetime, first: int) -> None:
        measurements = self._meter_history
        values = {}
        tariffs = self.payload["energy_tariffs"]
        if any(str(tick) not in tariffs for tick in measurements.electric):
            old = await self.hass.async_add_executor_job(
                self.archive.published_prices,
                datetime.fromtimestamp(first, self.source.price_zone)
                .date()
                .isoformat(),
                now.astimezone(self.source.price_zone).date().isoformat(),
            )
            tariffs = old | tariffs
        zone_ids = [zone.entity_id for zone in self.zones]
        for tick in measurements.rooms.keys() | measurements.electric.keys():
            if tick < first:
                continue
            row = {"rooms": measurements.rooms.get(tick, {})}
            if tick in measurements.targets:
                row["targets"] = dict(
                    zip(zone_ids, measurements.targets[tick], strict=True)
                )
            if tick in measurements.electric:
                energy = measurements.electric[tick]
                row["energy"] = round(energy, 6)
                if str(tick) in tariffs:
                    row["cost"] = round(energy * tariffs[str(tick)], 6)
            values[tick] = row
        await self.hass.async_add_executor_job(self.archive.save_actuals, values)
        # Reassess yesterday and today's completed slots at most once per hour.
        if now.timestamp() - self._last_validation < 3600:
            return
        self._last_validation = now.timestamp()
        yesterday = self.history_bounds(now, 1)
        start = yesterday[-1][2]
        today = now.astimezone(self.source.price_zone).date().isoformat()
        end = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS

        def assess():
            rows = self.archive.comparison([*yesterday, (today, start, end)])
            scores = validate([row for row in rows if row["start_ms"] < start * 1000])
            return scores, needs_refit(validate(rows, applied_only=True))

        self.validation_summary, drift = await self.hass.async_add_executor_job(assess)
        if drift:
            self._next_training = min(self._next_training, now.timestamp())
            self._async_queue()

    def _update_usage(self, now: datetime) -> None:
        today, _, _ = self.day_bounds(now)
        end = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
        self.usage = summarize(
            self._meter_history,
            int(today.timestamp()),
            end,
            self.payload["energy_tariffs"],
            self.payload["energy_predictions"],
        )

    async def _async_read_usage(self, now: datetime) -> None:
        today, _, _ = self.day_bounds(now)
        # Keep a rolling day of realized forecasts even immediately after midnight.
        first = min(
            int(today.timestamp()),
            (int(now.timestamp()) // SLOT_SECONDS - 96) * SLOT_SECONDS,
        )
        try:
            if self.archive_ready:
                await self.hass.async_add_executor_job(self.archive.prune, now)
                latest = await self.hass.async_add_executor_job(
                    self.archive.latest_actual
                )
                if latest is not None:
                    first = max(
                        int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
                        - min(7, self.archive.retention) * 86400,
                        min(first, latest - SLOT_SECONDS),
                    )
            self._meter_history = await self.source.async_measurements(now, first)
            if self.archive_ready:
                await self._async_archive_actuals(now, first)
        except Exception:
            _LOGGER.debug(
                "Could not read or archive recent measurements", exc_info=True
            )
        if not self._closing:
            self._update_usage(datetime.now(UTC))
            self.async_update_listeners()

    async def _async_meter_inputs(self, now: datetime) -> None:
        today, tomorrow, after_tomorrow = self.day_bounds(now)
        start = int(today.timestamp())
        tariffs = {
            key: value
            for key, value in self.payload["energy_tariffs"].items()
            if int(key) >= start - 2 * 86400
        }
        tariffs.update(
            quarter_prices(
                self.source.prices(now), start, int(after_tomorrow.timestamp())
            )
        )
        day = tomorrow.astimezone(self.source.price_zone).date().isoformat()
        if self.archive_ready and day != self._tariff_day:
            # Only freshly available tariffs can mark the first publication.
            tomorrow_prices = quarter_prices(
                self.source.prices(now),
                int(tomorrow.timestamp()),
                int(after_tomorrow.timestamp()),
            )
            if (
                len(tomorrow_prices)
                == int((after_tomorrow - tomorrow).total_seconds()) // SLOT_SECONDS
            ):
                await self.hass.async_add_executor_job(
                    self.archive.append,
                    now,
                    day,
                    "tariff_publication",
                    {
                        "tariffs": [
                            [int(tick) * 1000, price]
                            for tick, price in tomorrow_prices.items()
                        ]
                    },
                )
                self._tariff_day = day
        if tariffs != self.payload["energy_tariffs"]:
            self.payload["energy_tariffs"] = tariffs
            await self.store.async_save(deepcopy(self.payload))
        tick = int(now.timestamp()) // SLOT_SECONDS
        if (
            not self._closing
            and tick != self._meter_tick
            and (self._meter_task is None or self._meter_task.done())
        ):
            self._meter_tick = tick
            self._meter_task = self.config_entry.async_create_background_task(
                self.hass,
                self._async_read_usage(now),
                f"{DOMAIN} metering",
            )
        self._update_usage(now)

    async def _async_record_prediction(
        self,
        first: PlanStep,
        targets: tuple[float, ...],
        electricity_kwh: float,
    ) -> None:
        if not self.source.meters or first.slot.hours < 13 / 60:
            return
        tick = int(first.slot.start.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
        predictions = {
            key: value
            for key, value in self.payload["energy_predictions"].items()
            if int(key) >= tick - 86400
        }
        # Keep the first prospective forecast of each slot for honest comparison.
        if str(tick) not in predictions:
            predictions[str(tick)] = {
                "targets": list(targets),
                "kwh": electricity_kwh * HOURS / first.slot.hours,
            }
            self.payload["energy_predictions"] = predictions
            self.payload["electric_signature"] = self._electric_signature()
            try:
                await self.store.async_save(deepcopy(self.payload))
            except Exception:
                _LOGGER.debug("Could not save an energy forecast", exc_info=True)

    def _fit_electricity(
        self, samples: list[Sample], previous: ElectricityModel | None
    ) -> ElectricityModel | None:
        rows = []
        for before, sample in pairwise(samples):
            if (
                sample.electricity_kw is None
                or sample.targets is None
                or sample.timestamp - before.timestamp != SLOT_SECONDS
            ):
                continue
            demand, _ = thermostat_load(
                self.zones, sample.rooms, sample.targets, self.plant.source_zone
            )
            _, _, base = self.plant.output(demand, sample.outside)
            features = load_features(
                base,
                sample.outside,
                sample.rooms,
                sample.targets,
                heating_rate(before, sample),
                demand,
            )
            rows.append((features, sample.electricity_kw))
        return fit_electricity(rows, previous, self.plant.meter_limit)

    @callback
    def async_start(self) -> None:
        """Subscribe to real quarter hours and forecast entity changes."""
        sources = [
            self.settings[key]
            for key in (
                "price_entity",
                "weather_entity",
                "solar_entity",
                "override_entity",
            )
            if self.settings.get(key)
        ]
        self._subscriptions.extend(
            (
                async_track_state_change_event(
                    self.hass, sources, self._async_external
                ),
                async_track_state_change_event(
                    self.hass, [z.entity_id for z in self.zones], self._async_climate
                ),
                async_track_utc_time_change(
                    self.hass, self._async_tick, minute=(0, 15, 30, 45), second=0
                ),
            )
        )

        self._async_schedule_ack()

    @callback
    def _async_schedule_ack(self) -> None:
        if self._cancel_ack is not None:
            self._cancel_ack()
            self._cancel_ack = None
        if self._closing:
            return
        now = datetime.now(UTC).timestamp()
        if (
            deadline := self.control.acknowledgement_deadline(self.zones, now)
        ) is not None:
            self._cancel_ack = async_call_later(
                self.hass, deadline - now + 0.1, self._async_tick
            )

    @callback
    def _async_external(self, event: Event) -> None:
        self._async_queue()

    @callback
    def _async_climate(self, event: Event) -> None:
        previous, current = event.data.get("old_state"), event.data.get("new_state")
        if previous is None or current is None or previous.state != current.state:
            self._async_queue()
            return
        before, after = previous.attributes, current.attributes
        if before.get("temperature") != after.get("temperature"):
            self._async_queue()
            return
        # Replan on loss or recovery of an indoor reading. Temperature control
        # at the selected setpoint belongs to the thermostat.
        past, now = (
            celsius(attrs.get("current_temperature"), self.source.unit)
            for attrs in (before, after)
        )
        if (past is None) != (now is None):
            self._async_queue()

    @callback
    def _async_tick(self, now: datetime) -> None:
        self._async_queue()

    @callback
    def _async_queue(self) -> None:
        if self._closing:
            return
        self._refresh_needed = True
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.config_entry.async_create_task(
                self.hass,
                self._async_refresh_pending(),
                f"{DOMAIN} refresh",
            )

    async def _async_refresh_pending(self) -> None:
        # Keep the trailing event if data changes during a solve.
        while self._refresh_needed and not self._closing:
            await asyncio.sleep(0.25)
            self._refresh_needed = False
            await self.async_refresh()
            self._async_schedule_ack()

    def _hold_state(self) -> str:
        entity_id = self.settings.get("override_entity")
        if not entity_id:
            return "off"
        state = self.hass.states.get(entity_id)
        return state.state if state and state.state in ("on", "off") else "unavailable"

    async def _async_train(self, now: datetime) -> None:
        try:
            samples = await self.source.async_history(now)
            previous = self.models
            previous_electric = self.electric

            def train():
                return tuple(
                    fit(samples, index, default, old)
                    for index, (default, old) in enumerate(
                        zip(self.priors, previous, strict=True)
                    )
                )

            models = await self.hass.async_add_executor_job(train)
            electric = await self.hass.async_add_executor_job(
                self._fit_electricity, samples, previous_electric
            )
            if self._closing:
                return
            self.history = samples
            self.models = models
            self.electric = electric
            if models != previous:
                self.payload.update(
                    signature=self._model_signature(),
                    models=[asdict(p) for p in models],
                )
            if electric != previous_electric:
                self.payload["electric_signature"] = self._electric_signature()
                if electric is None:
                    self.payload.pop("electric_model", None)
                else:
                    self.payload["electric_model"] = asdict(electric)
            if models != previous or electric != previous_electric:
                await self.store.async_save(deepcopy(self.payload))
            self._next_training = (
                now.timestamp()
                + (
                    12
                    if not self.source.meters
                    and all(m.confidence >= MIN_CONFIDENCE for m in models)
                    else 4
                )
                * 3600
            )
            if models != previous or electric != previous_electric:
                self._async_queue()
        except Exception:
            self._next_training = now.timestamp() + 3600
            _LOGGER.warning(
                "Could not train thermal models from Recorder", exc_info=True
            )

    async def _fallback(
        self, now: datetime, reason: str, excluded: set[str], *, plan=None
    ) -> Result:
        plan_zones = self.zones
        if (
            not self.settings["simulation"]
            and not self._closing
            and self._hold_state() != "on"
        ):
            live = self.source.thermostats()
            manual, _, _ = await self.control.async_inspect(
                self.zones, live, now.timestamp()
            )
            zones = self.zones
            targets = comfort_targets(zones, live)
            failed, stale = await self.control.async_apply(
                zones,
                live,
                targets,
                now,
                self.source.thermostats,
                excluded=excluded | manual,
                continue_on_failure=True,
                blocked=lambda: (
                    self._closing
                    or self.zones is not zones
                    or self._hold_state() == "on"
                ),
            )
            if stale:
                self._async_queue()
            if failed:
                reason = "actuation_error"
        if reason == "actuation_error":
            self._retry_after = (
                int(now.timestamp()) // SLOT_SECONDS + 1
            ) * SLOT_SECONDS
        return Result(reason, plan if self.zones is plan_zones else None)

    async def _async_update_data(self) -> Result:
        now = datetime.now(UTC)
        if self._closing:
            return Result("comfort")
        if now.timestamp() >= self._next_training and (
            self._training is None or self._training.done()
        ):
            self._training = self.config_entry.async_create_background_task(
                self.hass,
                self._async_train(now),
                f"{DOMAIN} recorder training",
            )
        try:
            await self._async_meter_inputs(now)
        except Exception:
            _LOGGER.warning(
                "Could not update metering or tariff archive", exc_info=True
            )
        overrides = set()
        zones = self.zones
        try:
            live = self.source.thermostats()
            hold = self._hold_state()
            if hold == "on":
                self._explicit_hold = True
                return Result("manual_override")
            if not self.settings["simulation"]:
                overrides, pending, lost = await self.control.async_inspect(
                    zones,
                    live,
                    now.timestamp(),
                    trust_current=self._explicit_hold,
                )
                if hold == "off":
                    self._explicit_hold = False
                if overrides:
                    return await self._fallback(now, "manual_override", overrides)
                if lost:
                    return await self._fallback(now, "actuation_error", overrides)
                if pending:
                    return Result(
                        "waiting_for_thermostat", self.data.plan if self.data else None
                    )
            if hold == "unavailable":
                return await self._fallback(now, "missing_override", overrides)
            if any(not t.writable or t.current is None for t in live):
                return await self._fallback(now, "missing_thermostat", overrides)
            if any(
                t.target_for(z.lower, 1) > t.target_for(z.upper, -1)
                or not z.lower <= t.target_for(z.comfort) <= z.upper
                for z, t in zip(zones, live, strict=True)
            ):
                return await self._fallback(now, "thermostat_limits", overrides)
            price_id = self.settings["price_entity"]
            price_state = self.hass.states.get(price_id)
            slots = await self.source.async_slots(now)
            model_snapshot = self.models
            if (sample := self.source.live_sample(now)) is not None:
                self._live_samples.setdefault(sample.timestamp, sample)
                self._live_samples.pop(sample.timestamp - 96 * SLOT_SECONDS, None)
            combined = {
                **self._live_samples,
                **{sample.timestamp: sample for sample in self.history[-96:]},
            }
            recent = [combined[tick] for tick in sorted(combined)[-96:]]
            initial = tuple(
                observe(model, recent, i, now.timestamp(), live[i].current)
                for i, model in enumerate(model_snapshot)
            )
            electric = self.electric
            warming = (
                heating_rate(*recent[-2:])
                if len(recent) >= 2
                and now.timestamp() - recent[-1].timestamp <= 2 * SLOT_SECONDS
                else 0.0
            )
            plan = await self.hass.async_add_executor_job(
                partial(
                    optimize,
                    slots,
                    zones,
                    live,
                    model_snapshot,
                    initial,
                    self.plant,
                    self.control.unlock(zones),
                    self.settings,
                    electric,
                    warming,
                )
            )
            if self.zones is not zones:
                return Result("replanning")
            await self._async_archive_plan(plan, datetime.now(UTC))
            if self.zones is not zones:
                return Result("replanning")
            if self.settings["simulation"]:
                if self.source.meters:
                    first = plan.steps[0]
                    rooms = tuple(t.current for t in live)
                    targets = tuple(t.target for t in live)
                    demand, _ = thermostat_load(
                        zones, rooms, targets, self.plant.source_zone
                    )
                    _, _, base = self.plant.output(demand, first.slot.outside)
                    measured_plan_kw = estimate_kw(
                        electric,
                        self.plant.meter_limit,
                        base,
                        first.slot.outside,
                        rooms,
                        targets,
                        warming,
                        demand,
                    )
                    await self._async_record_prediction(
                        first, targets, measured_plan_kw * first.slot.hours
                    )
                return (
                    Result("simulation", plan)
                    if self.zones is zones
                    else Result("replanning")
                )
            if now.timestamp() < self._retry_after:
                return await self._fallback(now, "actuation_error", overrides)
            if any(model.confidence < MIN_CONFIDENCE for model in model_snapshot):
                return await self._fallback(now, "learning", overrides, plan=plan)
            first = plan.steps[0]
            current = datetime.now(UTC)
            if (
                int(current.timestamp()) // SLOT_SECONDS
                != int(now.timestamp()) // SLOT_SECONDS
            ):
                self._async_queue()
                return Result("replanning", plan)
            if (
                self._hold_state() != "off"
                or self.hass.states.get(price_id) is not price_state
            ):
                self._async_queue()
                return Result("replanning", plan)
            refreshed = self.source.thermostats()
            if any(t.current is None or not t.writable for t in refreshed):
                return await self._fallback(current, "missing_thermostat", overrides)
            failed, stale = await self.control.async_apply(
                zones,
                live,
                first.targets,
                current,
                self.source.thermostats,
                blocked=lambda: (
                    self._closing
                    or self.zones is not zones
                    or self._hold_state() != "off"
                    or self.hass.states.get(price_id) is not price_state
                ),
            )
            if self.zones is not zones:
                return Result("replanning")
            if failed:
                return await self._fallback(current, "actuation_error", overrides)
            if stale:
                self._async_queue()
                return Result("replanning", plan)
            await self._async_record_prediction(
                first, first.targets, first.electricity_kwh
            )
            return (
                Result(first.reason, plan)
                if self.zones is zones
                else Result("replanning")
            )
        except MissingData as error:
            return await self._fallback(now, str(error), overrides)
        except Exception:
            _LOGGER.exception("Heat optimizer update failed")
            try:
                return await self._fallback(now, "optimizer_error", overrides)
            except Exception:
                _LOGGER.exception("Comfort fallback failed")
                return Result("actuation_error")

    async def async_stop(self) -> None:
        """Stop background work and release optimizer-owned setpoints."""
        self._closing = True
        self._async_schedule_ack()
        for unsubscribe in self._subscriptions:
            unsubscribe()
        self._subscriptions.clear()
        if self._training is not None and not self._training.done():
            self._training.cancel()
            with suppress(asyncio.CancelledError):
                await self._training
        if self._meter_task is not None and not self._meter_task.done():
            self._meter_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._meter_task
        await self.async_shutdown()
        if self._refresh_task is not None and not self._refresh_task.done():
            with suppress(asyncio.CancelledError):
                await self._refresh_task
        if self.settings["simulation"] or self._hold_state() == "on":
            return
        now = datetime.now(UTC)
        try:
            live = self.source.thermostats()
            overrides, _, _ = await self.control.async_inspect(
                self.zones, live, now.timestamp()
            )
            await self.control.async_apply(
                self.zones,
                live,
                tuple(
                    t.target_for(z.comfort)
                    for z, t in zip(self.zones, live, strict=True)
                ),
                now,
                self.source.thermostats,
                excluded=overrides,
                owned_only=True,
                continue_on_failure=True,
                blocked=lambda: self._hold_state() == "on",
            )
        except Exception:
            _LOGGER.exception("Could not restore comfort targets while unloading")
