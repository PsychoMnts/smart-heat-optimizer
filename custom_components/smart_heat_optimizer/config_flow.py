"""GUI configuration for the plant, data sources and individual zones."""

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import DEFAULTS, DOMAIN, MAX_ZONES, ZONE_DEFAULTS
from .energy import METER_FIELDS, auxiliary_meter, meter_pairs


def entity(domain: str, **kwargs: Any) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=domain, **kwargs)
    )


def numeric(
    minimum: float, maximum: float, step: float | str = "any"
) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX
        )
    )


GLOBAL_NUMBERS = {
    "cheap_price": (-10, 10),
    "high_price": (-10, 10),
    "extreme_price": (-10, 10),
    "min_change_minutes": (15, 180, 5),
    "override_minutes": (15, 1440, 5),
    "retention_days": (30, 365, 1),
    "training_days": (7, 90, 1),
    "thermal_kw": (0.25, 50),
    "cop_at_7": (1.2, 7),
    "cop_slope": (0, 0.3),
    "aux_below": (-55, 10),
    "cold_capacity_fraction": (0.1, 1),
    "export_price": (-10, 10),
    "price_multiplier": (0.01, 10),
    "price_offset": (-10, 10),
}
GLOBAL_SCHEMA = vol.Schema(
    {
        vol.Required("climate_entities"): entity("climate", multiple=True),
        vol.Required("price_entity"): entity("sensor"),
        vol.Required("weather_entity"): entity("weather"),
        vol.Optional("outdoor_entity"): entity("sensor"),
        **{vol.Optional(key): entity("sensor") for key in METER_FIELDS},
        vol.Optional("solar_entity"): entity("sensor"),
        vol.Optional("override_entity"): entity("input_boolean"),
        **{
            vol.Required(key, default=DEFAULTS[key]): selector.BooleanSelector()
            for key in (
                "simulation",
                "shared_meter",
                "aux_in_total",
                "priority_overrides",
            )
        },
        **{
            vol.Required(key, default=DEFAULTS[key]): numeric(*bounds)
            for key, bounds in GLOBAL_NUMBERS.items()
        },
    }
)
ZONE_SCHEMA = vol.Schema(
    {
        vol.Required("comfort"): numeric(5, 35),
        vol.Required("lower"): numeric(5, 35),
        vol.Required("upper"): numeric(5, 35),
        vol.Required("safety"): numeric(5, 30),
        vol.Required("emitter"): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=["floor", "radiator"],
                translation_key="emitter",
            )
        ),
        vol.Required("weight"): numeric(0.1, 10),
        vol.Required("open_loop"): selector.BooleanSelector(),
    }
)

METER_UNITS = {
    "power_entity": {"W", "kW", "MW"},
    "energy_entity": {"Wh", "kWh"},
    "power_entity_2": {"W", "kW", "MW"},
    "energy_entity_2": {"Wh", "kWh"},
    "thermal_entity": {"W", "kW", "MW", "Wh", "kWh"},
    "aux_power_entity": {"W", "kW", "MW"},
    "aux_energy_entity": {"Wh", "kWh"},
}


class SetupSteps:
    """Common forms shared by config and options flows."""

    _settings: dict[str, Any]
    _zone_ids: list[str]
    _old: dict[str, Any]
    _zones: list[dict[str, Any]]

    async def _global_step(
        self, step_id: str, user_input: dict | None, old: dict
    ) -> ConfigFlowResult:
        self._old = old
        errors = {}
        if user_input is not None:
            ids = user_input["climate_entities"]
            if not 1 <= len(ids) <= MAX_ZONES or len(set(ids)) != len(ids):
                errors["climate_entities"] = "zone_count"
            if (
                not user_input["cheap_price"]
                < user_input["high_price"]
                < user_input["extreme_price"]
            ):
                errors["base"] = "price_order"
            selected_meters = set()
            for field in METER_FIELDS:
                if entity_id := user_input.get(field):
                    state = self.hass.states.get(entity_id)
                    unit = (
                        state.attributes.get("unit_of_measurement") if state else None
                    )
                    if entity_id in selected_meters:
                        errors[field] = "duplicate_meter"
                    elif unit and unit not in METER_UNITS[field]:
                        errors[field] = "invalid_meter_unit"
                    selected_meters.add(entity_id)
            if user_input.get("shared_meter") and any(
                user_input.get(key) for key in ("power_entity_2", "energy_entity_2")
            ):
                errors["shared_meter"] = "shared_meter_overlap"
            if auxiliary_meter(user_input) and not meter_pairs(user_input):
                errors["base"] = "auxiliary_requires_meter"
            if not errors:
                self._zone_ids = ids
                self._settings = {
                    key: value
                    for key, value in user_input.items()
                    if key != "climate_entities"
                }
                self._zones = []
                return await self.async_step_zone()
        defaults = {**DEFAULTS, **old, **(user_input or {})}
        if user_input is None:
            defaults["climate_entities"] = [
                zone["entity_id"] for zone in old.get("zones", [])
            ]
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(GLOBAL_SCHEMA, defaults),
            errors=errors,
        )

    async def async_step_zone(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Configure one zone at a time."""
        entity_id = self._zone_ids[len(self._zones)]
        errors = {}
        if user_input is not None:
            if user_input["safety"] > user_input["lower"] or not (
                user_input["lower"] <= user_input["comfort"] <= user_input["upper"]
            ):
                errors["base"] = "temperature_order"
            else:
                self._zones.append({"entity_id": entity_id, **user_input})
                if len(self._zones) == len(self._zone_ids):
                    return await self.async_step_topology()
                return await self.async_step_zone()
        previous = next(
            (
                zone
                for zone in self._old.get("zones", [])
                if zone["entity_id"] == entity_id
            ),
            {},
        )
        return self.async_show_form(
            step_id="zone",
            data_schema=self.add_suggested_values_to_schema(
                ZONE_SCHEMA, {**ZONE_DEFAULTS, **previous, **(user_input or {})}
            ),
            description_placeholders={"entity": entity_id},
            errors=errors,
        )

    async def async_step_topology(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Select the sole heat caller when the system has one."""
        if user_input is not None:
            return self._finish({**self._settings, **user_input, "zones": self._zones})
        schema = vol.Schema(
            {
                vol.Optional("source_entity"): entity(
                    "climate", include_entities=self._zone_ids
                ),
            }
        )
        previous = self._old.get("source_entity")
        suggested = {"source_entity": previous} if previous in self._zone_ids else {}
        return self.async_show_form(
            step_id="topology",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
        )


class SmartHeatConfigFlow(SetupSteps, ConfigFlow, domain=DOMAIN):
    """Set up the local heat optimizer."""

    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        self._async_abort_entries_match()
        return await self._global_step("user", user_input, {})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowWithReload:
        return SmartHeatOptions()

    def _finish(self, settings: dict) -> ConfigFlowResult:
        self._async_abort_entries_match()
        return self.async_create_entry(title="Smart Heat Optimizer", data=settings)


class SmartHeatOptions(SetupSteps, OptionsFlowWithReload):
    """Change options and reload the installation."""

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        return await self._global_step(
            "init",
            user_input,
            dict(self.config_entry.options or self.config_entry.data),
        )

    def _finish(self, settings: dict) -> ConfigFlowResult:
        return self.async_create_entry(data=settings)
