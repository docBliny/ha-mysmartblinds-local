"""A simulated blind, and an event loop that skips over waiting time."""

import asyncio
from collections.abc import Callable, Coroutine
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import selectors
from typing import Any, cast

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from custom_components.mysmartblinds.blind.client import BlindClient
from custom_components.mysmartblinds.blind.clock import ClockUpdate
from custom_components.mysmartblinds.blind.codecs import is_energy_enabled
from custom_components.mysmartblinds.blind.const import (
    CHAR_ACK,
    CHAR_ANGLE,
    CHAR_CALIBRATION,
    CHAR_CLOCK,
    CHAR_ENERGY,
    CHAR_LOCATION,
    CHAR_PASSKEY,
    CHAR_SCHEDULE,
    CHAR_SENSORS,
    CHAR_STATUS,
    CHAR_VERSION,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.schedule import has_enabled_events
from custom_components.mysmartblinds.blind.settings import Settings
from custom_components.mysmartblinds.blind.sync import SettingsAccess

KEY = bytes.fromhex("0102030405AB")
STEPS_PER_SECOND = 22
JOG_TIME = 0.3
# The motor needs some time to get going. This is how fast it is during the first
# jogs of a row. 8 jogs at full speed turn the slats by 25 steps, and 3 jogs at 40 %
# by 1 step.
JOG_STARTS = (0.1, 0.4)
# Something stored sooner after the previous time may be lost.
ERASE_TIME = 2.0
LOCAL_TIME = datetime(2026, 12, 23, 14, 5, 30, tzinfo=timezone(timedelta(hours=-5)))
SENSORS_CACHED = bytes.fromhex("3900D80C00004C13D90011010000")
SENSORS_FRESH = bytes.fromhex("3B00D80C00004C13D90011010000")
VERSION = bytes.fromhex("000000000000 0D03 0000 0203 0000 0200")
SCHEDULE = bytes.fromhex("40EFDB30C201BE64") + b"\xff" * 64
# Another one, 17:00 every day.
KEPT_SCHEDULE = bytes.fromhex("80EFDB30FC03FF00")
LOCATION = bytes.fromhex("0300 0E03 0B00 0701 28 B6FF EC")
ENERGY = bytes.fromhex("40EFDB3064C84001C8031E00")
# What a blind starts with. Most of it makes no sense.
UNUSED_ENERGY = bytes.fromhex("FFFFFFFF64C89600FFFC00FF")

STEPS = {
    CHAR_PASSKEY: "key",
    CHAR_ANGLE: "move",
    CHAR_SCHEDULE: "schedule",
    CHAR_ENERGY: "energy",
    CHAR_LOCATION: "location",
    CHAR_CLOCK: "clock",
    CHAR_CALIBRATION: "calibrate",
}
SETTINGS = (CHAR_SCHEDULE, CHAR_ENERGY, CHAR_LOCATION, CHAR_CLOCK)


class _JumpingSelector(selectors.DefaultSelector):
    """Moves the clock forward instead of waiting."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[Any]:
        if timeout is None:
            raise RuntimeError("Deadlock: nothing is left that could wake the loop")
        self.now += max(timeout, 0)
        return super().select(0)


class _JumpingLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self._jumping = _JumpingSelector()
        super().__init__(self._jumping)

    def time(self) -> float:
        return self._jumping.now


def run[T](main: Coroutine[Any, Any, T]) -> T:
    """Run a test in simulated time and fail if it leaves a task behind."""

    async def checked() -> T:
        result = await main
        await asyncio.sleep(0)
        leftover = asyncio.all_tasks() - {asyncio.current_task()}
        assert not leftover, f"Tasks left behind: {leftover}"
        return result

    with asyncio.Runner(loop_factory=_JumpingLoop) as runner:
        return runner.run(checked())


@dataclass
class Fault:
    """Something that goes wrong the next times a step is reached."""

    step: str
    error: BaseException | None = None  # Raised instead of doing the step.
    hang: bool = False  # Never returns.
    drop: bool = False  # The link goes down after the step was done,
    delay: float = 0.0  # this much later.
    false_alarm: bool = False  # An earlier attempt reports its disconnect.
    stubborn: bool = False  # Ignores cancellation while hanging.
    times: int = 1


def without_measurements(sensors: bytes) -> bytes:
    """Return what a blind reports after a reset, until its clock is set."""
    return sensors[:4] + bytes(len(sensors) - 4)


@dataclass
class SimulatedBlind:
    """Behaves like a blind, as far as the client can tell."""

    key: bytes = KEY
    start: int = 0
    flags: StatusFlag = StatusFlag.CALIBRATED | StatusFlag.PAIRED
    faults: list[Fault] = field(default_factory=list)
    motor_works: bool = True
    # Where the motor stops, relative to where it should.
    stops_short: list[int] = field(default_factory=list)
    reports_stop: bool = True
    drops_after_stop: bool = False
    acknowledges: bool = True
    ack_status: int = 0
    in_range: bool = True
    # How long the next calibration commands take, after which they are fast again.
    slow_writes: list[float] = field(default_factory=list)
    # Characteristics that never report anything.
    silent: set[str] = field(default_factory=set)
    # Replacements for reported values, to simulate corrupted data.
    corrupt: dict[str, bytes] = field(default_factory=dict)
    # Never waits, for tests in which time stands still.
    instant: bool = False
    # The motor is mounted the other way round.
    mirrored: bool = False

    def __post_init__(self) -> None:
        """Start at rest."""
        self.link: SimulatedLink | None = None
        self.moves: list[int] = []
        self.settings = {
            CHAR_SCHEDULE: SCHEDULE,
            CHAR_ENERGY: ENERGY,
            CHAR_LOCATION: LOCATION,
        }
        # The motor controller has its own copies, and only in RAM. The clock
        # does not reveal whether it knows the energy savings.
        has_clock = StatusFlag.CLOCK_VALID in self.flags
        self.controller = {
            CHAR_SCHEDULE: SCHEDULE,
            CHAR_ENERGY: ENERGY if has_clock else UNUSED_ENERGY,
        }
        # The Bluetooth chip saves settings once it is disconnected.
        self.flash = dict(self.settings)
        # Only these survive a power failure.
        self._flash_pairing = (self.key, self.is_paired)
        self._keys = 0
        # Where the slats were when each position was stored. This and the angles
        # are the same as long as nobody calibrates the blind.
        self.points: dict[int, float] = {}
        if StatusFlag.CALIBRATED in self.flags:
            self.points = {1: 200, 2: 100, 3: 0}
            self._recalculate()
        self._stored_at = float("-inf")
        self._jogs = 0
        self.speed: float = STEPS_PER_SECOND
        self.writes: list[tuple[str, bytes]] = []
        self.connections = 0
        self.devices_requested = 0
        self._from: float = self.start
        self._to: float = self.start
        self._began = 0.0
        self._stop: asyncio.Handle | None = None
        self._reports: list[asyncio.Handle] = []

    def set_up(
        self, schedule: bytes, energy: bytes, *, controller: bool = True
    ) -> None:
        """Store settings, as if another client had written them earlier."""
        self.settings |= {CHAR_SCHEDULE: schedule, CHAR_ENERGY: energy}
        self.flash = dict(self.settings)
        if controller:
            self.controller = {CHAR_SCHEDULE: schedule, CHAR_ENERGY: energy}

    @property
    def runs_schedule(self) -> bool:
        """Return whether the blind moves by itself at certain times."""
        return StatusFlag.CLOCK_VALID in self.flags and has_enabled_events(
            self.controller[CHAR_SCHEDULE]
        )

    @property
    def saves_energy(self) -> bool:
        """Return whether the blind moves by itself when it gets warm."""
        return StatusFlag.CLOCK_VALID in self.flags and is_energy_enabled(
            self.controller[CHAR_ENERGY]
        )

    @property
    def is_paired(self) -> bool:
        """Return whether the blind keeps its key to itself."""
        return StatusFlag.PAIRED in self.flags

    def _make_key(self) -> None:
        """Choose a new key, as an unpaired blind does after every connection."""
        self._keys += 1
        self.key = bytes([self._keys % 253 + 1]) * 6

    def factory_reset(self) -> None:
        """Forget everything, as after holding the cord while switching it on."""
        self.reset_controller()
        self.flags = StatusFlag(0)
        self.points = {}
        # The motor controller got the old schedule just before that.
        self.settings |= {CHAR_SCHEDULE: b"\xff" * 72, CHAR_ENERGY: UNUSED_ENERGY}
        self._make_key()
        self.drop(self.link)
        self.flash = dict(self.settings)
        self._flash_pairing = (self.key, False)

    def reset_controller(self) -> None:
        """Restart the motor controller, which then only gets the schedule back."""
        self.flags &= ~(
            StatusFlag.CLOCK_VALID
            | StatusFlag.ENERGY_SAVINGS_ACTIVE
            | StatusFlag.ENERGY_SAVINGS_MOVED
        )
        self.controller = {
            CHAR_SCHEDULE: self.settings[CHAR_SCHEDULE],
            CHAR_ENERGY: UNUSED_ENERGY,
        }

    def lose_power(self) -> None:
        """Restart everything. What was not saved yet is gone."""
        self.settings = dict(self.flash)
        self.key, paired = self._flash_pairing
        self.flags &= ~StatusFlag.PAIRED
        if paired:
            self.flags |= StatusFlag.PAIRED
        else:
            self._make_key()
        self.reset_controller()
        self.drop(self.link, save=False)

    @property
    def slats(self) -> float:
        """Return where the slats really are. Up is 200, wherever that is stored."""
        if self.instant:
            return self._to
        elapsed = asyncio.get_running_loop().time() - self._began
        travelled = int(elapsed * self.speed)
        distance = self._to - self._from
        if travelled >= abs(distance):
            return self._to
        return self._from + (travelled if distance > 0 else -travelled)

    @slats.setter
    def slats(self, position: float) -> None:
        self._from = self._to = position

    @property
    def angle(self) -> int:
        """Return where the blind believes the slats to be."""
        if StatusFlag.CALIBRATED not in self.flags:
            return 37
        top, middle, bottom = (self.points[i] for i in (1, 2, 3))
        slats = self.slats
        end, base = (top, 100) if (slats > middle) == (top > middle) else (bottom, 0)
        if end == middle:
            return 100
        share = min(max((slats - middle) / (end - middle), 0), 1)
        return round(100 + share * 100) if base else round(100 - share * 100)

    def _slats_at(self, angle: float) -> float:
        """Return where the slats are at an angle."""
        middle = self.points[2]
        end = self.points[1 if angle > 100 else 3]
        return middle + (end - middle) * abs(angle - 100) / 100

    @property
    def is_moving(self) -> bool:
        """Return whether the motor runs."""
        return self.slats != self._to

    def get_device(self) -> BLEDevice | None:
        """Return the device, as Home Assistant would."""
        self.devices_requested += 1
        return BLEDevice("AA", "SmartBlind_DFU", None) if self.in_range else None

    async def connect(
        self, _: BLEDevice, __: str, ___: int, on_disconnect: Callable[[], None]
    ) -> BleakClient:
        """Connect, as bleak-retry-connector would."""
        await asyncio.sleep(0 if self.instant else 0.4)
        assert self.link is None, "A second connection was made"
        self.link = SimulatedLink(self, on_disconnect)
        try:
            await self.reach("connect")
        except BaseException:
            self.link = None
            raise
        self.connections += 1
        return cast(BleakClient, self.link)

    async def reach(self, step: str) -> None:
        """Apply the fault for this step, if there is one."""
        await asyncio.sleep(0 if self.instant else 0.02)
        if step == "calibrate" and self.slow_writes:
            await asyncio.sleep(self.slow_writes.pop(0))
        for fault in self.faults:
            if fault.step == step and fault.times:
                fault.times -= 1
                while fault.hang:
                    with contextlib.suppress(
                        *[asyncio.CancelledError] * fault.stubborn
                    ):
                        await asyncio.sleep(1000)
                    if fault.stubborn and asyncio.get_running_loop().time() > 900:
                        return
                if fault.error is not None:
                    raise fault.error
                if fault.false_alarm and self.link is not None:
                    self.link.lost()
                    self.link.is_connected = True
                if fault.drop:
                    asyncio.get_running_loop().call_later(
                        fault.delay, self.drop, self.link
                    )

    def drop(self, link: SimulatedLink | None, *, save: bool = True) -> None:
        """Lose a connection, if it is still the current one."""
        if link is not None and link is self.link:
            if save:
                self.flash = dict(self.settings)
                self._flash_pairing = (self.key, self.is_paired)
            if not self.is_paired:
                self._make_key()
            self.link = None
            link.lost()

    def report(self, char: str, data: bytes, delay: float = 0.0) -> None:
        """Send an indication over the current link, if it still exists then."""
        link = self.link

        def send() -> None:
            if link and link is self.link and char not in self.silent:
                link.receive(char, self.corrupt.get(char, data))

        self._reports.append(self._later(delay, send))

    def _later(self, delay: float, action: Callable[[], None]) -> asyncio.Handle:
        loop = asyncio.get_running_loop()
        return (
            loop.call_soon(action) if self.instant else loop.call_later(delay, action)
        )

    def switch_off(self) -> None:
        """Cancel all timers, for tests that run in real time."""
        for timer in (*self._reports, self._stop):
            if timer is not None:
                timer.cancel()

    def unlock(self, key: bytes) -> bool:
        """Check the key and send the snapshot."""
        valid = key == self.key
        if valid:
            self.flags |= StatusFlag.PAIRED
        flag = StatusFlag.KEY_VALID if valid else StatusFlag.KEY_INVALID
        self.report(CHAR_STATUS, int(self.flags | flag).to_bytes(8, "little"), 0.1)
        if valid:
            self.report(CHAR_ANGLE, bytes([self.angle]), 0.15)
            for sensors, delay in ((SENSORS_CACHED, 0.2), (SENSORS_FRESH, 0.8)):
                if StatusFlag.CLOCK_VALID in self.flags:
                    self.report(CHAR_SENSORS, sensors, delay)
                else:
                    self.report(CHAR_SENSORS, without_measurements(sensors), delay)
        return valid

    def start_motor(self, target: int) -> None:
        """Start moving. Without a working motor, this is only acknowledged."""
        self.moves.append(target)
        locked = StatusFlag.LOW_VOLTAGE_LOCKOUT in self.flags
        if self.acknowledges:
            status = 0x11 if locked else self.ack_status
            ack = bytes([0x03, 0x14, status, 0x02, 0x30, target])
            self.report(CHAR_ACK, ack, 0.05)
        if (
            not self.motor_works
            or self.ack_status
            or locked
            or StatusFlag.CALIBRATED not in self.flags
        ):
            return
        target += self.stops_short.pop(0) if self.stops_short else 0
        self.turn(self._slats_at(target))

    def turn(self, slats: float, speed: float | None = None) -> None:
        """Turn the slats, for whatever reason, and report where they stop."""
        # Tests change the usual speed.
        speed = speed or STEPS_PER_SECOND
        self._from, self._to, self.speed = self.slats, slats, speed
        self._began = asyncio.get_running_loop().time()
        if self._stop is not None:
            self._stop.cancel()
        duration = abs(self._to - self._from) / speed + 0.3
        self._stop = self._later(duration, self._stopped)

    def calibrate(self, command: bytes) -> None:
        """Handle a command as the motor controller does, without any checks."""
        name, value = command[0], command[-1]
        moves = self.motor_works and StatusFlag.LOW_VOLTAGE_LOCKOUT not in self.flags
        reply = bytes([1, 1, name])
        if command == b"\x62\x00":
            self._jogs = 0
            if moves:
                # The motor reports that it has stopped even if it stood still.
                self.turn(self.slats)
        elif name == 0x62 and len(command) == 3 and value:
            speed = value - 256 if value > 127 else value
            assert abs(speed) <= 100
            if (StatusFlag.REVERSED in self.flags) != self.mirrored:
                speed = -speed
            if moves:
                if not self.instant and not self.is_moving:
                    self._jogs = 0
                rate = STEPS_PER_SECOND * abs(speed) / 100
                if self._jogs < len(JOG_STARTS):
                    rate *= JOG_STARTS[self._jogs]
                self._jogs += 1
                # Usually the next jog comes earlier, but then nobody waits for it.
                time = JOG_TIME - 0.1 * self.instant
                distance = rate * time * (1 if speed > 0 else -1)
                self.turn(self.slats + distance, rate)
        elif name == 0x63 and len(command) == 3:
            if moves and value in self.points:
                self.turn(self.points[value])
        elif command == b"\x64\x00":
            self.store_calibration({})
        elif command[:2] == b"\x61\x02" and command[2] in (1, 2, 3) and value == 1:
            self.store_calibration({**self.points, command[2]: self.slats})
            reply = command
        else:
            raise AssertionError(f"This must never be sent: {command.hex()}")
        self.report(CHAR_CALIBRATION, reply.ljust(20, b"\xff"), 0.05)

    def store_calibration(self, points: dict[int, float]) -> None:
        """Store positions. Knowing both ends, the blind calculates the middle."""
        now = asyncio.get_running_loop().time()
        assert self.instant or now - self._stored_at >= ERASE_TIME, "Would be lost"
        assert not self.is_moving, "Stored while moving"
        self._stored_at = now
        self.points = points
        if not points:
            self.flags &= ~StatusFlag.REVERSED
        self._recalculate()
        self.report(CHAR_STATUS, self.status_report(), 0.1)

    def _recalculate(self) -> None:
        points = self.points
        if 1 in points and 3 in points:
            points.setdefault(2, (points[1] + points[3]) / 2)
        self.flags &= ~StatusFlag.CALIBRATED
        if len(points) == 3:
            self.flags |= StatusFlag.CALIBRATED
            self.flags &= ~StatusFlag.REVERSED
            if (points[1] < points[3]) != self.mirrored:
                self.flags |= StatusFlag.REVERSED

    def status_report(self) -> bytes:
        """Return what the blind sends whenever its status changes."""
        return int(self.flags | StatusFlag.KEY_VALID).to_bytes(8, "little")

    def store_setting(self, char: str, data: bytes) -> None:
        """Keep a setting, which the motor controller then acknowledges."""
        self.settings[char] = data
        if char in self.controller and not self.ack_status:
            self.controller[char] = data
        if self.acknowledges:
            ack = int(char[4:8], 16).to_bytes(2, "little") + bytes([self.ack_status])
            self.report(CHAR_ACK, ack, 0.05)
        if char == CHAR_CLOCK and not self.ack_status:
            self.flags |= StatusFlag.CLOCK_VALID

    def _stopped(self) -> None:
        if self.reports_stop:
            self.report(CHAR_ANGLE, bytes([self.angle]))
        if self.drops_after_stop:
            asyncio.get_running_loop().call_later(0, self.drop, self.link)


class SimulatedLink:
    """The part of BleakClient that the library uses."""

    def __init__(
        self, blind: SimulatedBlind, on_disconnect: Callable[[], None]
    ) -> None:
        """Start out locked, with nothing subscribed."""
        self._blind = blind
        self._on_disconnect = on_disconnect
        self._callbacks: dict[str, Callable[..., None]] = {}
        self._unlocked = False
        self._schedule = blind.settings[CHAR_SCHEDULE].ljust(72, b"\xff")
        self.is_connected = True

    def lost(self) -> None:
        """Handle the end of the connection."""
        self.is_connected = False
        self._on_disconnect()

    def receive(self, char: str, data: bytes) -> None:
        """Pass on an indication."""
        if callback := self._callbacks.get(char):
            callback(cast(BleakGATTCharacteristic, None), bytearray(data))

    def _require_connection(self) -> None:
        if not self.is_connected:
            raise BleakError("Not connected")

    async def start_notify(self, char: str, callback: Callable[..., None]) -> None:
        """Subscribe."""
        await self._blind.reach("subscribe")
        self._require_connection()
        self._callbacks[char] = callback

    async def write_gatt_char(self, char: str, data: bytes, *, response: bool) -> None:
        """Write, always acknowledged by the Bluetooth chip itself."""
        assert response
        step = STEPS.get(char, "write")
        await self._blind.reach(step)
        self._require_connection()
        self._blind.writes.append((char, bytes(data)))
        if char == CHAR_PASSKEY:
            assert CHAR_PASSKEY in self._callbacks, "The send queue would stall"
            self._unlocked = self._blind.unlock(bytes(data[:6]))
        elif not self._unlocked:
            self._blind.drop(self)
        elif char == CHAR_ANGLE:
            self._blind.start_motor(data[0])
        elif char == CHAR_CALIBRATION:
            assert CHAR_CALIBRATION in self._callbacks, "The reply would be lost"
            self._blind.calibrate(bytes(data))
        elif char in SETTINGS:
            self._blind.store_setting(char, bytes(data))

    async def read_gatt_char(self, char: str) -> bytearray:
        """Read. Protected values are blank until unlocked."""
        await self._blind.reach("read key" if char == CHAR_PASSKEY else "read")
        if char == CHAR_ENERGY:
            await self._blind.reach("read energy")
        self._require_connection()
        if char == CHAR_PASSKEY:
            hidden = self._blind.is_paired and not self._unlocked
            value = b"\xff" * 7 if hidden else self._blind.key + b"\x00"
            return bytearray(self._blind.corrupt.get(char, value))
        values = {CHAR_VERSION: VERSION, **self._blind.settings}
        value = values[char] if self._unlocked else b"\xff" * len(values[char])
        if char == CHAR_SCHEDULE and self._unlocked:
            # A shorter schedule leaves the end of the previous one behind it.
            self._schedule = value + self._schedule[len(value) :]
            value = self._schedule
        return bytearray(self._blind.corrupt.get(char, value))

    async def disconnect(self) -> None:
        """Disconnect. The link is gone even if the call itself fails or hangs."""
        self._blind.drop(self)
        await self._blind.reach("disconnect")


def make_client(
    blind: SimulatedBlind, limiter: asyncio.Semaphore | None = None, key: bytes = KEY
) -> BlindClient:
    """Create a client for a simulated blind."""
    return BlindClient(
        "Test blind",
        key,
        blind.get_device,
        limiter or asyncio.Semaphore(1),
        blind.connect,
    )


def clock_update(
    *,
    due: bool = True,
    has_coordinates: bool = True,
    now: Callable[[], datetime] = lambda: LOCAL_TIME,
) -> ClockUpdate:
    """Return what to set the clock to."""
    return ClockUpdate(
        now=now,
        standard_offset=timedelta(hours=-5),
        location=LOCATION,
        has_coordinates=has_coordinates,
        due=due,
    )


@dataclass
class Memory:
    """Remembers settings, as Home Assistant would."""

    settings: Settings = field(default_factory=Settings)
    clock: ClockUpdate | None = field(default_factory=clock_update)
    has_energy: bool = True
    clocks_written: int = 0

    @property
    def access(self) -> SettingsAccess:
        """Return the access for a client."""

        def save(settings: Settings) -> None:
            self.settings = settings

        def clock_written(_: ClockUpdate) -> None:
            self.clocks_written += 1

        return SettingsAccess(
            load=lambda: self.settings,
            save=save,
            clock=lambda: self.clock,
            clock_written=clock_written,
            has_energy=lambda: self.has_energy,
        )
