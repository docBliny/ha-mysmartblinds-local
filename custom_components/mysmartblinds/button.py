"""Buttons that connect to a blind right away."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, override

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BlindConfigEntry, BlindCoordinator
from .entity import BlindEntity

# The client queues commands.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class BlindButtonDescription(ButtonEntityDescription):
    """A button and what it does."""

    press_fn: Callable[[BlindCoordinator], Awaitable[Any]]


BUTTONS = (
    BlindButtonDescription(
        key="identify",
        device_class=ButtonDeviceClass.IDENTIFY,
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=lambda coordinator: coordinator.async_identify(),
    ),
    BlindButtonDescription(
        key="refresh",
        translation_key="refresh",
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=lambda coordinator: coordinator.async_check(),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlindConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons."""
    async_add_entities(
        BlindButton(entry.runtime_data, description) for description in BUTTONS
    )


class BlindButton(BlindEntity, ButtonEntity):
    """A button."""

    entity_description: BlindButtonDescription

    def __init__(
        self, coordinator: BlindCoordinator, description: BlindButtonDescription
    ) -> None:
        """Create the button."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @override
    async def async_press(self) -> None:
        """Do what the button is for."""
        await self.entity_description.press_fn(self.coordinator)
