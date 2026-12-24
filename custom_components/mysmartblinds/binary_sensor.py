"""Conditions that a blind reports."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .blind.const import StatusFlag
from .blind.schedule import has_enabled_events
from .coordinator import BlindConfigEntry, BlindCoordinator
from .entity import BlindEntity
from .models import BlindData

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class BlindBinarySensorDescription(BinarySensorEntityDescription):
    """A condition. None means unknown."""

    value_fn: Callable[[BlindData], bool | None]


def _any_of(flags: StatusFlag) -> Callable[[BlindData], bool | None]:
    """Return a condition that is on while any of these flags is set."""
    return lambda data: None if data.status is None else bool(data.status & flags)


def _is_uncalibrated(data: BlindData) -> bool | None:
    return None if data.status is None else not data.status & StatusFlag.CALIBRATED


def _is_saving_energy(data: BlindData) -> bool | None:
    """Return whether energy savings hold the blind in their position.

    The blind does not always clear these flags when they are switched off.
    """
    if data.status is None:
        return None
    if not (
        data.status & StatusFlag.ENERGY_SAVINGS_MOVED
        and data.status & StatusFlag.ENERGY_SAVINGS_ACTIVE
    ):
        return False
    return None if data.energy is None else data.energy.enabled


def _runs_schedule(data: BlindData) -> bool | None:
    latest = data.settings.schedule.latest
    if data.status is None or latest is None:
        return None
    return data.clock_runs and has_enabled_events(latest)


BINARY_SENSORS = (
    BlindBinarySensorDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_any_of(StatusFlag.CHARGING_SOLAR | StatusFlag.CHARGING_USB),
    ),
    BlindBinarySensorDescription(
        key="energy_savings_active",
        translation_key="energy_savings_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_is_saving_energy,
    ),
    BlindBinarySensorDescription(
        key="low_voltage_lockout",
        translation_key="low_voltage_lockout",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_any_of(StatusFlag.LOW_VOLTAGE_LOCKOUT),
    ),
    BlindBinarySensorDescription(
        key="calibration",
        translation_key="calibration",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_is_uncalibrated,
    ),
    BlindBinarySensorDescription(
        key="schedule",
        translation_key="schedule",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_runs_schedule,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlindConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors."""
    async_add_entities(
        BlindBinarySensor(entry.runtime_data, description)
        for description in BINARY_SENSORS
    )


class BlindBinarySensor(BlindEntity, BinarySensorEntity):
    """A condition."""

    entity_description: BlindBinarySensorDescription

    def __init__(
        self, coordinator: BlindCoordinator, description: BlindBinarySensorDescription
    ) -> None:
        """Create the binary sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the condition applies."""
        return self.entity_description.value_fn(self.coordinator.data)
