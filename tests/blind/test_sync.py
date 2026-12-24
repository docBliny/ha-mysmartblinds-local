"""Tests for bringing the clock and the settings of a blind in order."""

import asyncio
from collections.abc import Coroutine
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from typing import Any

from bleak import BleakClient
from bleak.exc import BleakError
import pytest

from custom_components.mysmartblinds.blind import client as client_module
from custom_components.mysmartblinds.blind.client import RetryPolicy
from custom_components.mysmartblinds.blind.clock import encode_clock
from custom_components.mysmartblinds.blind.codecs import decode_energy
from custom_components.mysmartblinds.blind.const import (
    CHAR_ACK,
    CHAR_CLOCK,
    CHAR_ENERGY,
    CHAR_LOCATION,
    CHAR_PASSKEY,
    CHAR_SCHEDULE,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.exceptions import (
    BlindConnectionError,
    BlindDataError,
    BlindError,
    BlindValueError,
)
from custom_components.mysmartblinds.blind.models import (
    ClockResult,
    EnergyChange,
    ScheduleEvent,
    Weekday,
)
from custom_components.mysmartblinds.blind.schedule import (
    decode_schedule,
    encode_schedule,
    is_near_event,
    shown_event,
    stored_events,
)
from custom_components.mysmartblinds.blind.settings import (
    OldSettings,
    Settings,
    SettingsRecord,
)
from custom_components.mysmartblinds.blind.solar import Place

from .simulator import (
    ENERGY,
    KEPT_SCHEDULE,
    LOCAL_TIME,
    LOCATION,
    SCHEDULE,
    UNUSED_ENERGY,
    Fault,
    Memory,
    SimulatedBlind,
    clock_update,
    make_client,
    run as run_simulation,
)

NO_SCHEDULE = b"\xff" * 72
OLD_SCHEDULE = SCHEDULE[:8]
DISABLED = bytes.fromhex("40EFDB30C2013E64") + b"\xff" * 64
ENERGY_OFF = ENERGY[:9] + bytes([ENERGY[9] & ~1]) + ENERGY[10:]
READY = StatusFlag.CALIBRATED | StatusFlag.PAIRED
RUNNING = READY | StatusFlag.CLOCK_VALID
CLOCK = bytes.fromhex("2D141A0C171E")
EVERY_DAY = frozenset(Weekday)
EVENING = ScheduleEvent(at=time(17, 0), days=EVERY_DAY, angle=0)
IN_USE = Settings(
    schedule=SettingsRecord(latest=OLD_SCHEDULE, ours=OLD_SCHEDULE),
    energy=SettingsRecord(latest=ENERGY, ours=ENERGY),
    clock_known=True,
)
SETTINGS = [CHAR_SCHEDULE, CHAR_ENERGY, CHAR_LOCATION, CHAR_CLOCK]


def run(main: Coroutine[Any, Any, None]) -> None:
    """Run a test and let the disconnect at its end finish."""

    async def run_and_settle() -> None:
        await main
        await asyncio.sleep(1)

    run_simulation(run_and_settle())


def written(blind: SimulatedBlind) -> list[str]:
    """Return which settings were written, in order."""
    return [char for char, _ in blind.writes if char != CHAR_PASSKEY]


def with_settings(
    schedule: bytes = SCHEDULE,
    energy: bytes = ENERGY,
    flags: StatusFlag = READY,
) -> SimulatedBlind:
    """Return a blind with these settings, which works if its clock runs."""
    blind = SimulatedBlind(flags=flags)
    blind.set_up(schedule, energy, controller=False)
    blind.controller = {
        CHAR_SCHEDULE: schedule,
        CHAR_ENERGY: energy if flags & StatusFlag.CLOCK_VALID else UNUSED_ENERGY,
    }
    return blind


def quiet(**kwargs: Any) -> Memory:
    """Return a memory that has no reason to set a running clock."""
    return Memory(clock=clock_update(due=False), **kwargs)


@pytest.mark.parametrize(
    ("schedule", "energy", "valid", "due", "known", "expected"),
    [
        (NO_SCHEDULE, UNUSED_ENERGY, False, False, False, ClockResult.WRITTEN),
        (DISABLED, ENERGY_OFF, False, True, False, ClockResult.WRITTEN),
        (SCHEDULE, UNUSED_ENERGY, False, True, False, ClockResult.BLOCKED),
        (NO_SCHEDULE, ENERGY, False, True, False, ClockResult.BLOCKED),
        # The clock ran before, so the battery was empty or removed.
        (SCHEDULE, ENERGY, False, False, True, ClockResult.WRITTEN),
        (SCHEDULE, ENERGY, True, True, False, ClockResult.WRITTEN),
        (SCHEDULE, ENERGY, True, False, False, ClockResult.UNCHANGED),
    ],
    ids=str,
)
def test_when_to_set_the_clock(
    schedule: bytes,
    energy: bytes,
    valid: bool,
    due: bool,
    known: bool,
    expected: ClockResult,
) -> None:
    """Never start old settings unasked, and never leave the clock stopped."""

    async def main() -> None:
        blind = with_settings(schedule, energy, RUNNING if valid else READY)
        memory = Memory(Settings(clock_known=known), clock_update(due=due))
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is expected
        assert state.sensors is not None
        assert blind.connections == 1
        # The clock comes last, because it starts everything else.
        is_written = expected is ClockResult.WRITTEN
        unused = [CHAR_SCHEDULE, CHAR_ENERGY] if schedule == NO_SCHEDULE else []
        assert written(blind) == [*unused, CHAR_LOCATION, CHAR_CLOCK] * is_written
        assert memory.clocks_written == is_written
        assert memory.settings.question is (expected is ClockResult.BLOCKED or known)
        if is_written:
            assert blind.writes[-2:] == [(CHAR_LOCATION, LOCATION), (CHAR_CLOCK, CLOCK)]
        assert blind.saves_energy is (valid and energy == ENERGY)

    run(main())


def test_reading_without_a_clock_writes_nothing() -> None:
    """If our own time may be wrong, the rest still works."""

    async def main() -> None:
        blind = SimulatedBlind()
        assert (await make_client(blind).read()).clock is None
        memory = Memory(replace(IN_USE, schedule=SettingsRecord()), clock=None)
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is ClockResult.UNCHANGED
        assert not written(blind)
        assert memory.settings.schedule.latest == OLD_SCHEDULE
        # The answer could not be carried out.
        memory = Memory(clock=None)
        await make_client(blind).read(settings=memory.access)
        assert not memory.settings.question

    run(main())


def test_time_is_taken_right_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connecting can take a minute, which would make the clock late."""

    async def main() -> None:
        blind = SimulatedBlind()
        connect = blind.connect

        async def connect_slowly(*args: Any) -> BleakClient:
            await asyncio.sleep(40)
            return await connect(*args)

        monkeypatch.setattr(blind, "connect", connect_slowly)
        loop = asyncio.get_running_loop()
        asked: list[float] = []

        def now() -> datetime:
            asked.append(loop.time())
            return LOCAL_TIME + timedelta(seconds=loop.time())

        await make_client(blind).read(
            settings=Memory(Settings(clock_known=True), clock_update(now=now)).access
        )
        assert asked[-1] > 40
        assert loop.time() - asked[-1] < 1
        moment = LOCAL_TIME + timedelta(seconds=asked[-1])
        assert blind.writes[-1][1] == encode_clock(moment, timedelta(hours=-5))

    run(main())


@pytest.mark.parametrize("step", ["location", "clock"])
@pytest.mark.parametrize("problem", ["drop", "refuse", "silent"])
def test_unconfirmed_clock_is_set_again(step: str, problem: str) -> None:
    """Measurements survive a failure, and the next check repeats both writes."""

    async def main() -> None:
        blind = SimulatedBlind()
        if problem == "drop":
            blind.faults.append(Fault(step, drop=True))
        elif problem == "refuse":
            blind.ack_status = 1
        else:
            blind.silent.add(CHAR_ACK)
        client = make_client(blind)
        memory = Memory(Settings(clock_known=True))
        state = await client.read(settings=memory.access)
        assert state.clock is ClockResult.FAILED
        assert state.sensors is not None
        assert blind.connections == 1
        if problem != "drop" or step == "location":
            # Without the right dates, the clock would do harm.
            assert CHAR_CLOCK not in written(blind)
        blind.ack_status = 0
        blind.silent.clear()
        blind.writes.clear()
        state = await client.read(settings=memory.access)
        assert state.clock is ClockResult.WRITTEN
        assert written(blind) == [CHAR_LOCATION, CHAR_CLOCK]

    run(main())


def test_wrong_acknowledgement_does_not_count() -> None:
    """Only the one for the same setting proves anything."""

    async def main() -> None:
        blind = SimulatedBlind(corrupt={CHAR_ACK: bytes.fromhex("051400")})
        state = await make_client(blind).read(
            settings=Memory(Settings(clock_known=True)).access
        )
        assert state.clock is ClockResult.FAILED
        assert written(blind) == [CHAR_LOCATION]

    run(main())


@pytest.mark.parametrize(
    ("known", "expected"),
    [
        (LOCATION[:8] + bytes.fromhex("0A1400") + b"\x00", "0A1400"),
        (b"\xff" * 12, LOCATION[8:11].hex()),
        (b"\x01\x02", LOCATION[8:11].hex()),
    ],
)
def test_blind_keeps_its_location(known: bytes, expected: str) -> None:
    """If Home Assistant has none, only the dates and the offset change."""

    async def main() -> None:
        blind = SimulatedBlind()
        blind.settings[CHAR_LOCATION] = known
        await make_client(blind).read(
            settings=Memory(
                Settings(clock_known=True), clock_update(has_coordinates=False)
            ).access
        )
        sent = blind.settings[CHAR_LOCATION]
        assert sent[:8] == LOCATION[:8]
        assert sent[8:11] == bytes.fromhex(expected)
        assert sent[11:] == LOCATION[11:]

    run(main())


def test_waiting_command_goes_first() -> None:
    """The user should not wait for something that can happen later."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        reading = asyncio.create_task(client.read(settings=Memory(IN_USE).access))
        await asyncio.sleep(0.5)
        await client.move(100)
        assert (await reading).clock is ClockResult.UNCHANGED
        assert CHAR_CLOCK not in written(blind)

    run(main())


@pytest.mark.parametrize("reached", ["schedule", "energy", "location", "clock"])
def test_clearing_is_safe_to_repeat(reached: str) -> None:
    """Nothing old may start, no matter where a connection is lost."""

    async def main() -> None:
        blind = with_settings()
        client = make_client(blind)
        memory = Memory()
        state = await client.read(settings=memory.access)
        assert state.clock is ClockResult.BLOCKED
        memory.settings = memory.settings.answered(OldSettings.CLEAR)
        blind.faults.append(Fault(reached, drop=True))
        assert (await client.read(settings=memory.access)).clock is ClockResult.FAILED
        assert not blind.runs_schedule
        state = await client.read(settings=memory.access)
        assert state.clock is ClockResult.WRITTEN
        assert not blind.runs_schedule
        assert not blind.saves_energy
        assert not decode_schedule(blind.settings[CHAR_SCHEDULE]).events
        energy = blind.settings[CHAR_ENERGY]
        assert (energy[4:9], energy[9] & 1) == (ENERGY[4:9], 0)
        assert not memory.settings.question
        assert not memory.settings.has_answer

    run(main())


def test_keeping_starts_energy_savings_again() -> None:
    """The motor controller has forgotten them, unlike the schedule."""

    async def main() -> None:
        blind = with_settings()
        client = make_client(blind)
        memory = Memory()
        await client.read(settings=memory.access)
        memory.settings = memory.settings.answered(OldSettings.KEEP)
        await client.read(settings=memory.access)
        assert written(blind) == [CHAR_ENERGY, CHAR_LOCATION, CHAR_CLOCK]
        assert blind.runs_schedule
        assert blind.saves_energy
        assert memory.settings.schedule.ours == OLD_SCHEDULE
        assert memory.settings.energy.ours == ENERGY

    run(main())


def test_settings_that_are_not_loaded_yet() -> None:
    """Blank values say nothing about what is stored."""

    async def main() -> None:
        blind = with_settings(energy=b"\xff" * 12)
        memory = Memory(IN_USE)
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is ClockResult.UNREAD
        assert not written(blind)
        assert memory.settings == IN_USE

    run(main())


def test_old_blind_without_energy_savings() -> None:
    """Reading what it does not have would fail."""

    async def main() -> None:
        blind = with_settings(energy=b"")
        memory = Memory(IN_USE, has_energy=False)
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is ClockResult.WRITTEN

    run(main())


@pytest.mark.parametrize("fault", [None, "schedule", "energy", "location", "clock"])
@pytest.mark.parametrize("loses", ["controller", "power"])
def test_everything_works_again_after_a_reset(fault: str | None, loses: str) -> None:
    """The clock, the schedule and energy savings."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        client = make_client(blind)
        memory = quiet(settings=IN_USE)
        await client.write_schedule([EVENING], memory.access)
        await asyncio.sleep(1)
        if loses == "power":
            blind.lose_power()
        else:
            blind.reset_controller()
        assert (blind.runs_schedule, blind.saves_energy) == (False, False)
        if fault:
            blind.faults.append(Fault(fault, drop=True))
            await client.read(settings=memory.access)
        blind.writes.clear()
        await client.read(settings=memory.access)
        assert blind.runs_schedule
        assert blind.saves_energy
        assert decode_schedule(blind.controller[CHAR_SCHEDULE]).events == (EVENING,)
        blind.writes.clear()
        await client.read(settings=memory.access)
        assert not written(blind)

    run(main())


@pytest.mark.parametrize("fault", ["schedule", "energy", "location", "clock"])
def test_blank_blind_gets_everything_back(fault: str) -> None:
    """Even if its Bluetooth chip has lost the settings as well."""

    async def main() -> None:
        blind = with_settings(NO_SCHEDULE, UNUSED_ENERGY)
        blind.faults.append(Fault(fault, drop=True))
        client = make_client(blind)
        memory = Memory(IN_USE)
        assert (await client.read(settings=memory.access)).clock is ClockResult.FAILED
        await client.read(settings=memory.access)
        assert blind.runs_schedule
        assert blind.saves_energy
        assert blind.settings[CHAR_SCHEDULE] == OLD_SCHEDULE
        assert blind.settings[CHAR_ENERGY] == ENERGY

    run(main())


def test_weekly_clock_repairs_energy_savings() -> None:
    """The app sets only the clock after a reset, which hides that they are off."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        blind.controller[CHAR_ENERGY] = UNUSED_ENERGY
        client = make_client(blind)
        await client.read(settings=quiet(settings=IN_USE).access)
        assert not written(blind)
        await client.read(settings=Memory(IN_USE).access)
        assert written(blind) == [CHAR_ENERGY, CHAR_LOCATION, CHAR_CLOCK]
        assert blind.saves_energy

    run(main())


def test_app_brings_back_its_old_schedule() -> None:
    """It does so whenever someone opens a room in it."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        client = make_client(blind)
        memory = quiet(settings=IN_USE)
        await client.write_schedule([EVENING], memory.access)
        await asyncio.sleep(1)
        blind.set_up(SCHEDULE, blind.settings[CHAR_ENERGY])
        await client.read(settings=memory.access)
        assert decode_schedule(blind.controller[CHAR_SCHEDULE]).events == (EVENING,)
        # A real change is different.
        blind.set_up(KEPT_SCHEDULE, blind.settings[CHAR_ENERGY])
        blind.writes.clear()
        await client.read(settings=memory.access)
        assert not written(blind)
        assert memory.settings.schedule.ours == KEPT_SCHEDULE

    run(main())


# Changes by the user


def test_schedules_of_any_length() -> None:
    """The end of a longer one is still there when reading the next one."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        client = make_client(blind)
        memory = quiet(settings=IN_USE)
        many = [replace(EVENING, at=time(6, minute)) for minute in range(0, 45, 3)]
        many[7:] = [
            replace(event, days=frozenset({Weekday.SUNDAY})) for event in many[7:]
        ]
        async with asyncio.TaskGroup() as group:
            # All of these use the same connection.
            for events in (many, [EVENING], many[:3], []):
                group.create_task(client.write_schedule(events, memory.access))
                group.create_task(client.read(settings=memory.access))
        assert blind.connections == 1
        assert written(blind) == [CHAR_SCHEDULE] * 4
        assert len(blind.controller[CHAR_SCHEDULE]) == 4
        await asyncio.sleep(1)
        await client.read(settings=memory.access)
        assert written(blind) == [CHAR_SCHEDULE] * 4

    run(main())


def test_invalid_schedule_costs_no_connection() -> None:
    """The mistake is known before."""

    async def main() -> None:
        blind = SimulatedBlind()
        with pytest.raises(BlindValueError):
            await make_client(blind).write_schedule([EVENING] * 16, Memory().access)
        assert not blind.devices_requested

    run(main())


@pytest.mark.parametrize("known", [False, True])
def test_schedule_starts_a_stopped_clock(known: bool) -> None:
    """Without it, the schedule would not run."""

    async def main() -> None:
        blind = with_settings(energy=ENERGY_OFF)
        memory = Memory(Settings(clock_known=known))
        state = await make_client(blind).write_schedule([EVENING], memory.access)
        assert state.clock is ClockResult.WRITTEN
        assert blind.connections == 1
        assert blind.runs_schedule

    run(main())


@pytest.mark.parametrize("answer", [None, OldSettings.CLEAR])
def test_schedule_replaces_the_one_in_question(answer: OldSettings | None) -> None:
    """The answer was about the old one."""

    async def main() -> None:
        blind = with_settings(energy=ENERGY_OFF)
        client = make_client(blind)
        memory = Memory()
        await client.read(settings=memory.access)
        assert memory.settings.question
        if answer:
            memory.settings = memory.settings.answered(answer)
        await client.write_schedule([EVENING], memory.access)
        assert not memory.settings.question
        assert not memory.settings.has_answer
        await client.read(settings=memory.access)
        assert decode_schedule(blind.controller[CHAR_SCHEDULE]).events == (EVENING,)
        assert blind.runs_schedule

    run(main())


def test_old_energy_savings_block_a_new_schedule() -> None:
    """The clock would not start them, but the user has to know."""

    async def main() -> None:
        blind = with_settings()
        memory = Memory()
        state = await make_client(blind).write_schedule([EVENING], memory.access)
        assert state.clock is ClockResult.BLOCKED
        assert written(blind) == [CHAR_SCHEDULE]
        assert not blind.runs_schedule
        assert memory.settings.question

    run(main())


def test_check_that_waited_for_a_new_schedule() -> None:
    """It must not act on what it knew before."""

    async def main() -> None:
        blind = with_settings(energy=ENERGY_OFF)
        client = make_client(blind)
        memory = Memory()
        await client.read(settings=memory.access)
        memory.settings = memory.settings.answered(OldSettings.CLEAR)
        async with asyncio.TaskGroup() as group:
            writing = group.create_task(client.write_schedule([EVENING], memory.access))
            group.create_task(client.read(settings=memory.access))
        # Something was waiting, but the user wants the schedule to run.
        assert writing.result().clock is ClockResult.WRITTEN
        assert blind.runs_schedule
        assert decode_schedule(blind.controller[CHAR_SCHEDULE]).events == (EVENING,)

    run(main())


@pytest.mark.parametrize("problem", ["drop", "silent", "refuse"])
def test_schedule_that_is_not_confirmed(problem: str) -> None:
    """The next check finishes the work, if the blind got it."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        if problem == "drop":
            blind.faults.append(Fault("schedule", drop=True, times=9))
        elif problem == "silent":
            blind.silent.add(CHAR_ACK)
        else:
            blind.ack_status = 1
        client = make_client(blind)
        memory = quiet(settings=IN_USE)
        expected = BlindDataError if problem == "refuse" else BlindConnectionError
        with pytest.raises(expected):
            await client.write_schedule([EVENING], memory.access)
        assert memory.settings.schedule.ours == OLD_SCHEDULE
        assert memory.settings.schedule.pending
        blind.faults.clear()
        blind.silent.clear()
        blind.ack_status = 0
        await asyncio.sleep(1)
        await client.read(settings=memory.access)
        assert decode_schedule(blind.controller[CHAR_SCHEDULE]).events == (EVENING,)
        assert memory.settings.schedule.ours == blind.settings[CHAR_SCHEDULE]
        assert memory.settings.schedule.replaced == (OLD_SCHEDULE[:4],)

    run(main())


def test_lost_connection_repeats_the_same_change() -> None:
    """Another timestamp would make it look like two changes."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        blind.faults.append(Fault("energy", drop=True))
        memory = quiet(settings=IN_USE)
        taken: list[int] = []

        def take() -> EnergyChange:
            taken.append(1)
            return EnergyChange(threshold=30.0)

        await make_client(blind).change_energy(take, memory.access)
        assert blind.connections == 2
        assert len(taken) == 1
        first, second = [data for char, data in blind.writes if char == CHAR_ENERGY]
        assert first == second
        energy = decode_energy(blind.controller[CHAR_ENERGY])
        assert (energy.enabled, energy.threshold) == (True, 30)

    run(main())


def test_switching_energy_savings_on_starts_a_stopped_clock() -> None:
    """The blind measures nothing without it."""

    async def main() -> None:
        blind = with_settings(NO_SCHEDULE, UNUSED_ENERGY)
        memory = Memory()
        state = await make_client(blind).change_energy(
            lambda: EnergyChange(enabled=True), memory.access
        )
        assert state.clock is ClockResult.WRITTEN
        # It is sent again with the clock, as the motor controller may just have
        # restarted and forgotten it.
        assert written(blind)[0] == CHAR_ENERGY
        assert written(blind)[1:].count(CHAR_ENERGY) == 1
        assert blind.saves_energy

    run(main())


def test_repeated_change_is_not_followed_by_an_older_one() -> None:
    """The regular repair would bring back what the change has replaced."""

    async def main() -> None:
        blind = SimulatedBlind(flags=RUNNING)
        blind.set_up(SCHEDULE, ENERGY)
        memory = Memory()
        client = make_client(blind)
        await client.change_energy(lambda: EnergyChange(enabled=True), memory.access)
        blind.silent.add(CHAR_ACK)
        with pytest.raises(BlindError):
            await client.change_energy(
                lambda: EnergyChange(threshold=26.0), memory.access
            )
        blind.silent.clear()
        blind.reset_controller()
        blind.writes.clear()
        await client.read(settings=memory.access)
        energy = decode_energy(blind.controller[CHAR_ENERGY])
        assert (energy.enabled, energy.threshold) == (True, 26)
        assert written(blind).count(CHAR_ENERGY) == 1

    run(main())


# Events that are about to run


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (-4, ClockResult.WRITTEN),
        (-3, ClockResult.POSTPONED),
        (0, ClockResult.POSTPONED),
        (3, ClockResult.POSTPONED),
        (4, ClockResult.WRITTEN),
    ],
)
def test_clock_waits_for_an_event(minutes: int, expected: ClockResult) -> None:
    """The blind would skip the event if its clock were set in that minute."""

    async def main() -> None:
        at = (LOCAL_TIME + timedelta(minutes=minutes)).time().replace(second=0)
        schedule = encode_schedule([replace(EVENING, at=at)], LOCAL_TIME)
        blind = with_settings(schedule, flags=RUNNING)
        state = await make_client(blind).read(settings=Memory(IN_USE).access)
        assert state.clock is expected
        assert (CHAR_CLOCK in written(blind)) is (expected is ClockResult.WRITTEN)
        # A stopped clock does not run it anyway.
        blind.reset_controller()
        state = await make_client(blind).read(settings=Memory(IN_USE).access)
        assert state.clock is ClockResult.WRITTEN

    run(main())


