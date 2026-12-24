"""Tests for setting up, unloading and removing blinds."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from habluetooth import get_manager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_ADDRESS,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.mysmartblinds.blind.settings import (
    OldSettings,
    Settings,
    SettingsRecord,
)
from custom_components.mysmartblinds.const import CONF_KEY, DOMAIN
from custom_components.mysmartblinds.coordinator import DATA_CLOCKS_SET
from custom_components.mysmartblinds.keys import (
    async_remember_key,
    async_remembered_keys,
)
from custom_components.mysmartblinds.models import BlindData

from .blind.simulator import ENERGY, UNUSED_ENERGY, SimulatedBlind
from .helpers import (
    ADDRESS,
    KEY,
    OTHER_ADDRESS,
    READY,
    VERSION,
    bluetooth_device,
    broadcast,
    cover_state,
    make_entry,
    make_mock_client,
    raw_packet,
    setup,
    state,
    tilt,
)

STORED: dict[str, Any] = {
    "angle": 200,
    "status": int(READY),
    "sensors": {
        "battery_percent": 59,
        "battery_millivolts": 3288,
        "solar_millivolts": 4988,
        "window_temperature": 21.6,
        "battery_temperature": 27.3,
        "light": 16,
    },
    "version": {
        "motor_firmware": "2.03",
        "bluetooth_firmware": "2.00",
        "hardware": 13,
        "protocol": 3,
    },
    "last_contact": "2026-12-23T10:00:00+00:00",
    "failed_at": None,
    "clock": {"set_at": None, "location": None},
    "settings": {"clock_known": False},
    "key_rejected": False,
    "restarted": False,
}


def _store(storage: dict[str, Any], entry_id: str, data: Any) -> None:
    storage[f"{DOMAIN}.{entry_id}"] = {"version": 1, "minor_version": 1, "data": data}


async def test_restart_and_reload_do_not_connect(
    hass: HomeAssistant, client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The last state is back at once, without using any battery."""
    broadcast(hass, None)
    entry = make_entry()
    _store(hass_storage, entry.entry_id, STORED)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert tilt(hass) == 100
    for _ in range(3):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert tilt(hass) == 100
    client.read.assert_not_called()
    client.move.assert_not_called()
    device = bluetooth_device(hass, entry)
    assert (device.sw_version, device.hw_version) == ("2.03", "13")


@pytest.mark.parametrize(
    "damage",
    [
        {},
        {"angle": 201},
        {"angle": "half"},
        {"sensors": {"unknown": 1}},
        {"sensors": {**STORED["sensors"], "battery_percent": "59"}},
        {"last_contact": "yesterday"},
        {"last_contact": "2026-12-23T10:00:00"},
        {"failed_at": "2026-12-23T10:00:00"},
        {"clock": {"set_at": None, "location": "zz"}},
        {"clock": {"set_at": "2026-12-23T10:00:00", "location": None}},
        {"settings": {"schedule": None}},
        "text",
        [1],
    ],
)
async def test_damaged_storage_does_not_prevent_setup(
    hass: HomeAssistant, client: AsyncMock, hass_storage: dict[str, Any], damage: Any
) -> None:
    """The blind starts as unknown and remains usable."""
    broadcast(hass, None)
    entry = make_entry()
    data = damage
    if isinstance(damage, dict):
        data = {**STORED, **damage} if damage else {"angle": 5}
    _store(hass_storage, entry.entry_id, data)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert cover_state(hass) == STATE_UNKNOWN
    await entry.runtime_data.async_check()
    await hass.async_block_till_done()
    assert tilt(hass) == 50


