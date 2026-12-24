"""Tests for the problems that Home Assistant reports, and for fixing them."""

from collections.abc import Generator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.components.repairs import ConfirmRepairFlow
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.mysmartblinds.blind.const import StatusFlag
from custom_components.mysmartblinds.blind.exceptions import BlindUnreachableError
from custom_components.mysmartblinds.blind.models import BlindState, ClockResult
from custom_components.mysmartblinds.blind.settings import Settings, SettingsRecord
from custom_components.mysmartblinds.blind.sync import SettingsAccess
from custom_components.mysmartblinds.const import DOMAIN
from custom_components.mysmartblinds.repairs import async_create_fix_flow

from .blind.simulator import SCHEDULE, SimulatedBlind
from .helpers import (
    READY,
    SCANNER_ADDRESS,
    broadcast,
    cover_state,
    make_entry,
    raw_packet,
    scanner_device,
    setup,
    state,
)


def _issues(hass: HomeAssistant) -> dict[str, ir.IssueEntry]:
    """Return the active issues by their kind."""
    return {
        issue.translation_key or "": issue
        for issue in ir.async_get(hass).issues.values()
        if issue.domain == DOMAIN and issue.active
    }


async def _hear(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    time: timedelta,
    angle: int | None = None,
) -> None:
    """Hear the blind for some time, usually without its angle."""
    step = timedelta(minutes=5, seconds=1)
    for _ in range(max(1, time // step)):
        freezer.tick(step)
        async_fire_time_changed(hass)
        broadcast(hass, None, raw=raw_packet(angle))
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
def scanners() -> Generator[list[MagicMock]]:
    """Return the list of scanners that hear the blind."""
    found = [scanner_device(BluetoothScanningMode.PASSIVE)]
    with patch(
        "custom_components.mysmartblinds.coordinator.bluetooth"
        ".async_scanner_devices_by_address",
        side_effect=lambda *_, **__: found,
    ):
        yield found


# Battery


async def test_low_battery(hass: HomeAssistant, client: AsyncMock) -> None:
    """The warning does not come and go around the limit."""
    entry = make_entry()
    await setup(hass, entry)
    levels = [(16, False), (15, True), (24, True), (None, True), (25, False)]
    for battery, expected in levels:
        client.move.side_effect = lambda angle, _policy, battery=battery: state(
            angle, battery=battery
        )
        await entry.runtime_data.async_move(0)
        assert ("low_battery" in _issues(hass)) is expected
    client.move.side_effect = lambda angle, _policy: state(
        angle, status=READY | StatusFlag.LOW_VOLTAGE_LOCKOUT
    )
    await entry.runtime_data.async_move(0)
    issue = _issues(hass)["low_battery"]
    assert not issue.is_fixable
    assert issue.translation_placeholders == {"name": "Kitchen"}


async def test_ignored_issue_stays_ignored(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """Restarting must not bring it back, and removing the blind removes it."""
    entry = make_entry()
    await setup(hass, entry)

    def read(_: object, *, details: bool, settings: SettingsAccess) -> BlindState:
        record = SettingsRecord(latest=SCHEDULE, asked=SCHEDULE)
        settings.save(Settings(schedule=record))
        return state(battery=5, clock=ClockResult.BLOCKED)

    client.read.side_effect = read
    await entry.runtime_data.async_check()
    kinds = {"low_battery", "old_settings"}
    assert _issues(hass).keys() == kinds
    for issue in _issues(hass).values():
        ir.async_ignore_issue(hass, DOMAIN, issue.issue_id, ignore=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issues(hass).keys() == kinds
    assert all(issue.dismissed_version for issue in _issues(hass).values())
    coordinator = entry.runtime_data
    await hass.config_entries.async_remove(entry.entry_id)
    assert not _issues(hass)
    # A command that ends late does no harm.
    coordinator._stopped = False  # noqa: SLF001
    coordinator._async_contacted(state(battery=5))  # noqa: SLF001
    assert not _issues(hass)


# Bluetooth


async def test_commands_that_do_not_arrive(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """Three in a row are no coincidence."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(0))
    working = client.move.side_effect
    for number in range(1, 5):
        client.move.side_effect = BlindUnreachableError("asleep")
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_move(0)
        assert ("weak_signal" in _issues(hass)) is (number >= 3)
    client.move.side_effect = working
    await entry.runtime_data.async_move(0)
    assert not _issues(hass)


async def test_angle_that_does_not_arrive(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The blind is heard, but its position is out of date."""
    await setup(hass, make_entry())
    broadcast(hass, None, raw=raw_packet(0))
    await _hear(hass, freezer, timedelta(hours=7), angle=0)
    await _hear(hass, freezer, timedelta(hours=5, minutes=45))
    assert not _issues(hass)
    await _hear(hass, freezer, timedelta(minutes=30))
    assert _issues(hass).keys() == {"weak_signal"}
    # A successful connection does not solve this.
    await _hear(hass, freezer, timedelta(hours=7))
    assert _issues(hass).keys() == {"weak_signal"}
    await _hear(hass, freezer, timedelta(minutes=16), angle=0)
    assert not _issues(hass)


async def test_silence_is_not_a_weak_signal(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """If nothing at all is heard, the adapter or proxy was probably off."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    entry.runtime_data._async_on_silence(None)  # noqa: SLF001
    await hass.async_block_till_done()
    assert cover_state(hass) == STATE_UNAVAILABLE
    freezer.tick(timedelta(hours=7))
    await _hear(hass, freezer, timedelta(minutes=16))
    assert not _issues(hass)


async def test_empty_battery_is_not_a_weak_signal(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """A proxy would not help."""
    entry = make_entry()
    await setup(hass, entry)
    client.move.side_effect = lambda angle, _policy: state(angle, battery=5)
    await entry.runtime_data.async_move(0)
    client.move.side_effect = BlindUnreachableError("asleep")
    for _ in range(3):
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_move(0)
    assert _issues(hass).keys() == {"low_battery"}


async def test_passive_scanner(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    scanners: list[MagicMock],
) -> None:
    """It is a setting, so advice about the signal would be wrong."""
    await setup(hass, make_entry())
    broadcast(hass, None)
    await _hear(hass, freezer, timedelta(minutes=26))
    assert not _issues(hass)
    await _hear(hass, freezer, timedelta(hours=7))
    assert _issues(hass).keys() == {"passive_scanner"}
    assert _issues(hass)["passive_scanner"].translation_placeholders == {
        "name": "Kitchen",
        "scanner": "hall-proxy",
    }
    # Nobody hears it for a moment, which proves nothing.
    found = scanners.copy()
    scanners.clear()
    await _hear(hass, freezer, timedelta(minutes=5))
    assert "passive_scanner" in _issues(hass)
    scanners[:] = [scanner_device(BluetoothScanningMode.AUTO), *found]
    await _hear(hass, freezer, timedelta(minutes=5))
    assert _issues(hass).keys() == {"weak_signal"}
    scanners[:] = found
    await _hear(hass, freezer, timedelta(minutes=5))
    assert _issues(hass).keys() == {"passive_scanner"}
    await _hear(hass, freezer, timedelta(minutes=16), angle=0)
    assert not _issues(hass)


@pytest.mark.parametrize(
    "mode", [None, BluetoothScanningMode.AUTO, BluetoothScanningMode.ACTIVE]
)
async def test_other_scanners(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    scanners: list[MagicMock],
    mode: BluetoothScanningMode | None,
) -> None:
    """Only a scanner that never scans actively is a problem."""
    scanners.append(scanner_device(mode))
    await setup(hass, make_entry())
    broadcast(hass, None)
    await _hear(hass, freezer, timedelta(hours=1))
    assert not _issues(hass)


async def test_scanner_without_a_name(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    scanners: list[MagicMock],
) -> None:
    """Its address is nobody's business."""
    scanners[:] = [scanner_device(BluetoothScanningMode.PASSIVE, SCANNER_ADDRESS)]
    await setup(hass, make_entry())
    broadcast(hass, None)
    await _hear(hass, freezer, timedelta(hours=1))
    placeholders = _issues(hass)["passive_scanner"].translation_placeholders
    assert placeholders == {"name": "Kitchen", "scanner": "Bluetooth"}


# Old settings


async def _open_question(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> tuple[MockConfigEntry, Any, dict[str, Any]]:
    """Open the dialog of the issue."""
    assert await async_setup_component(hass, "repairs", {})
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    http = await hass_client()
    issue = _issues(hass)["old_settings"]
    dialog = await start_repair_fix_flow(http, DOMAIN, issue.issue_id)
    assert dialog["type"] == "menu"
    assert dialog["menu_options"] == ["keep", "clear"]
    assert dialog["description_placeholders"] == {"name": "Kitchen"}
    return entry, http, dialog


@pytest.mark.parametrize("choice", ["keep", "clear"])
async def test_deciding_about_old_settings(
    hass: HomeAssistant,
    old_blind: SimulatedBlind,
    hass_client: ClientSessionGenerator,
    choice: str,
) -> None:
    """The choice reaches the blind."""
    entry, http, dialog = await _open_question(hass, hass_client)
    result = await process_repair_fix_flow(
        http, dialog["flow_id"], {"next_step_id": choice}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old_blind.runs_schedule is (choice == "keep")
    assert old_blind.saves_energy is (choice == "keep")
    assert entry.runtime_data.data.settings.clock_known
    assert not _issues(hass)


@pytest.mark.parametrize("remove", [False, True])
async def test_deciding_too_late(
    hass: HomeAssistant,
    old_blind: SimulatedBlind,
    hass_client: ClientSessionGenerator,
    remove: bool,
) -> None:
    """The dialog can stay open for days."""
    entry, http, dialog = await _open_question(hass, hass_client)
    if remove:
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        await hass.config_entries.async_unload(entry.entry_id)
    result = await process_repair_fix_flow(
        http, dialog["flow_id"], {"next_step_id": "keep"}
    )
    assert (result["type"], result["reason"]) == ("abort", "not_loaded")


@pytest.mark.parametrize("data", [None, {}, {"entry_id": "gone"}])
async def test_dialog_of_an_unknown_issue(
    hass: HomeAssistant, bluetooth: None, data: dict[str, Any] | None
) -> None:
    """It can only be confirmed."""
    flow = await async_create_fix_flow(hass, "old_settings_gone", data)
    assert isinstance(flow, ConfirmRepairFlow)
