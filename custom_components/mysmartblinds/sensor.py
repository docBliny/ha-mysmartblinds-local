"""Measurements of a blind."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import override

from bleak_retry_connector import NO_RSSI_VALUE
from homeassistant.components.bluetooth import async_last_service_info
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .blind.models import Sensors
from .coordinator import BlindConfigEntry, BlindCoordinator
from .entity import BlindEntity

PARALLEL_UPDATES = 0
# Only the signal strength is polled, which needs no connection.
SCAN_INTERVAL = timedelta(minutes=5)
# What adapters report if they did not measure it.
_NO_SIGNAL = (0, NO_RSSI_VALUE)


@dataclass(frozen=True, kw_only=True)
class BlindSensorDescription(SensorEntityDescription):
    """A measurement that a blind reports over a connection."""

    value_fn: Callable[[Sensors], float | None]


SENSORS = (
    BlindSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda sensors: sensors.battery_percent,
    ),
    BlindSensorDescription(
        key="window_temperature",
        translation_key="window_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=lambda sensors: sensors.window_temperature,
    ),
    BlindSensorDescription(
        key="battery_temperature",
        translation_key="battery_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda sensors: sensors.battery_temperature,
    ),
    BlindSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        suggested_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda sensors: sensors.battery_millivolts,
    ),
    BlindSensorDescription(
        key="solar_voltage",
        translation_key="solar_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        suggested_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda sensors: sensors.solar_millivolts,
    ),
    # The unit is unknown, so this only allows comparisons.
    BlindSensorDescription(
        key="light",
        translation_key="light",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda sensors: sensors.light,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlindConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            *(BlindSensor(coordinator, description) for description in SENSORS),
            LastContactSensor(coordinator),
        ]
    )
    async_add_entities([SignalStrengthSensor(coordinator)], update_before_add=True)


class BlindSensor(BlindEntity, SensorEntity):
    """A measurement."""

    entity_description: BlindSensorDescription

    def __init__(
        self, coordinator: BlindCoordinator, description: BlindSensorDescription
    ) -> None:
        """Create the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    @override
    def native_value(self) -> float | None:
        """Return the measurement."""
        sensors = self.coordinator.data.sensors
        return None if sensors is None else self.entity_description.value_fn(sensors)


class LastContactSensor(BlindEntity, SensorEntity):
    """When the measurements were last confirmed over a connection."""

    _attr_translation_key = "last_contact"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BlindCoordinator) -> None:
        """Create the sensor."""
        super().__init__(coordinator, "last_contact")

    @property
    @override
    def available(self) -> bool:
        """Always available, as this matters most when a blind is silent."""
        return True

    @property
    @override
    def native_value(self) -> datetime | None:
        """Return the time."""
        return self.coordinator.data.last_contact


class SignalStrengthSensor(BlindEntity, SensorEntity):
    """How well the blind is heard.

    It changes with every packet, so it is read every few minutes instead.
    """

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: BlindCoordinator) -> None:
        """Create the sensor."""
        super().__init__(coordinator, "signal_strength")

    @property
    @override
    def should_poll(self) -> bool:
        """Return True, unlike all other entities."""
        return True

    @override
    async def async_update(self) -> None:
        """Take the value from the last packet, without connecting."""
        # Only adapters that can connect matter for commands.
        info = async_last_service_info(
            self.hass, self.coordinator.address, connectable=True
        )
        self._attr_native_value = (
            None if info is None or info.rssi in _NO_SIGNAL else info.rssi
        )
