"""Smart Heat Optimizer integration lifecycle."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .coordinator import HeatCoordinator

type HeatConfigEntry = ConfigEntry[HeatCoordinator]

PLATFORMS = (Platform.SENSOR,)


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