def test_schedule_with_nonsense_does_not_stop_the_clock() -> None:
    """Nobody knows when it runs."""

    async def main() -> None:
        blind = with_settings(bytes.fromhex("40EFDB30C207BEFF"), flags=RUNNING)
        state = await make_client(blind).read(settings=Memory().access)
        assert state.clock is ClockResult.WRITTEN

    run(main())


def test_events_near_midnight_and_sunset() -> None:
    """Both need a little calculation."""
    margin = timedelta(minutes=3)

    def is_near(event: ScheduleEvent, now: datetime, *, has_place: bool = True) -> bool:
        clock = clock_update(now=lambda: now, has_coordinates=has_place)
        return is_near_event(encode_schedule([event], now), clock, margin)

    midnight = LOCAL_TIME.replace(hour=23, minute=59)
    early = replace(EVENING, at=time(0, 1))
    assert is_near(early, midnight)
    assert not is_near(replace(early, enabled=False), midnight)
    now = LOCAL_TIME.replace(hour=16, minute=30)
    place = Place(40, -74, -20)
    sunset = replace(EVENING, at=time(16, 30), follow_sun=True)
    (stored,) = stored_events([sunset], now.date(), place, dst_active=False)
    assert stored.at == time(18, 2)
    assert shown_event(stored, now.date(), place, dst_active=False) == sunset
    assert is_near(stored, now)
    assert not is_near(stored, now.replace(hour=18, minute=2))
    assert not is_near(stored, now, has_place=False)
    # In summer, the clock shows an hour more than the standard offset says.
    summer = datetime(2026, 7, 1, 20, tzinfo=timezone(timedelta(hours=-4)))
    sunset = replace(sunset, at=time(20))
    (evening,) = stored_events([sunset], summer.date(), place, dst_active=True)
    assert is_near(evening, summer)
    assert not is_near(evening, summer - timedelta(hours=1))
    # It stays the same when it is written back on another day.
    later = LOCAL_TIME.date() + timedelta(days=100)
    shown = shown_event(stored, later, place, dst_active=True)
    events = [EVENING, stored]
    assert stored_events([shown, EVENING], later, place, True, events) == events[::-1]


