"""Planning and per-zone diagnostic sensors."""

from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HeatConfigEntry
from .const import DOMAIN, SLOT_SECONDS
from .coordinator import HeatCoordinator
from .optimizer import Plan, PlanStep

REASONS = (
    "comfort",
    "preheat",
    "setback",
    "extreme_pause",
    "safety",
    "simulation",
    "learning",
    "partial_learning",
    "manual_override",
    "missing_override",
    "missing_thermostat",
    "thermostat_limits",
    "missing_prices",
    "missing_weather",
    "missing_forecast",
    "optimizer_error",
    "actuation_error",
    "waiting_for_thermostat",
    "replanning",
)


GLOBAL = (
    SensorEntityDescription(
        key="plan", translation_key="plan", native_unit_of_measurement="slots"
    ),
    SensorEntityDescription(
        key="decision",
        translation_key="decision",
        device_class=SensorDeviceClass.ENUM,
        options=list(REASONS),
    ),
    SensorEntityDescription(
        key="savings",
        translation_key="savings",
        device_class=SensorDeviceClass.MONETARY,
    ),
    SensorEntityDescription(
        key="validation", translation_key="validation", native_unit_of_measurement="°C"
    ),
)
ENERGY = (
    SensorEntityDescription(
        key="actual_energy_today",
        translation_key="actual_energy_today",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
    ),
    SensorEntityDescription(
        key="predicted_energy",
        translation_key="predicted_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
    ),
    SensorEntityDescription(
        key="actual_cost_today",
        translation_key="actual_cost_today",
        device_class=SensorDeviceClass.MONETARY,
    ),
    SensorEntityDescription(
        key="predicted_cost_tomorrow",
        translation_key="predicted_cost_tomorrow",
        device_class=SensorDeviceClass.MONETARY,
    ),
    SensorEntityDescription(
        key="energy_deviation",
        translation_key="energy_deviation",
        native_unit_of_measurement="kWh",
    ),
)
COP = SensorEntityDescription(key="actual_cop", translation_key="actual_cop")

AUXILIARY_ENERGY = SensorEntityDescription(
    key="auxiliary_energy_today",
    translation_key="auxiliary_energy_today",
    device_class=SensorDeviceClass.ENERGY,
    native_unit_of_measurement="kWh",
)

