"""Tests for setting the clock of a blind and asking about its old settings."""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.mysmartblinds.blind.clock import encode_clock
from custom_components.mysmartblinds.blind.const import (
    CHAR_CLOCK,
    CHAR_LOCATION,
    CHAR_SCHEDULE,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindValueError,
)
from custom_components.mysmartblinds.blind.models import BlindState, ClockResult
from custom_components.mysmartblinds.blind.schedule import has_enabled_events
from custom_components.mysmartblinds.blind.settings import OldSettings, Settings
from custom_components.mysmartblinds.const import DOMAIN
from custom_components.mysmartblinds.coordinator import (
    DATA_CLOCKS_SET,
    BlindCoordinator,
)
from custom_components.mysmartblinds.models import ClockRecord

from .blind.simulator import SCHEDULE, UNUSED_ENERGY, Fault, SimulatedBlind
from .helpers import KEY, READY, broadcast, make_entry, setup, state, value

HOUR = timedelta(hours=1)


async def _pass_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, time: timedelta
) -> None:
    freezer.tick(time)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    broadcast(hass, None)
    await hass.async_block_till_done()


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    return entry


def _clocks(blind: SimulatedBlind) -> list[bytes]:
    """Return every time that the blind was given."""
    return [data for char, data in blind.writes if char == CHAR_CLOCK]


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"old_settings_{entry.entry_id}")
    return issue if issue and issue.active else None