@pytest.mark.parametrize("step", ["read", "read energy"])
def test_lost_while_reading_the_settings(step: str) -> None:
    """Then nobody knows whether they are still the same."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault(step, drop=True)])
        blind.faults[0].error = BleakError()
        memory = Memory(IN_USE)
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is ClockResult.UNREAD
        assert memory.settings == IN_USE
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is ClockResult.WRITTEN

    run(main())


@pytest.mark.parametrize("clock_runs", [False, True])
def test_unknown_time_does_not_stop_repairs(clock_runs: bool) -> None:
    """They do not depend on it, and old settings may be running."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING if clock_runs else READY)
        ours = replace(IN_USE.schedule, ours=KEPT_SCHEDULE, replaced=(SCHEDULE[:4],))
        memory = Memory(replace(IN_USE, schedule=ours), clock=None)
        state = await make_client(blind).read(settings=memory.access)
        assert state.clock is ClockResult.UNCHANGED
        assert written(blind) == [CHAR_SCHEDULE]
        assert blind.controller[CHAR_SCHEDULE] == KEPT_SCHEDULE

    run(main())


def test_failed_change_does_not_hide_one_from_the_app() -> None:
    """What the app has set last must also survive a reset."""

    async def main() -> None:
        blind = with_settings(flags=RUNNING)
        theirs = b"\x99" + ENERGY[1:]
        ours = replace(IN_USE.energy, latest=ENERGY_OFF, ours=ENERGY_OFF)
        memory = quiet(settings=replace(IN_USE, energy=ours))
        blind.set_up(SCHEDULE, theirs)
        client = make_client(blind)
        blind.faults.append(Fault("energy", error=BleakError(), drop=True, times=9))
        with pytest.raises(BlindError):
            await client.change_energy(
                lambda: EnergyChange(threshold=30.0), memory.access
            )
        blind.faults.clear()
        await client.read(settings=memory.access)
        assert memory.settings.energy.ours == theirs
        blind.reset_controller()
        await client.read(settings=memory.access)
        assert blind.saves_energy

    run(main())


