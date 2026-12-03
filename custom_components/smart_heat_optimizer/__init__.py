"""Smart Heat Optimizer integration lifecycle."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store

from .archive import Archive
from .const import DOMAIN
from .coordinator import HeatCoordinator
from .dashboard import async_setup_dashboard, loaded_entry

type HeatConfigEntry = ConfigEntry[HeatCoordinator]

PLATFORMS = (Platform.SENSOR,)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the read API once for all config-entry reloads."""
    await async_setup_dashboard(hass)

    async def train(call: ServiceCall) -> None:
        entry = loaded_entry(hass)
        if entry is None:
            raise HomeAssistantError("Smart Heat Optimizer is niet geladen.")
        if not entry.runtime_data.async_train_now():
            raise HomeAssistantError("Er loopt al een training.")

    async_register_admin_service(hass, DOMAIN, "train", train)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HeatConfigEntry) -> bool:
    """Load persisted models and expose the optimizer telemetry."""
    coordinator = HeatCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HeatConfigEntry) -> bool:
    """Unload entities and release optimizer-owned setpoints."""
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_stop()
        return True
    return False


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete local state when the installation is removed."""
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
    await hass.async_add_executor_job(
        Archive.remove,
        hass.config.path(".storage", f"{DOMAIN}.{entry.entry_id}.sqlite"),
    )
