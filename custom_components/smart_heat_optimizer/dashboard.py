"""Authenticated forecast archive API and Lovelace resource."""

from datetime import UTC, date, datetime
from pathlib import Path

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .archive import time_ms
from .const import DOMAIN, SLOT_SECONDS
from .series import quarter_prices
from .validation import validate


async def async_setup_dashboard(hass: HomeAssistant) -> None:
    """Expose the module on HA's existing HTTP server and register the read API."""
    websocket_api.async_register_command(hass, dashboard)
    websocket_api.async_register_command(hass, set_comfort)
    if getattr(hass, "http", None) is not None:
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    f"/{DOMAIN}/dashboard.js",
                    str(Path(__file__).parent / "www/dashboard.js"),
                    False,
                ),
            ]
        )


@callback
def _loaded_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Get the integration's single active entry."""
    return next(
        (
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
        ),
        None,
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_comfort",
        vol.Required("entity_id"): str,
        vol.Required("temperature"): vol.Any(int, float),
    }
)
@callback
def set_comfort(hass: HomeAssistant, connection, msg: dict) -> None:
    """Save an administrator's selected comfort temperature."""
    entry = _loaded_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], "not_loaded", "Smart Heat Optimizer is niet geladen."
        )
        return
    try:
        value = entry.runtime_data.async_set_comfort(
            msg["entity_id"], msg["temperature"]
        )
    except ValueError as error:
        connection.send_error(msg["id"], "invalid_setpoint", str(error))
        return
    connection.send_result(msg["id"], {"temperature": value})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/history",
        vol.Optional("mode", default="planning"): vol.In(
            ("planning", "comparison", "runs", "run")
        ),
        vol.Optional("days", default=1): vol.In((1, 7, 30)),
        vol.Optional("day"): str,
        vol.Optional("id_of_run"): vol.All(int, vol.Range(min=1, max=2**63 - 1)),
        vol.Optional("before_id"): vol.All(int, vol.Range(min=1, max=2**63 - 1)),
    }
)
@websocket_api.async_response
async def dashboard(hass: HomeAssistant, connection, msg: dict) -> None:
    """Return bounded forecast data on demand without embedding it in states."""
    user = connection.user
    if not user.is_admin and not user.permissions.access_all_entities(POLICY_READ):
        connection.send_error(
            msg["id"], "unauthorized", "Entity read access is required"
        )
        return
    entry = _loaded_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], "not_loaded", "Smart Heat Optimizer is not loaded"
        )
        return

    coordinator = entry.runtime_data
    archive = coordinator.archive
    mode = msg["mode"]
    now = datetime.now(UTC)
    today, tomorrow, end = coordinator.day_bounds(now)
    day = now.astimezone(coordinator.source.price_zone).date().isoformat()
    job = hass.async_add_executor_job
    if mode != "planning" and not coordinator.archive_ready:
        connection.send_error(
            msg["id"], "archive_unavailable", "The forecast archive is unavailable"
        )
        return

    if mode == "runs":
        requested = msg.get("day", day)
        try:
            requested = date.fromisoformat(requested).isoformat()
        except ValueError:
            connection.send_error(
                msg["id"], "invalid_format", "Expected an ISO calendar date"
            )
            return
        runs = await job(archive.runs, requested, msg.get("before_id", 2**63 - 1))
        connection.send_result(msg["id"], runs)
        return
    if mode == "run":
        result = await job(archive.run, msg.get("id_of_run", 0))
        if result is None:
            connection.send_error(msg["id"], "not_found", "Forecast run not found")
        else:
            connection.send_result(msg["id"], result)
        return

    anchor = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_plan"
    )
    zones = [
        {
            "id": zone.entity_id,
            "name": state.name
            if (state := hass.states.get(zone.entity_id))
            else zone.entity_id,
            "comfort": zone.comfort,
            "lower": zone.lower,
            "upper": zone.upper,
            "active_target": thermostat.target,
        }
        for zone, thermostat in zip(
            coordinator.zones, coordinator.source.thermostats(), strict=True
        )
    ]
    metadata = {
        "zones": zones,
        "anchor": anchor,
        "currency": hass.config.currency,
        "time_zone": hass.config.time_zone,
        "can_set_comfort": user.is_admin,
    }
    if mode == "comparison":
        bounds = coordinator.history_bounds(now, msg["days"])
        rows = await job(archive.comparison, bounds)
        scores = await job(validate, rows)
        connection.send_result(
            msg["id"],
            {
                **metadata,
                "rows": rows,
                "metrics": scores,
                "start_ms": bounds[0][1] * 1000,
                "end_ms": bounds[-1][2] * 1000,
            },
        )
        return

    reference = await job(archive.reference, day) if coordinator.archive_ready else None
    tomorrow_day = tomorrow.astimezone(coordinator.source.price_zone).date().isoformat()
    next_reference = (
        await job(archive.reference, tomorrow_day)
        if coordinator.archive_ready
        else None
    )
    active = coordinator.data.plan
    live = coordinator.plan_payload(active) if active else None
    prices = quarter_prices(
        coordinator.source.prices(now), int(today.timestamp()), int(end.timestamp())
    )
    current_slot = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS
    observed = (
        await job(archive.observed_setpoints, int(today.timestamp()), current_slot)
        if coordinator.archive_ready
        else {}
    )
    # Historical projections remain accessible in the pinned view. Keep the
    # current setpoint series limited to a single live solve plus observed history.
    rows = {
        int(tick) * 1000: {
            "start_ms": int(tick) * 1000,
            "end_ms": (int(tick) + SLOT_SECONDS) * 1000,
            "price": price,
            "zones": {},
        }
        for tick, price in prices.items()
    }
    for source in (reference, next_reference, live):
        if not source:
            continue
        for step in source["steps"]:
            tick = step["start_ms"] // (1000 * SLOT_SECONDS) * (1000 * SLOT_SECONDS)
            if not time_ms(today) <= tick < time_ms(end):
                continue
            rows[tick] = {
                **step,
                "zones": {
                    zone["id"]: {
                        "temperature": received,
                        "target": target
                        if source is live and step["end_ms"] > time_ms(now)
                        else None,
                        "lower": zone["lower"],
                        "upper": zone["upper"],
                    }
                    for zone, received, target in zip(
                        source["zones"], step["rooms"], step["targets"], strict=True
                    )
                },
            }
    for tick, targets in observed.items():
        row = rows.setdefault(
            tick * 1000,
            {
                "start_ms": tick * 1000,
                "end_ms": (tick + SLOT_SECONDS) * 1000,
                "zones": {},
            },
        )
        for zone_id, target in targets.items():
            row["zones"].setdefault(zone_id, {})["actual_target"] = target
    connection.send_result(
        msg["id"],
        {
            **metadata,
            "rows": [rows[tick] for tick in sorted(rows)],
            "start_ms": time_ms(today),
            "end_ms": time_ms(end),
            "tomorrow_ms": time_ms(tomorrow),
            "references": [
                {key: run[key] for key in ("id", "created_ms", "day", "kind")}
                for run in (reference, next_reference)
                if run
            ],
            "forecast_steps": len(live["steps"]) if live else 0,
            "simulation": coordinator.settings["simulation"],
            "min_change_minutes": coordinator.settings["min_change_minutes"],
        },
    )