async def test_clock_is_set_once_a_week(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """It happens during checks that take place anyway."""
    freezer.move_to("2027-01-11 20:00:00")
    entry = await _setup(hass)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert _clocks(blind) == [encode_clock(dt_util.now(), timedelta(hours=-8))]
    data = entry.runtime_data.data
    assert data.settings.clock_known
    assert data.clock_runs
    assert data.clock.location == blind.settings[CHAR_LOCATION].hex()
    changes = []
    for _ in range(29):
        await _pass_time(hass, freezer, 6 * HOUR + timedelta(seconds=5))
        changes.append(len(_clocks(blind)))
    assert blind.connections == 30
    assert changes[-1] == 2
    assert changes.index(2) in (26, 27)


@pytest.mark.parametrize(
    ("start", "is_dst", "first"),
    [("2027-07-01", True, 27), ("2027-03-11", False, 10), ("2027-11-04", True, 10)],
)
async def test_daylight_saving_time(
    hass: HomeAssistant,
    blind: SimulatedBlind,
    freezer: FrozenDateTimeFactory,
    start: str,
    is_dst: bool,
    first: int,
) -> None:
    """The first check after a change sets the clock again."""
    freezer.move_to(f"{start} 20:00:00")
    await _setup(hass)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    # The highest bit of the seconds says that it applies.
    assert bool(_clocks(blind)[0][5] & 0x80) is is_dst
    checks = 0
    while len(_clocks(blind)) == 1:
        await _pass_time(hass, freezer, 6 * HOUR + timedelta(seconds=5))
        checks += 1
    assert abs(checks - first) <= 1


async def test_clock_is_set_right_after_the_clocks_change(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """Until then, the schedule runs an hour off, and can even be skipped."""
    # They change at 10:00.
    freezer.move_to("2027-03-14 08:00:00")
    entry = await _setup(hass)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert len(_clocks(blind)) == 1
    # The next check reads what the blind has measured since it knows the time.
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert blind.connections == 2
    await _pass_time(hass, freezer, timedelta(minutes=59))
    assert len(_clocks(blind)) == 1
    await _pass_time(hass, freezer, timedelta(minutes=11))
    assert len(_clocks(blind)) == 2
    assert blind.connections == 3
    # Restarting just before that changes nothing.
    freezer.move_to("2027-11-07 08:50:00")
    await entry.runtime_data.async_check()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    blind.writes.clear()
    await _pass_time(hass, freezer, timedelta(minutes=9))
    assert not _clocks(blind)
    await _pass_time(hass, freezer, timedelta(minutes=12))
    assert len(_clocks(blind)) == 1


async def test_changed_location_and_time_zone(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Otherwise, sunrise and sunset would be those of the old home."""
    entry = await _setup(hass)
    check = entry.runtime_data.async_check
    await check()
    await check()
    assert len(_clocks(blind)) == 1
    await hass.config.async_update(latitude=52.4, longitude=4.9)
    await check()
    assert len(_clocks(blind)) == 2
    assert blind.settings[CHAR_LOCATION][8:11].hex() == "340500"
    await check()
    assert len(_clocks(blind)) == 2
    await hass.config.async_update(time_zone="Europe/Amsterdam")
    await check()
    assert len(_clocks(blind)) == 3


async def test_corrected_clock(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The time that a blind got before that was wrong as well."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    for minutes, expected in ((1, 0), (3, 1), (-3, 1)):
        blind.writes.clear()
        started = hass.loop.time() + minutes * 60
        hass.data[DATA_CLOCKS_SET][entry.entry_id] = (dt_util.utcnow(), started)
        # This does not hide it.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await entry.runtime_data.async_check()
        assert len(_clocks(blind)) == expected


async def test_wrong_time_is_not_passed_on(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """Everything else works, and the next check does it."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    freezer.move_to(dt_util.utcnow() - timedelta(days=10))
    await coordinator.async_check()
    assert len(_clocks(blind)) == 1
    await coordinator.async_check()
    assert len(_clocks(blind)) == 2


async def test_home_without_a_location(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """A new Home Assistant claims to be in the Atlantic Ocean."""
    before = blind.settings[CHAR_LOCATION]
    entry = await _setup(hass)
    await hass.config.async_update(latitude=0, longitude=0)
    await entry.runtime_data.async_check()
    assert blind.settings[CHAR_LOCATION][8:11] == before[8:11]
    assert len(_clocks(blind)) == 1
    await hass.config.async_update(time_zone="UTC")
    blind.reset_controller()
    await entry.runtime_data.async_check()
    assert len(_clocks(blind)) == 1
    # Trying again soon would not help.
    assert entry.runtime_data.update_interval == 6 * HOUR


async def test_event_that_is_about_to_run(
    hass: HomeAssistant, used_blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """The blind would skip it, so the clock has to wait for some minutes."""
    # Half past seven in California.
    freezer.move_to("2027-01-11 15:29:00")
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    assert not _clocks(used_blind)
    await _pass_time(hass, freezer, timedelta(minutes=11))
    assert len(_clocks(used_blind)) == 1
    assert used_blind.connections == 2
    assert entry.runtime_data.update_interval == 6 * HOUR


async def test_clock_that_cannot_be_set(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """Try again soon, but less and less often."""
    blind.faults.append(Fault("clock", drop=True, error=BleakError("x"), times=99))
    entry = await _setup(hass)
    intervals = []
    for _ in range(7):
        await entry.runtime_data.async_check()
        intervals.append(entry.runtime_data.update_interval / HOUR)
    assert intervals == [0.5, 1, 2, 4, 6, 6, 6]
    blind.faults.clear()
    await _pass_time(hass, freezer, 6 * HOUR + timedelta(seconds=5))
    assert entry.runtime_data.data.clock_runs
    # The clock still runs then, so this counts as solved.
    await entry.runtime_data.async_check()
    blind.faults.append(Fault("clock", drop=True, error=BleakError("x"), times=99))
    blind.reset_controller()
    await entry.runtime_data.async_check()
    assert entry.runtime_data.update_interval == 0.5 * HOUR


async def test_unsuitable_time_zone(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """It costs the clock, not the check."""
    entry = await _setup(hass)
    with patch(
        "custom_components.mysmartblinds.coordinator.encode_location",
        side_effect=BlindValueError("odd"),
    ):
        await entry.runtime_data.async_check()
    assert not _clocks(blind)
    assert entry.runtime_data.data.angle == 100


async def test_moves_do_not_postpone_the_clock(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A move does not set the clock, so it must not replace the check that does."""
    entry = await _setup(hass)
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        clock=ClockResult.UNCHANGED, status=READY | StatusFlag.CLOCK_VALID
    )
    await _pass_time(hass, freezer, timedelta(minutes=31))
    client.read.reset_mock()
    for _ in range(7):
        await _pass_time(hass, freezer, HOUR)
        await entry.runtime_data.async_move(0)
    client.read.assert_awaited_once()


async def test_moves_do_not_postpone_restarting_the_clock(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """After a reset, the schedule of the blind stands still until then."""
    entry = await _setup(hass)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    client.read.reset_mock()
    client.move.side_effect = lambda angle, _policy: state(angle)
    # Nothing is due before that.
    await _pass_time(hass, freezer, 5 * HOUR)
    client.read.assert_not_called()
    for _ in range(3):
        await entry.runtime_data.async_move(0)
        await _pass_time(hass, freezer, timedelta(minutes=9))
    client.read.assert_not_called()
    await entry.runtime_data.async_move(0)
    await _pass_time(hass, freezer, timedelta(minutes=4))
    client.read.assert_awaited_once()


@pytest.mark.parametrize("moves", [False, True])
async def test_charged_blind_gets_its_clock_soon(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    moves: bool,
) -> None:
    """The next check was a day away, but only because of the battery."""
    working = client.read.side_effect
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=5, clock=ClockResult.WRITTEN
    )
    entry = await _setup(hass)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    client.read.side_effect = working
    client.read.reset_mock()
    # Its battery was empty, so its clock has stopped.
    client.move.side_effect = lambda angle, _policy: state(angle, battery=80)
    await _pass_time(hass, freezer, HOUR)
    await entry.runtime_data.async_move(0)
    for _ in range(2):
        await _pass_time(hass, freezer, timedelta(minutes=14))
        if moves:
            await entry.runtime_data.async_move(0)
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(minutes=3))
    client.read.assert_awaited_once()


async def test_new_key_does_not_leave_the_clock_waiting(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The next check was a day away, but only because of the old key."""
    entry = await _setup(hass)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    client.read.side_effect = BlindAuthError("x")
    await _pass_time(hass, freezer, 6 * HOUR + timedelta(seconds=5))
    client.read.reset_mock()
    # Whatever changed the key has also stopped the clock.
    entry.runtime_data.async_use_key(KEY, state())
    await _pass_time(hass, freezer, timedelta(minutes=29))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(minutes=2))
    client.read.assert_awaited_once()


async def test_low_battery_still_waits_for_a_day(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A stopped clock is no reason to use it up."""
    entry = await _setup(hass)
    client.move.side_effect = lambda angle, _policy: state(angle, battery=5)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=5, clock=ClockResult.FAILED
    )
    await entry.runtime_data.async_check()
    client.read.reset_mock()
    for _ in range(3 * 24):
        await _pass_time(hass, freezer, HOUR)
        await entry.runtime_data.async_move(0)
    assert client.read.call_count in (2, 3)


async def test_open_question_adds_no_checks(
    hass: HomeAssistant, old_blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """Until the user answers, a check could not set the clock anyway."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    assert entry.runtime_data.data.settings.question
    old_blind.connections = 0
    for number in range(12):
        await _pass_time(hass, freezer, HOUR)
        await entry.runtime_data.async_move(number)
    assert old_blind.connections == 12


async def test_schedule_from_before_a_reset_needs_no_question(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """The clock has run before, so only an empty battery can have stopped it."""
    entry = await _setup(hass)
    # A move does not look at the settings, but shows that the clock runs.
    await entry.runtime_data.async_move(0)
    used_blind.set_up(SCHEDULE, UNUSED_ENERGY)
    used_blind.lose_power()
    await entry.runtime_data.async_check()
    assert used_blind.runs_schedule
    assert _issue(hass, entry) is None


async def test_question_about_old_settings(
    hass: HomeAssistant, old_blind: SimulatedBlind
) -> None:
    """It survives a restart, and disappears once they are changed."""
    entry = await _setup(hass)
    assert _issue(hass, entry) is None
    await entry.runtime_data.async_check()
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.is_fixable
    assert not _clocks(old_blind)
    ir.async_delete_issue(hass, DOMAIN, issue.issue_id)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry)
    assert old_blind.connections == 1
    # The app has deleted them meanwhile.
    old_blind.set_up(SCHEDULE[:4], UNUSED_ENERGY)
    await entry.runtime_data.async_check()
    assert _issue(hass, entry) is None
    assert len(_clocks(old_blind)) == 1


@pytest.mark.parametrize("answer", list(OldSettings))
async def test_answer_is_applied_at_once(
    hass: HomeAssistant, old_blind: SimulatedBlind, answer: OldSettings
) -> None:
    """The user is waiting for the result."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    coordinator.async_decide_old_settings(answer)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old_blind.connections == 2
    keeps = answer is OldSettings.KEEP
    assert old_blind.runs_schedule is keeps
    assert old_blind.saves_energy is keeps
    settings = coordinator.data.settings
    assert settings.clock_known
    assert not settings.question
    assert not settings.has_answer
    assert coordinator.data.clock.set_at is not None
    assert _issue(hass, entry) is None
    # A dialog that is still open has nothing left to decide.
    coordinator.async_decide_old_settings(answer)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old_blind.connections == 2


@pytest.mark.parametrize("saved", [True, False])
async def test_answer_waits_for_the_blind(
    hass: HomeAssistant,
    old_blind: SimulatedBlind,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    saved: bool,
) -> None:
    """The user is asked only once, even if it takes days and restarts."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    # Saves what is known so far.
    await _pass_time(hass, freezer, timedelta(seconds=31))
    old_blind.in_range = False
    entry.runtime_data.async_decide_old_settings(OldSettings.CLEAR)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _issue(hass, entry) is None
    if saved:
        # Even a power cut does not lose it.
        await _pass_time(hass, freezer, timedelta(seconds=31))
        stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["settings"]
        assert stored["schedule"]["answer"] == stored["energy"]["answer"] == "clear"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    broadcast(hass, None)
    assert entry.runtime_data.data.settings.has_answer
    assert _issue(hass, entry) is None
    old_blind.in_range = True
    await _pass_time(hass, freezer, 6 * HOUR + timedelta(seconds=5))
    assert not entry.runtime_data.data.settings.has_answer
    assert not has_enabled_events(old_blind.settings[CHAR_SCHEDULE])
    assert len(_clocks(old_blind)) == 1


async def test_answer_during_a_check(
    hass: HomeAssistant, old_blind: SimulatedBlind
) -> None:
    """That check came too early for it, so another one follows."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    result = asyncio.Event()

    async def read(*args: Any, **kwargs: Any) -> BlindState:
        state: BlindState = await original(*args, **kwargs)
        await result.wait()
        return state

    original = coordinator.client.read
    with patch.object(coordinator.client, "read", side_effect=read):
        checking = hass.async_create_task(coordinator.async_check())
        while old_blind.connections == 1:
            await asyncio.sleep(0)
        for _ in range(100):
            await asyncio.sleep(0)
        # It has compared everything, but is not done yet.
        coordinator.async_decide_old_settings(OldSettings.KEEP)
        result.set()
        await checking
        await hass.async_block_till_done(wait_background_tasks=True)
    assert old_blind.runs_schedule
    assert old_blind.saves_energy
    assert not coordinator.data.settings.has_answer


async def test_question_after_a_reset(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """The schedule goes on, but energy savings may have been off for years."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    assert _issue(hass, entry) is None
    assert value(hass, "switch.kitchen_energy_savings") == "on"
    used_blind.lose_power()
    await coordinator.async_check()
    assert (used_blind.runs_schedule, used_blind.saves_energy) == (True, False)
    assert value(hass, "switch.kitchen_energy_savings") == "off"
    assert _issue(hass, entry)
    coordinator.async_decide_old_settings(OldSettings.KEEP)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert used_blind.saves_energy
    assert value(hass, "switch.kitchen_energy_savings") == "on"
    # From now on, they are known to be wanted.
    used_blind.lose_power()
    await coordinator.async_check()
    assert used_blind.saves_energy
    assert _issue(hass, entry) is None


async def test_blind_with_a_new_key(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """Someone has reset it, so it must not get the old settings back."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    used_blind.set_up(b"\xff" * 72, UNUSED_ENERGY)
    coordinator.async_use_key(KEY, state())
    assert coordinator.data.settings.schedule.ours
    coordinator.async_use_key("060504030201", state())
    assert coordinator.data.settings == Settings()
    assert coordinator.data.clock == ClockRecord()
    coordinator.client.replace_key(bytes.fromhex(KEY))
    await coordinator.async_check()
    assert not used_blind.runs_schedule
    assert not used_blind.saves_energy


def _temperature(coordinator: BlindCoordinator) -> float | None:
    sensors = coordinator.data.sensors
    return None if sensors is None else sensors.window_temperature


async def test_measurements_after_the_clock_was_set(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """A blind measures nothing without a clock, so it is read again soon."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    assert _temperature(coordinator) is None
    assert coordinator.update_interval == 0.5 * HOUR
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert _temperature(coordinator) is not None
    assert blind.connections == 2
    # After that, it is left alone.
    await _pass_time(hass, freezer, 5 * HOUR)
    assert blind.connections == 2
