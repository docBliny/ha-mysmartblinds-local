"""The MySmartBlinds integration."""

import logging

from bleak_retry_connector import close_stale_connections_by_address
from homeassistant.components import bluetooth
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_KEY, DOMAIN
from .coordinator import DATA_CLOCKS_SET, BlindConfigEntry, BlindCoordinator, storage
from .keys import async_remember_key
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.COVER,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, which exist even while no blind is loaded."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BlindConfigEntry) -> bool:
    """Set up a blind. This must not connect, or every restart would cost battery."""
    try:
        coordinator = BlindCoordinator(hass, entry)
    except ValueError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_key"
        ) from err
    await coordinator.async_load()
    entry.runtime_data = coordinator
    entry.async_create_background_task(
        hass, _async_drop_old_connection(coordinator.address), f"{DOMAIN} clean-up"
    )

    async def stop(_: Event) -> None:
        await coordinator.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))
    entry.async_on_unload(coordinator.async_start())
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if coordinator.data.key_rejected:
        # Home Assistant forgot this request during the restart.
        entry.async_start_reauth(hass)
    return True


async def _async_drop_old_connection(address: str) -> None:
    """End a connection that has survived a crash, as a blind only accepts one."""
    try:
        await close_stale_connections_by_address(address)
    except Exception:
        _LOGGER.exception("Could not look for old connections")


async def async_unload_entry(hass: HomeAssistant, entry: BlindConfigEntry) -> bool:
    """Unload a blind."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: BlindConfigEntry) -> None:
    """Keep the key of a removed blind, but nothing else."""
    address = entry.data[CONF_ADDRESS]
    await async_remember_key(hass, address, entry.data.get(CONF_KEY))
    await storage(hass, entry).async_remove()
    hass.data.get(DATA_CLOCKS_SET, {}).pop(entry.entry_id, None)
    # Offer the blind again, which is where the remembered key is used.
    if bluetooth.DOMAIN in hass.config.components:
        bluetooth.async_rediscover_address(hass, address)
