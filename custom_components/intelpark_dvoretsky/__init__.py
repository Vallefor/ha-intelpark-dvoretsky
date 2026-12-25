"""The Дворецкий (Интеллект-Парк) integration."""

from __future__ import annotations

from typing import TypeAlias

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import IntelparkApiClient
from .const import PLATFORMS
from .coordinator import IntelparkDataUpdateCoordinator

IntelparkConfigEntry: TypeAlias = ConfigEntry[IntelparkDataUpdateCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: IntelparkConfigEntry) -> bool:
    """Set up Дворецкий (Интеллект-Парк) from a config entry."""
    session = async_get_clientsession(hass)
    client = IntelparkApiClient(session)
    coordinator = IntelparkDataUpdateCoordinator(hass, client, entry)

    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(
    hass: HomeAssistant, entry: IntelparkConfigEntry
) -> None:
    """Reload integration when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: IntelparkConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_entry_platforms(entry, PLATFORMS)
