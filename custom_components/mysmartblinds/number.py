"""Numbers for the energy savings that a blind runs by itself."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .blind.codecs import ENERGY_THRESHOLD_MAX, ENERGY_THRESHOLD_MIN
from .blind.models import EnergySettings
from .const import angle_to_percent, percent_to_angle
from .coordinator import BlindConfigEntry, BlindCoordinator
from .entity import BlindEntity

# The coordinator combines changes that are made at the same time.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class BlindNumberDescription(NumberEntityDescription):
    """A number and the setting it stands for."""

    value_fn: Callable[[EnergySettings], float]
    setting: str
    convert: Callable[[float], float]


NUMBERS = (
    BlindNumberDescription(
        key="energy_savings_temperature",
        translation_key="energy_savings_temperature",
        device_class=NumberDeviceClass.TEMPERATURE,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=ENERGY_THRESHOLD_MIN,
        native_max_value=ENERGY_THRESHOLD_MAX,
        # Larger steps would leave out whole degrees Fahrenheit.
        native_step=0.1,
        mode=NumberMode.BOX,
        value_fn=lambda energy: energy.threshold,
        setting="threshold",
        convert=lambda value: round(value, 1),
    ),
    BlindNumberDescription(
        key="energy_savings_position",
        translation_key="energy_savings_position",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        value_fn=lambda energy: angle_to_percent(energy.energy_angle),
        setting="energy_angle",
        convert=percent_to_angle,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlindConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the numbers."""
    coordinator = entry.runtime_data
    if coordinator.has_energy_savings:
        async_add_entities(
            BlindNumber(coordinator, description) for description in NUMBERS
        )


class BlindNumber(BlindEntity, NumberEntity):
    """A number."""

    entity_description: BlindNumberDescription

    def __init__(
        self, coordinator: BlindCoordinator, description: BlindNumberDescription
    ) -> None:
        """Create the number."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    @override
    def native_value(self) -> float | None:
        """Return the setting, or None until it has been read."""
        energy = self.coordinator.data.energy
        return None if energy is None else self.entity_description.value_fn(energy)

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Change the setting."""
        description = self.entity_description
        await self.coordinator.async_change_energy(
            **{description.setting: description.convert(value)}
        )
