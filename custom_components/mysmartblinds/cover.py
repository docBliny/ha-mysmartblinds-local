"""The slats of a blind."""

from typing import Any, override

from homeassistant.components.cover import (
    ATTR_TILT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .blind.const import ANGLE_CLOSED_DOWN, ANGLE_CLOSED_UP
from .const import (
    CLOSE_DOWN,
    CLOSE_UP,
    CONF_CLOSE_DIRECTION,
    CONF_OPEN_POSITION,
    DEFAULT_OPEN_POSITION,
    angle_to_percent,
)
from .coordinator import BlindConfigEntry, BlindCoordinator
from .entity import BlindEntity

# The client queues commands, and newer moves must be able to replace older ones.
PARALLEL_UPDATES = 0

TILT_CLOSED_DOWN = 0
TILT_CLOSED_UP = 100
# Blinds rest up to 4 steps short of an end, but the tilt must reach 0 and 100.
END_TOLERANCE = 10


def angle_to_tilt(angle: int) -> int:
    """Convert 0-200 to 0-100."""
    if angle <= ANGLE_CLOSED_DOWN + END_TOLERANCE:
        return TILT_CLOSED_DOWN
    if angle >= ANGLE_CLOSED_UP - END_TOLERANCE:
        return TILT_CLOSED_UP
    return angle_to_percent(angle)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlindConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the cover."""
    async_add_entities([BlindCover(entry.runtime_data)])


class BlindCover(BlindEntity, CoverEntity):
    """Slats that are open in the middle and closed at both ends."""

    _attr_name = None
    _attr_device_class = CoverDeviceClass.BLIND
    # The slats only tilt. Opening and closing do the same, because an action for
    # several covers fails for all of them if one does not support it, and because
    # most voice assistants know nothing else.
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.OPEN_TILT
        | CoverEntityFeature.CLOSE_TILT
        | CoverEntityFeature.SET_TILT_POSITION
    )
    _attr_closed_tilt_positions = [TILT_CLOSED_DOWN, TILT_CLOSED_UP]

    def __init__(self, coordinator: BlindCoordinator) -> None:
        """Apply the options."""
        super().__init__(coordinator)
        options = coordinator.config_entry.options
        self._open_position = int(
            options.get(CONF_OPEN_POSITION, DEFAULT_OPEN_POSITION)
        )
        self._attr_open_tilt_position = self._open_position
        closes_up = options.get(CONF_CLOSE_DIRECTION, CLOSE_DOWN) == CLOSE_UP
        self._close_position = TILT_CLOSED_UP if closes_up else TILT_CLOSED_DOWN

    @property
    @override
    def current_cover_tilt_position(self) -> int | None:
        """Return the tilt, where 0 and 100 are closed."""
        data = self.coordinator.data
        if data.angle is None or not data.is_calibrated:
            return None
        return angle_to_tilt(data.angle)

    @property
    @override
    def is_closed(self) -> bool | None:
        """Return whether the slats are closed in either direction."""
        if (tilt := self.current_cover_tilt_position) is None:
            return None
        return tilt in (TILT_CLOSED_DOWN, TILT_CLOSED_UP)

    @property
    @override
    def is_opening(self) -> bool:
        """Return whether the slats move towards the middle."""
        return self.coordinator.target is not None and not self._is_closing()

    @property
    @override
    def is_closing(self) -> bool:
        """Return whether the slats move towards an end."""
        return self.coordinator.target is not None and self._is_closing()

    def _is_closing(self) -> bool:
        target, angle = self.coordinator.target, self.coordinator.data.angle
        if target is None:
            return False
        if angle_to_tilt(target) in (TILT_CLOSED_DOWN, TILT_CLOSED_UP):
            return True
        if angle is None or target == self._open_position * 2:
            return False
        middle = (ANGLE_CLOSED_DOWN + ANGLE_CLOSED_UP) // 2
        return abs(target - middle) > abs(angle - middle)

    @override
    async def async_open_cover_tilt(self, **kwargs: Any) -> None:
        """Open the slats."""
        await self.coordinator.async_move(self._open_position * 2)

    @override
    async def async_close_cover_tilt(self, **kwargs: Any) -> None:
        """Close the slats in the chosen direction."""
        await self.coordinator.async_move(self._close_position * 2)

    @override
    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the slats."""
        await self.async_open_cover_tilt()

    @override
    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the slats."""
        await self.async_close_cover_tilt()

    @override
    async def async_toggle(self, **kwargs: Any) -> None:
        """Open or close the slats."""
        await self.async_toggle_tilt()

    @override
    async def async_toggle_tilt(self, **kwargs: Any) -> None:
        """Open or close the slats, or reverse them while they move."""
        target = self.coordinator.target
        if target is None:
            await super().async_toggle_tilt(**kwargs)
        elif angle_to_tilt(target) in (TILT_CLOSED_DOWN, TILT_CLOSED_UP):
            await self.async_open_cover_tilt()
        else:
            await self.async_close_cover_tilt()

    @override
    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Move the slats to a position."""
        await self.coordinator.async_move(kwargs[ATTR_TILT_POSITION] * 2)
