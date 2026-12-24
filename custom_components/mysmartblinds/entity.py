"""Base for all entities of a blind."""

import logging
from typing import override

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import MANUFACTURER
from .coordinator import BlindCoordinator

_LOGGER = logging.getLogger(__name__)


class BlindEntity(CoordinatorEntity[BlindCoordinator]):
    """An entity of a blind."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BlindCoordinator, key: str | None = None) -> None:
        """Attach the entity to the blind's device. The cover has no key."""
        super().__init__(coordinator)
        address = coordinator.address
        self._attr_unique_id = f"{address}-{key}" if key else address
        version = coordinator.data.version
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, address)},
            name=coordinator.config_entry.title,
            manufacturer=MANUFACTURER,
            sw_version=version.motor_firmware if version else None,
            hw_version=str(version.hardware) if version else None,
        )

    @property
    @override
    def available(self) -> bool:
        """Return whether the blind can be heard.

        A failed check does not count, or it would disable the controls for hours.
        """
        return self.coordinator.reachable

    @override
    async def async_update(self) -> None:
        """Read the blind when homeassistant.update_entity is called."""
        if not self.enabled:
            return
        # Entities that are updated together share one check, and one warning.
        is_first = not self.coordinator.is_checking
        try:
            await self.coordinator.async_check()
        except HomeAssistantError as err:
            if is_first:
                # Home Assistant would log this with a traceback.
                _LOGGER.warning("%s", err)
