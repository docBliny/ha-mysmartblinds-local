"""Switches for the energy savings that a blind runs by itself."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, override

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .blind.models import EnergySettings
from .const import DOMAIN
from .coordinator import BlindConfigEntry, BlindCoordinator
from .entity import BlindEntity

# The coordinator combines changes that are made at the same time.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class BlindSwitchDescription(SwitchEntityDescription):
    """A switch and the setting it stands for."""

    value_fn: Callable[[EnergySettings], bool]
    setting: str


SWITCHES = (
    BlindSwitchDescription(
        key="energy_savings",
        translation_key="energy_savings",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda energy: energy.enabled,
        setting="enabled",
    ),
    BlindSwitchDescription(
        key="energy_savings_resume",
        translation_key="energy_savings_resume",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda energy: energy.resume,
        setting="resume",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlindConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches."""
    coordinator = entry.runtime_data
    if coordinator.has_energy_savings:
        async_add_entities(
            BlindSwitch(coordinator, description) for description in SWITCHES
        )


class BlindSwitch(BlindEntity, SwitchEntity):
    """A switch."""

    entity_description: BlindSwitchDescription

    def __init__(
        self, coordinator: BlindCoordinator, description: BlindSwitchDescription
    ) -> None:
        """Create the switch."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the setting, or None until it has been read.

        The entity stays available then, as it can be switched all the same.
        """
        energy = self.coordinator.data.energy
        return None if energy is None else self.entity_description.value_fn(energy)

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch it on."""
        await self.coordinator.async_change_energy(
            **{self.entity_description.setting: True}
        )

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch it off."""
        await self.coordinator.async_change_energy(
            **{self.entity_description.setting: False}
        )

    @override
    async def async_toggle(self, **kwargs: Any) -> None:
        """Switch it to the other state, which has to be known for that."""
        if self.is_on is None:
            await self.coordinator.async_check()
        if self.is_on is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unknown_state",
                translation_placeholders={"name": self.coordinator.name},
            )
        await super().async_toggle(**kwargs)
