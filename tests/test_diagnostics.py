"""Tests for diagnostics, which users publish."""

from dataclasses import replace
from datetime import time
import json
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.mysmartblinds.blind.exceptions import BlindUnreachableError
from custom_components.mysmartblinds.blind.models import ScheduleEvent, Weekday
from custom_components.mysmartblinds.blind.schedule import encode_schedule

from .blind.simulator import ENERGY, UNUSED_ENERGY, SimulatedBlind
from .helpers import (
    ADDRESS,
    KEY,
    SCANNER_ADDRESS,
    broadcast,
    make_entry,
    raw_packet,
    scanner_device,
    setup,
)


async def _download(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, entry: MockConfigEntry
) -> Any:
    """Download the file and check that nothing private is in it."""
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(data).lower()
    packed = ADDRESS.replace(":", "").lower()
    mirrored = bytes.fromhex(packed)[::-1].hex()
    location = "none"
    if coordinator := getattr(entry, "runtime_data", None):
        location = coordinator.data.clock.location or "none"
    for secret in (
        ADDRESS,
        packed,
        mirrored,
        KEY,
        "kitchen",
        location,
        "latitude",
        SCANNER_ADDRESS,
        "hall-proxy",
    ):
        assert secret.lower() not in text.replace("null", ""), secret
    return data


async def test_diagnostics(
    hass: HomeAssistant, client: AsyncMock, hass_client: ClientSessionGenerator
) -> None:
    """They contain what is needed to find a problem."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, 100, raw=raw_packet(100))
    await entry.runtime_data.async_check()
    client.move.side_effect = BlindUnreachableError("asleep")
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_move(0)
    with patch(
        "custom_components.mysmartblinds.diagnostics.async_scanner_devices_by_address",
        return_value=[scanner_device(BluetoothScanningMode.AUTO)],
    ):
        data = await _download(hass, hass_client, entry)
    assert data["bluetooth"]["scanners"] == [
        {
            "type": "MagicMock",
            "connectable": True,
            "requested_mode": "auto",
            "current_mode": "passive",
            "signal_strength": -60,
        }
    ]
    assert data["options"] == dict(entry.options)
    assert data["bluetooth"]["last_packet"]["signal_strength"] == -127
    assert data["bluetooth"]["last_packet"]["has_raw_data"]
    blind = data["blind"]
    assert blind["angle"] == 100
    assert blind["status"] == ["CALIBRATED", "CLOCK_VALID", "PAIRED", "KEY_VALID"]
    assert blind["sensors"]["battery_percent"] == 59
    assert blind["version"]["motor_firmware"] == "2.03"
    assert blind["clock"]["known"]
    assert blind["clock"]["set_at"]
    assert "location" not in blind["clock"]
    assert blind["last_error"] == "BlindUnreachableError"
    assert blind["unreachable_commands"] == 1
    assert blind["update_interval"] == "6:00:00"
    # Something that has no sensible text would appear as its Python type.
    assert "__type" not in json.dumps(data)


async def test_diagnostics_of_the_settings(
    hass: HomeAssistant, used_blind: SimulatedBlind, hass_client: ClientSessionGenerator
) -> None:
    """The times of events that follow the sun would give away the location."""
    sunset = ScheduleEvent(at=time(17), days=frozenset({Weekday.MONDAY}), angle=0)
    sunset = replace(sunset, follow_sun=True)
    used_blind.set_up(encode_schedule([sunset], dt_util.utcnow()), ENERGY)
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    settings = (await _download(hass, hass_client, entry))["blind"]["settings"]
    assert not settings["question"]
    (event,) = settings["schedule"]["latest"]["events"]
    assert (event["at"], event["days"]) == ("17:00", ["MONDAY"])
    assert settings["schedule"]["ours"] == "same"
    assert settings["energy"]["latest"]["threshold"] == 32.0


async def test_diagnostics_of_a_damaged_schedule(
    hass: HomeAssistant, used_blind: SimulatedBlind, hass_client: ClientSessionGenerator
) -> None:
    """That is when they are needed."""
    used_blind.set_up(b"\x40\xef\xdb\x31" + b"\xc2\xff\xbe\x64" * 3, UNUSED_ENERGY)
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    settings = (await _download(hass, hass_client, entry))["blind"]["settings"]
    assert isinstance(settings["schedule"]["latest"], str)
    assert settings["schedule"]["ours"] is None


async def test_scanner_without_a_known_mode(
    hass: HomeAssistant, client: AsyncMock, hass_client: ClientSessionGenerator
) -> None:
    """Some do not tell."""
    entry = make_entry()
    await setup(hass, entry)
    with patch(
        "custom_components.mysmartblinds.diagnostics.async_scanner_devices_by_address",
        return_value=[scanner_device(None)],
    ):
        data = await _download(hass, hass_client, entry)
    assert data["bluetooth"]["scanners"][0]["requested_mode"] is None


async def test_diagnostics_of_a_new_blind(
    hass: HomeAssistant, client: AsyncMock, hass_client: ClientSessionGenerator
) -> None:
    """Nothing is known yet."""
    entry = make_entry()
    await setup(hass, entry)
    data = await _download(hass, hass_client, entry)
    assert data["bluetooth"] == {"last_packet": None, "scanners": []}
    assert data["blind"]["status"] is None


async def test_diagnostics_after_a_failed_setup(
    hass: HomeAssistant, bluetooth: None, hass_client: ClientSessionGenerator
) -> None:
    """Then they matter most."""
    entry = make_entry(key="damaged")
    await setup(hass, entry)
    data = await _download(hass, hass_client, entry)
    assert data["blind"] is None