def test_reset_blind_does_not_run_its_old_schedule() -> None:
    """The motor controller got it from the Bluetooth chip right before the reset."""

    async def main() -> None:
        blind = with_settings(NO_SCHEDULE, UNUSED_ENERGY)
        blind.controller[CHAR_SCHEDULE] = SCHEDULE
        memory = Memory()
        client = make_client(blind)
        state = await client.read(settings=memory.access)
        assert state.clock is ClockResult.WRITTEN
        assert not blind.runs_schedule
        assert written(blind) == SETTINGS
        blind.writes.clear()
        memory.clock = clock_update(due=False)
        await client.read(settings=memory.access)
        assert not written(blind)

    run(main())


def test_measurements_survive_a_late_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clock must not use up the time of the whole operation."""
    monkeypatch.setattr(client_module, "SYNC_TIMEOUT", 1000)

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("location", hang=True)])
        policy = RetryPolicy(2, 5, 0, 8)
        state = await make_client(blind).read(policy, settings=Memory(IN_USE).access)
        assert state.clock is ClockResult.FAILED
        assert state.sensors is not None

    run(main())


def test_paused_client_leaves_the_blind_alone() -> None:
    """Another client can check a new key, while commands wait."""

    async def main() -> None:
        blind = SimulatedBlind()
        limiter = asyncio.Semaphore(1)
        client = make_client(blind, limiter)
        moving = asyncio.create_task(client.move(100))
        await asyncio.sleep(1)
        async with client.paused():
            assert moving.done()
            assert blind.link is None
            waiting = asyncio.create_task(client.move(50))
            assert (await make_client(blind, limiter).read()).angle == 100
            await asyncio.sleep(1)
            assert not waiting.done()
        assert (await waiting).angle == blind.angle == 50

    run(main())
