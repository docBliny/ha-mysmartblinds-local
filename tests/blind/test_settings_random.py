"""Random sequences of events, to find what nobody has thought of.

Two promises must hold whatever happens: old settings never start unasked, and what
the user set last is what runs in the end.
"""

import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta
import random

import pytest

from custom_components.mysmartblinds.blind.client import BACKGROUND_POLICY
from custom_components.mysmartblinds.blind.codecs import (
    decode_energy,
    encode_energy,
    is_energy_enabled,
)
from custom_components.mysmartblinds.blind.const import (
    CHAR_ENERGY,
    CHAR_SCHEDULE,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.exceptions import BlindError
from custom_components.mysmartblinds.blind.models import (
    ClockResult,
    EnergyChange,
    ScheduleEvent,
    Weekday,
)
from custom_components.mysmartblinds.blind.schedule import (
    decode_schedule,
    encode_schedule,
    trim_schedule,
)
from custom_components.mysmartblinds.blind.settings import OldSettings, Settings

from .simulator import (
    ENERGY,
    LOCAL_TIME,
    SCHEDULE,
    UNUSED_ENERGY,
    Fault,
    Memory,
    SimulatedBlind,
    clock_update,
    make_client,
    run,
)

OLD_EVENTS = decode_schedule(SCHEDULE).events
STEPS = ["connect", "key", "read", "schedule", "energy", "location", "clock"]


class Walk:
    """A blind, Home Assistant, the app and a user who remembers what they set."""

    def __init__(self, seed: int) -> None:
        """Start with a blind that may have old settings."""
        self.random = random.Random(seed)
        self.log: list[str] = []
        self.now = LOCAL_TIME
        has_clock = self.random.random() < 0.3
        flags = StatusFlag.CALIBRATED | StatusFlag.PAIRED
        self.blind = SimulatedBlind(
            flags=flags | StatusFlag.CLOCK_VALID if has_clock else flags
        )
        self.client = make_client(self.blind)
        self.memory = Memory()
        # What the app has stored, and opens a room with.
        self.app = {CHAR_SCHEDULE: SCHEDULE, CHAR_ENERGY: ENERGY}
        self.has_app = True
        # None means that nobody has decided about the old settings yet.
        self.events: tuple[ScheduleEvent, ...] | None = (
            OLD_EVENTS if has_clock else None
        )
        self.saves_energy: bool | None = True if has_clock else None
        # After a write that failed, both the old and the new one are fine.
        self.certain_events = self.certain_energy = True

    def tick(self) -> datetime:
        """Let some time pass."""
        self.now += timedelta(minutes=self.random.randint(5, 600))
        self.memory.clock = clock_update(
            due=self.random.random() < 0.3, now=lambda: self.now
        )
        if self.random.random() < 0.1:
            # Home Assistant does not know the right time.
            self.memory.clock = None
        return self.now

    def new_events(self) -> tuple[ScheduleEvent, ...]:
        """Return a schedule that can be told apart."""
        minute = self.random.randrange(60)
        return tuple(
            ScheduleEvent(at=time(hour, minute), days=frozenset(Weekday), angle=0)
            for hour in range(self.random.randint(0, 6))
        )

    async def check(self) -> None:
        """Check the blind from Home Assistant."""
        await self.client.read(BACKGROUND_POLICY, settings=self.memory.access)

    async def set_schedule(self) -> None:
        """Set a schedule in Home Assistant."""
        events = self.new_events()
        try:
            await self.client.write_schedule(events, self.memory.access)
        except BlindError:
            self.certain_events = False
            raise
        self.events, self.certain_events = events, True

    async def change_energy(self) -> None:
        """Change energy savings in Home Assistant."""
        enabled = self.random.choice([None, True, False])
        change = EnergyChange(
            enabled=enabled, threshold=self.random.choice([25.0, 30.0])
        )
        ours = self.memory.settings.energy.ours
        if enabled is None and self.blind.settings[CHAR_ENERGY] != ours:
            # If a reset has switched off something new, this leaves it off.
            self.certain_energy = False
        try:
            await self.client.change_energy(lambda: change, self.memory.access)
        except BlindError:
            self.certain_energy = False
            raise
        if enabled is not None:
            self.saves_energy, self.certain_energy = enabled, True

    async def answer(self) -> None:
        """Answer the question, if there is one."""
        settings = self.memory.settings
        if not settings.question:
            return
        answer = self.random.choice(list(OldSettings))
        self.memory.settings = settings.answered(answer)
        self.log.append(answer)
        # The app may have changed it since, which the answer is not about.
        on_blind = self.blind.settings
        if settings.schedule.is_open and settings.schedule.asked == trim_schedule(
            on_blind[CHAR_SCHEDULE]
        ):
            keeps = answer is OldSettings.KEEP
            self.events = (
                decode_schedule(on_blind[CHAR_SCHEDULE]).events if keeps else ()
            )
        if settings.energy.is_open and settings.energy.asked == on_blind[CHAR_ENERGY]:
            self.saves_energy = answer is OldSettings.KEEP

    async def app_changes_schedule(self) -> None:
        """Set a schedule in the app."""
        events = self.new_events()
        data = encode_schedule(events, self.tick())
        self.app[CHAR_SCHEDULE] = data
        self._write(CHAR_SCHEDULE, data)
        self._set_clock()
        self.events, self.certain_events = events, True

    async def app_changes_energy(self) -> None:
        """Change energy savings in the app."""
        enabled = self.random.random() < 0.5
        data = encode_energy(
            replace(decode_energy(ENERGY), enabled=enabled), self.tick()
        )
        self.app[CHAR_ENERGY] = data
        self._write(CHAR_ENERGY, data)
        self._set_clock()
        self.saves_energy, self.certain_energy = enabled, True

    async def app_opens_room(self) -> None:
        """Let the app write back what it has stored, if that differs."""
        for char, data in self.app.items():
            if self.blind.settings[char][:4] != data[:4]:
                self._write(char, data)
        self._set_clock()

    def _write(self, char: str, data: bytes) -> None:
        self.blind.settings[char] = self.blind.controller[char] = data
        self.blind.flash = dict(self.blind.settings)

    def _set_clock(self) -> None:
        self.blind.flags |= StatusFlag.CLOCK_VALID

    async def wipe(self) -> None:
        """Reset the blind with its cord or a command, and pair it again.

        It has a new key then, which the app does not get.
        """
        if self.random.random() < 0.5:
            # With the cord, its clock stops as well.
            self.blind.reset_controller()
        # The motor controller still has its copies.
        self.blind.settings |= {CHAR_SCHEDULE: b"\xff" * 72, CHAR_ENERGY: UNUSED_ENERGY}
        self.blind.flash = dict(self.blind.settings)
        self.blind.drop(self.blind.link)
        self.memory.settings = Settings()
        self.has_app = False
        self.events, self.saves_energy = (), False
        self.certain_events = self.certain_energy = True

    async def reset(self) -> None:
        """Take away the power, or restart only the motor controller."""
        if self.random.random() < 0.5:
            self.blind.lose_power()
        else:
            self.blind.reset_controller()

    def assert_nothing_old_runs(self) -> None:
        """Check that only an answer starts old settings, as the app is not used."""
        if self.events is None and self.blind.runs_schedule:
            running = decode_schedule(self.blind.controller[CHAR_SCHEDULE]).events
            assert running != OLD_EVENTS, self.log
        if self.saves_energy is None:
            assert not self.blind.saves_energy or not self.certain_energy, self.log

    async def step(self, actions: list[str]) -> None:
        """Do something, which may fail."""
        name = self.random.choice(actions if self.has_app else HOME_ASSISTANT)
        self.log.append(name)
        self.tick()
        self.blind.faults.clear()
        if self.random.random() < 0.3:
            step = self.random.choice(STEPS)
            times = self.random.choice([1, 9])
            self.log.append(f"lost at {step} x{times}")
            self.blind.faults.append(Fault(step, drop=True, times=times))
        try:
            await getattr(self, name)()
        except BlindError as err:
            self.log.append(type(err).__name__)
        # Whatever was written is saved by then.
        await asyncio.sleep(1)

    async def settle(self) -> None:
        """Let Home Assistant check a few times, and answer what it asks."""
        self.blind.faults.clear()
        for _ in range(4):
            self.tick()
            self.memory.clock = clock_update(now=lambda: self.now)
            await self.check()
            await self.answer()
            await asyncio.sleep(1)
        self.blind.writes.clear()
        self.memory.clock = clock_update(due=False, now=lambda: self.now)
        state = await self.client.read(settings=self.memory.access)
        assert state.clock is ClockResult.UNCHANGED, self.log
        assert len(self.blind.writes) == 1, (self.log, "It never stops writing")
        await asyncio.sleep(1)


HOME_ASSISTANT = [
    *["check", "check", "set_schedule", "change_energy", "answer", "reset", "wipe"]
]
APP = ["app_changes_schedule", "app_changes_energy", "app_opens_room"]


@pytest.mark.parametrize("seed", range(150))
def test_nothing_old_starts_unasked(seed: int) -> None:
    """Without the app, only the user can start it."""

    async def main() -> None:
        walk = Walk(seed)
        for _ in range(12):
            await walk.step(HOME_ASSISTANT)
            walk.assert_nothing_old_runs()
        await walk.settle()
        _assert_as_wanted(walk)

    run(main())


@pytest.mark.parametrize("seed", range(150))
def test_last_change_wins(seed: int) -> None:
    """No matter whether it was made in Home Assistant or in the app."""

    async def main() -> None:
        walk = Walk(1000 + seed)
        # Home Assistant has seen what the app has stored.
        await walk.check()
        for _ in range(12):
            await walk.step(HOME_ASSISTANT + APP)
        await walk.settle()
        _assert_as_wanted(walk)

    run(main())


def _assert_as_wanted(walk: Walk) -> None:
    assert StatusFlag.CLOCK_VALID in walk.blind.flags, walk.log
    controller = walk.blind.controller
    if walk.events is not None and walk.certain_events:
        running = decode_schedule(controller[CHAR_SCHEDULE]).events
        assert running == walk.events, walk.log
    settings = walk.memory.settings
    # Nobody notices if a reset switches off energy savings that never did anything,
    # and the app sets the clock before the next check.
    is_known = walk.saves_energy is False or settings.energy.ours is not None
    if walk.saves_energy is not None and walk.certain_energy and is_known:
        assert is_energy_enabled(controller[CHAR_ENERGY]) is walk.saves_energy, walk.log
    # What Home Assistant shows is what the blind does.
    assert settings.schedule.ours == trim_schedule(controller[CHAR_SCHEDULE]), walk.log