ZONE = (
    SensorEntityDescription(
        key="temperature",
        translation_key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement="°C",
    ),
    SensorEntityDescription(
        key="heat_loss", translation_key="heat_loss", native_unit_of_measurement="W/K"
    ),
    SensorEntityDescription(
        key="autonomy",
        translation_key="autonomy",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement="h",
    ),
    SensorEntityDescription(
        key="confidence", translation_key="confidence", native_unit_of_measurement="%"
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create one system device and a diagnostic device per thermostat."""
    coordinator = entry.runtime_data
    measured = ENERGY if coordinator.source.meters else ()
    if measured and coordinator.settings.get("thermal_entity"):
        measured = (*measured, COP)
    if coordinator.source.auxiliary_meter:
        measured = (*measured, AUXILIARY_ENERGY)
    async_add_entities(
        [
            *(
                HeatSensor(coordinator, description)
                for description in (*GLOBAL, *measured)
            ),
            *(
                HeatSensor(coordinator, description, index)
                for index in range(len(coordinator.zones))
                for description in ZONE
            ),
        ]
    )


def _until(step: PlanStep) -> str:
    return (step.slot.start + timedelta(hours=step.slot.hours)).isoformat()


class HeatSensor(CoordinatorEntity[HeatCoordinator], SensorEntity):
    """Read-only telemetry published by the optimizer."""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"schedule", "forecast"})

    def __init__(
        self,
        coordinator: HeatCoordinator,
        description: SensorEntityDescription,
        zone_index: int | None = None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self.zone_index = zone_index
        entry_id = coordinator.config_entry.entry_id
        root = (DOMAIN, entry_id)
        if zone_index is None:
            self._attr_unique_id = f"{entry_id}_{description.key}"
            self._attr_device_info = DeviceInfo(
                identifiers={root},
                name="Smart Heat Optimizer",
                entry_type=DeviceEntryType.SERVICE,
            )
        else:
            zone_id = coordinator.zones[zone_index].entity_id
            self._attr_unique_id = f"{entry_id}_{zone_id}_{description.key}"
            state = coordinator.hass.states.get(zone_id)
            title = state.name if state is not None else zone_id
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{entry_id}_{zone_id}")},
                name=f"Smart Heat {title}",
                entry_type=DeviceEntryType.SERVICE,
            )
        if description.device_class == SensorDeviceClass.MONETARY:
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency

    @property
    def native_value(self) -> str | int | float | None:
        result = self.coordinator.data
        key = self.entity_description.key
        plan = result.plan
        if key == "decision":
            return result.reason
        if key == "plan":
            return len(plan.steps) if plan else 0
        if key == "savings":
            return round(plan.baseline_cost - plan.cost, 3) if plan else None
        if key == "validation":
            scores = self.coordinator.validation_summary.get("temperature", {}).values()
            count = sum(score["count"] for score in scores)
            return (
                round(sum(score["mae"] * score["count"] for score in scores) / count, 3)
                if count
                else None
            )
        usage = self.coordinator.usage
        if key == "actual_energy_today":
            return usage.actual_kwh
        if key == "actual_cost_today":
            return usage.actual_cost
        if key == "auxiliary_energy_today":
            return usage.auxiliary_kwh
        if key == "actual_cop":
            return usage.cop
        if key == "energy_deviation":
            return usage.deviation
        if key == "predicted_energy":
            return (
                round(sum(item.electricity_kwh for item in plan.steps), 3)
                if plan
                else None
            )
        if key == "predicted_cost_tomorrow":
            cost, coverage = self._tomorrow(plan)
            return cost if coverage["forecast_slots"] == coverage["day_slots"] else None
        index = self.zone_index
        model = self.coordinator.models[index]
        if key == "confidence":
            return round(model.confidence * 100)
        if key == "heat_loss":
            return round(model.loss * 1000)
        if plan is None:
            return None
        if key == "autonomy":
            return plan.autonomy[index]
        return round(plan.steps[0].rooms[index], 2)

    def _tomorrow(self, plan: Plan | None) -> tuple[float, dict]:
        _, start, end = self.coordinator.day_bounds(datetime.now(UTC))
        steps = (
            [item for item in plan.steps if start <= item.slot.start < end]
            if plan
            else []
        )
        cost = round(sum(item.cost for item in steps), 3)
        return cost, {
            "forecast_slots": len(steps),
            "day_slots": int((end - start).total_seconds()) // SLOT_SECONDS,
            "forecast_cost_for_available_slots": cost if steps else None,
            "solar_export_opportunity_included": True,
        }

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result = self.coordinator.data
        plan = result.plan
        key = self.entity_description.key
        zone_ids = [zone.entity_id for zone in self.coordinator.zones]
        if key == "decision":
            return {
                "planned_decision": plan.steps[0].reason if plan else None,
                "simulation": self.coordinator.settings["simulation"],
            }
        if key == "plan" and plan:
            return {
                "temperature_unit": "°C",
                "zone_order": zone_ids,
                "schedule": [
                    {
                        "start": item.slot.start.isoformat(),
                        "end": _until(item),
                        "price": round(item.slot.price, 5),
                        "outside_c": round(item.slot.outside, 2),
                        "targets_c": item.targets,
                        "temperatures_c": tuple(round(t, 2) for t in item.rooms),
                        "electricity_kwh": round(item.electricity_kwh, 3),
                        "auxiliary_kwh": round(item.auxiliary_kwh, 3),
                        "reason": item.reason,
                    }
                    for item in plan.steps[:8]
                ],
            }
        if key == "savings" and plan:
            return {
                "baseline_cost": round(plan.baseline_cost, 3),
                "optimized_cost": round(plan.cost, 3),
                "preheat_savings": round(plan.preheat_savings, 4)
                if plan.preheat_savings is not None
                else None,
                "until": _until(plan.steps[-1]),
            }
        if key == "validation":
            return {"period": "yesterday", **self.coordinator.validation_summary}
        usage = self.coordinator.usage
        if key in ("actual_energy_today", "actual_cost_today"):
            attrs = {
                "measured_slots": usage.measured_slots,
                "elapsed_slots": usage.elapsed_slots,
            }
            if key == "actual_cost_today":
                attrs.update(priced_slots=usage.priced_slots, solar_attribution=False)
            return attrs
        if key == "actual_cop":
            return {"matched_electric_and_thermal_slots": usage.cop_slots}
        if key == "energy_deviation":
            electric = self.coordinator.electric
            return {
                "compared_slots": usage.compared_slots,
                "model_samples": electric.samples if electric else 0,
                "validation_rmse_kw": round(electric.rmse_kw, 3) if electric else None,
            }
        if key == "predicted_energy" and plan:
            return {
                "until": _until(plan.steps[-1]),
                "learned_model": self.coordinator.electric is not None,
            }
        if key == "predicted_cost_tomorrow":
            return self._tomorrow(plan)[1]
        if key == "temperature" and plan:
            return {
                "forecast": [
                    {
                        "time": _until(item),
                        "temperature_c": round(item.rooms[self.zone_index], 2),
                    }
                    for item in plan.steps[:8]
                ]
            }
        if key == "confidence":
            model = self.coordinator.models[self.zone_index]
            return {
                "samples": model.samples,
                "validation_rmse_c": model.error,
                "air_capacity_kwh_per_k": model.air_capacity,
                "mass_capacity_kwh_per_k": model.mass_capacity,
                "mass_link_w_per_k": round(model.mass_link * 1000),
                "emitter_delay_hours": model.delay,
                "heating_gain": model.gain,
                "zone_exchange_w_per_k": dict(
                    zip(
                        zone_ids, (round(v * 1000) for v in model.coupling), strict=True
                    )
                ),
            }
        return {}
