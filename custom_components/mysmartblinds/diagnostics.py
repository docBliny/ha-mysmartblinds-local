"""Information for bug reports.

Users publish these files. Everything is listed one by one, because names, keys,
addresses and locations would slip in otherwise.
"""

from dataclasses import asdict
from typing import Any

from homeassistant.components.bluetooth import (
    BluetoothScanningMode,
    async_last_service_info,
    async_scanner_devices_by_address,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant

from .blind.codecs import decode_energy
from .blind.const import StatusFlag
from .blind.exceptions import BlindDataError
from .blind.schedule import decode_schedule
from .blind.settings import ENERGY, KINDS, RecordType, SettingsRecord
from .coordinator import BlindConfigEntry, BlindCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BlindConfigEntry
) -> dict[str, Any]:
    """Return what helps to find a problem."""
    # Missing if the entry could not be set up.
    coordinator: BlindCoordinator | None = getattr(entry, "runtime_data", None)
    return {
        "options": dict(entry.options),
        "bluetooth": _bluetooth(hass, entry.data[CONF_ADDRESS]),
        "blind": None if coordinator is None else _blind(coordinator),
    }


def _blind(coordinator: BlindCoordinator) -> dict[str, Any]:
    data = coordinator.data
    status = None if data.status is None else StatusFlag(data.status)
    return {
        "reachable": coordinator.reachable,
        "angle": data.angle,
        "status": None if status is None else [flag.name for flag in status],
        "sensors": None if data.sensors is None else asdict(data.sensors),
        "version": None if data.version is None else asdict(data.version),
        "last_contact": data.last_contact,
        "key_rejected": data.key_rejected,
        "clock": {
            "known": data.settings.clock_known,
            "set_at": data.clock.set_at,
        },
        "settings": {
            "question": data.settings.question,
            **{kind.name: _record(kind, data.settings.get(kind)) for kind in KINDS},
        },
        "last_error": coordinator.last_error,
        "unreachable_commands": coordinator.unreachable_commands,
        "update_interval": str(coordinator.update_interval),
        "last_update_success": coordinator.last_update_success,
    }


def _record(kind: RecordType, record: SettingsRecord) -> dict[str, Any]:
    return {
        "latest": _decoded(kind, record.latest),
        # Only what differs is worth a look.
        "ours": "same" if record.ours == record.latest else _decoded(kind, record.ours),
        "pending": record.pending is not None,
        "asked": record.asked is not None,
        "answer": record.answer,
        "replaced": len(record.replaced),
    }


def _decoded(kind: RecordType, data: bytes | None) -> dict[str, Any] | str | None:
    """Describe a record as it is stored.

    Events that follow the sun must not be converted to today's time, because the
    difference would give away the location.
    """
    if data is None:
        return None
    if kind is ENERGY:
        return asdict(decode_energy(data))
    try:
        schedule = decode_schedule(data)
    except BlindDataError as err:
        return str(err)
    return {
        "saved_at": schedule.saved_at,
        "events": [
            {
                **asdict(event),
                "at": event.at.isoformat("minutes"),
                "days": [day.name for day in sorted(event.days)],
            }
            for event in schedule.events
        ],
    }


def _mode(mode: BluetoothScanningMode | None) -> str | None:
    return None if mode is None else mode.value


def _bluetooth(hass: HomeAssistant, address: str) -> dict[str, Any]:
    info = async_last_service_info(hass, address, connectable=False)
    return {
        "last_packet": None
        if info is None
        else {
            "age": round(hass.loop.time() - info.time, 1),
            "signal_strength": info.rssi,
            "has_raw_data": info.raw is not None,
        },
        # Their names and sources contain addresses.
        "scanners": [
            {
                "type": type(device.scanner).__name__,
                "connectable": device.scanner.connectable,
                "requested_mode": _mode(device.scanner.requested_mode),
                "current_mode": _mode(device.scanner.current_mode),
                "signal_strength": device.advertisement.rssi,
            }
            for device in async_scanner_devices_by_address(
                hass, address, connectable=False
            )
        ],
    }