async def test_unreadable_storage_does_not_prevent_setup(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """Not even an error while reading the file matters."""
    broadcast(hass, None)
    entry = make_entry()
    with patch(
        "custom_components.mysmartblinds.coordinator.Store.async_load",
        side_effect=OSError,
    ):
        await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED


async def test_state_is_saved_on_unload_and_stop(
    hass: HomeAssistant, client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """Nothing is lost if Home Assistant stops right after a change."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(42))
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{entry.entry_id}"
    assert hass_storage[key]["data"]["angle"] == 42
    client.close.assert_awaited()


async def test_unload_survives_errors(hass: HomeAssistant, client: AsyncMock) -> None:
    """A failed unload would require a restart."""
    entry = make_entry()
    await setup(hass, entry)
    client.close.side_effect = RuntimeError
    assert await hass.config_entries.async_unload(entry.entry_id)
    client.close.side_effect = None
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_unload_is_refused_if_the_cover_stays(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """The client must keep running for as long as the cover exists."""
    entry = make_entry()
    await setup(hass, entry)
    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ):
        assert not await hass.config_entries.async_unload(entry.entry_id)
    client.close.assert_not_called()


async def test_removal_keeps_only_the_key(
    hass: HomeAssistant,
    client: AsyncMock,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A lost key would mean a reset and calibrating again."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(42))
    coordinator = entry.runtime_data
    await coordinator.async_check()
    broadcast(hass, None, raw=raw_packet(42))
    assert entry.entry_id in hass.data[DATA_CLOCKS_SET]
    await hass.config_entries.async_remove(entry.entry_id)
    assert not hass.data[DATA_CLOCKS_SET]
    # A move that ends late must not bring the file back.
    coordinator._async_contacted(state())  # noqa: SLF001
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage
    assert await async_remembered_keys(hass, ADDRESS) == [KEY]
    assert await async_remembered_keys(hass, "00:00:00:00:00:00") == []


async def test_settings_survive_a_restart(
    hass: HomeAssistant, old_blind: SimulatedBlind, hass_storage: dict[str, Any]
) -> None:
    """Otherwise, a blind that was reset could not get them back."""
    entry = make_entry()
    await setup(hass, entry)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    before = coordinator.data
    assert before.settings.question
    for settings in (
        before.settings,
        before.settings.answered(OldSettings.CLEAR),
        Settings(
            clock_known=True,
            energy=SettingsRecord(latest=ENERGY, ours=ENERGY, replaced=(b"1234",))
            .sending(UNUSED_ENERGY, ENERGY)
            .ask(ENERGY),
        ),
    ):
        coordinator.data = replace(before, settings=settings)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        # It has to be plain JSON as well.
        text = json.dumps(hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"])
        assert BlindData.from_dict(json.loads(text)) == coordinator.data
        coordinator = entry.runtime_data
        assert coordinator.data.settings == settings


@pytest.mark.parametrize(
    "damage",
    [
        {"latest": "zz"},
        {"latest": "40"},
        {"ours": 5},
        {"answer": "maybe"},
        {"replaced": None},
        {"asked": ["40"]},
    ],
)
async def test_damaged_record_harms_nothing_else(
    hass: HomeAssistant,
    used_blind: SimulatedBlind,
    hass_storage: dict[str, Any],
    damage: dict[str, Any],
) -> None:
    """The next check reads it again anyway."""
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    data = entry.runtime_data.data.as_dict()
    data["settings"]["energy"] |= damage
    await hass.config_entries.async_unload(entry.entry_id)
    _store(hass_storage, entry.entry_id, data)
    assert await hass.config_entries.async_setup(entry.entry_id)
    restored = entry.runtime_data.data
    assert restored.angle == 100
    assert restored.settings.schedule.ours
    assert restored.settings.energy == SettingsRecord()
    await entry.runtime_data.async_check()
    assert entry.runtime_data.data.settings.energy.latest == ENERGY


async def test_changes_are_saved_while_running(
    hass: HomeAssistant,
    client: AsyncMock,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A power cut costs half a minute at most."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(42))
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert (stored["angle"], stored["last_contact"]) == (42, None)
    await entry.runtime_data.async_move(0)
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert stored["angle"] == 0
    assert stored["last_contact"] is not None


async def test_removal_without_bluetooth(
    hass: HomeAssistant, client: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing can be discovered then, which is not an error."""
    entry = make_entry()
    await setup(hass, entry)
    hass.config.components.remove("bluetooth")
    with patch(
        "custom_components.mysmartblinds.bluetooth.async_rediscover_address",
        side_effect=RuntimeError,
    ):
        await hass.config_entries.async_remove(entry.entry_id)
    hass.config.components.add("bluetooth")
    assert "Error calling entry remove callback" not in caplog.text


async def test_keys_of_several_blinds(hass: HomeAssistant) -> None:
    """Removing blinds together must not lose any key, or reveal them."""
    saved: dict[str, list[str]] = {}
    options = {}

    class SlowStore:
        path = "removed_keys"

        def __init__(self, *_: Any, **kwargs: Any) -> None:
            options.update(kwargs)

        async def async_load(self) -> dict[str, list[str]]:
            await asyncio.sleep(0)
            return dict(saved)

        async def async_save(self, data: dict[str, list[str]]) -> None:
            await asyncio.sleep(0)
            saved.clear()
            saved.update(data)

    with (
        patch("custom_components.mysmartblinds.keys.Store", SlowStore),
        patch("custom_components.mysmartblinds.keys._read_keys", lambda _: saved),
    ):
        await asyncio.gather(
            *(async_remember_key(hass, str(number), KEY) for number in range(3))
        )
    assert saved == {"0": [KEY], "1": [KEY], "2": [KEY]}
    # Atomic writes are on the disk before the blind learns its key.
    assert options == {"private": True, "atomic_writes": True}


async def test_keys_are_never_replaced(
    hass: HomeAssistant, client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The entry may have an old key, or a damaged one, when it is removed."""
    hass_storage["mysmartblinds.removed_keys"] = {
        "version": 1,
        "data": {ADDRESS: ["0a0b0c0d0e0f"], "damaged": 1},
    }
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_remove(entry.entry_id)
    assert await async_remembered_keys(hass, ADDRESS) == ["0a0b0c0d0e0f", KEY]
    for key in (KEY, None, "", "xyz", 5, "0102"):
        await async_remember_key(hass, ADDRESS, key)
    assert await async_remembered_keys(hass, ADDRESS) == ["0a0b0c0d0e0f", KEY]
    assert await async_remembered_keys(hass, "damaged") == []


async def test_removal_with_a_full_disk(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The key is saved as soon as there is space again."""
    with patch("custom_components.mysmartblinds.keys._read_keys", return_value=None):
        await async_remember_key(hass, ADDRESS, KEY)
    assert "could not be saved" in caplog.text
    assert KEY not in caplog.text
    assert await async_remembered_keys(hass, ADDRESS) == [KEY]
    with patch(
        "custom_components.mysmartblinds.keys._read_keys",
        side_effect=[None, {ADDRESS: [KEY]}],
    ) as read:
        for calls in (1, 2, 2):
            freezer.tick(61)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            assert read.call_count == calls


async def test_unload_stops_listening(hass: HomeAssistant, client: AsyncMock) -> None:
    """An old coordinator must not go on working in the background."""
    requests = get_manager()._auto_scheduler._requests_by_address  # noqa: SLF001
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(42))
    # Without these scans, positions would never arrive.
    (request,) = requests[ADDRESS]
    assert (request.scan_interval, request.scan_duration) == (300, 30)
    coordinator = entry.runtime_data
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert ADDRESS not in requests
    broadcast(hass, None, raw=raw_packet(150))
    assert coordinator.data.angle == 42


async def test_blinds_share_the_connection_limit(
    hass: HomeAssistant, bluetooth: None
) -> None:
    """A proxy has only three connections for all blinds together."""
    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient",
        side_effect=lambda *_: make_mock_client(),
    ) as create:
        await setup(hass, make_entry())
        await setup(
            hass,
            MockConfigEntry(
                domain=DOMAIN,
                unique_id=OTHER_ADDRESS,
                data={CONF_ADDRESS: OTHER_ADDRESS, CONF_KEY: KEY},
            ),
        )
    first, second = (call.args[3] for call in create.call_args_list)
    assert first is second
    assert first._value == 3  # noqa: SLF001


@pytest.mark.parametrize("key", ["", "12", "not hexadecimal", "0102030405abff"])
async def test_damaged_key(hass: HomeAssistant, bluetooth: None, key: str) -> None:
    """An unusable key is reported, instead of being tried forever."""
    entry = make_entry(key=key)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "invalid_key"


async def test_unavailable_until_heard(hass: HomeAssistant, client: AsyncMock) -> None:
    """A blind that nobody hears cannot be controlled."""
    await setup(hass, make_entry())
    assert cover_state(hass) == STATE_UNAVAILABLE
    broadcast(hass, None)
    await hass.async_block_till_done()
    assert cover_state(hass) == STATE_UNKNOWN


def test_stored_time_is_restored_exactly() -> None:
    """The next check depends on it."""
    from custom_components.mysmartblinds.models import BlindData  # noqa: PLC0415

    with patch.object(
        dt_util, "utcnow", return_value=datetime(2026, 12, 23, 10, tzinfo=UTC)
    ):
        data = BlindData().merge(state(version=VERSION))
    assert BlindData.from_dict(data.as_dict()) == data
    assert data.last_contact is not None
    assert data.last_contact.utcoffset() == timedelta(0)
