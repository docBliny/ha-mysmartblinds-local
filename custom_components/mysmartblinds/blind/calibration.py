"""Teaches a blind where its slats are closed and where they are open.

The blind keeps its connection meanwhile, but not for longer than necessary: it is
given up after a while without input, and comes back with the next step. What was
saved stays saved, because the motor controller stores each position itself.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from enum import Enum, IntEnum
import logging

from .client import ANGLE_TOLERANCE, BlindClient
from .codecs import decode_version
from .const import (
    ANGLE_CLOSED_DOWN,
    ANGLE_CLOSED_UP,
    ANGLE_OPEN,
    CALIBRATION_PROTOCOL,
    CHAR_ANGLE,
    CHAR_CALIBRATION,
    CHAR_STATUS,
    CHAR_VERSION,
    StatusFlag,
)
from .exceptions import (
    BlindBusyError,
    BlindConnectionError,
    BlindError,
    BlindLowVoltageError,
    BlindMovedError,
    BlindMoveError,
    BlindUnexpectedError,
    BlindUnsupportedError,
)
from .models import BlindState
from .session import MOVE_TIMEOUT, Session

_LOGGER = logging.getLogger(__name__)

# The motor stops working soon below that.
MIN_BATTERY_PERCENT = 20
# After this long without input, the blind gets its connection back.
IDLE_TIMEOUT = 120.0
REPLY_TIMEOUT = 2.0
STATUS_TIMEOUT = 3.0
# The blind may ignore something that is stored while it still erases the previous one.
STORE_INTERVAL = 2.0
# Each jog command keeps the motor running for 0.3 seconds.
JOG_INTERVAL = 0.2
# It stops within that time, unless it did not move at all.
JOG_STOP_TIMEOUT = 1.5
# The motor stops 0.3 seconds after a command. If writing takes longer than this, it
# may stop in between.
JOG_SLOW_WRITE = 0.1
JOG_SETTLE_TIME = 0.8
# How long the blind may take to report that its ends have changed places.
SWAP_TIMEOUT = 0.7
# Speed in percent, and how often to repeat it. The motor does not stop at the ends
# by itself, so there is an upper limit.
# The large one turns the slats by about 31 of 200 steps, and the small one by 4 to 6.
# A lower speed hardly moves them, as the motor needs about 0.6 seconds to get going.
JOG_LARGE = (100, 8)
JOG_SMALL = (100, 3)

# Only these may ever be written to this characteristic, which also starts firmware
# updates. In particular, setting the direction (61 02 00) would turn everything
# around on a calibrated blind.
_STOP = b"\x62\x00"
_CLEAR = b"\x64\x00"
_JOG_REPLY = b"\x01\x01\x62"
_GO_REPLY = b"\x01\x01\x63"
_CLEAR_REPLY = b"\x01\x01\x64"


class Position(IntEnum):
    """The positions that a blind knows, with its own numbers."""

    CLOSED_UP = 1
    OPEN = 2
    CLOSED_DOWN = 3


ANGLES = {
    Position.CLOSED_UP: ANGLE_CLOSED_UP,
    Position.OPEN: ANGLE_OPEN,
    Position.CLOSED_DOWN: ANGLE_CLOSED_DOWN,
}


class SaveResult(Enum):
    """What became of a request to save a position."""

    SAVED = "saved"
    # The slats have not been moved since the previous position was saved. Two
    # positions in the same place would make the blind useless.
    NOT_MOVED = "not_moved"
    # Up and down may have been confused, which only the user can see.
    CHECK_DIRECTION = "check_direction"
    # The ends that the blind had were confused, so all positions have to be set.
    # The calibration has started over already.
    STARTED_OVER = "started_over"


def _is_angle(char: str, _: bytes) -> bool:
    return char == CHAR_ANGLE


def _jog_command(speed: int) -> bytes:
    if not 1 <= abs(speed) <= 100:
        raise ValueError(f"Speed is out of range: {speed}")
    return b"\x62\x01" + speed.to_bytes(1, "little", signed=True)


class Calibration:
    """Calibrates one blind, from start to end or only a part of it.

    A new calibration replaces the old one, but only once the user saves the first
    position. Until then, the blind works as before.
    """

    def __init__(
        self,
        name: str,
        client: BlindClient,
        *,
        from_scratch: bool,
        before_clearing: Callable[[], Awaitable[None]],
        on_release: Callable[[BlindState], None],
    ) -> None:
        """Prepare it without connecting.

        The callbacks save that the blind is about to lose its calibration, and take
        over what it reported when a connection ends.
        """
        self._name = name
        self._client = client
        self._from_scratch = from_scratch
        self._before_clearing = before_clearing
        self._on_release = on_release
        self._session: Session | None = None
        self._lock = asyncio.Lock()
        self._holding: asyncio.Task[Session] | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._closed = False
        self._cleared = False
        # Whether the blind was told to clear its positions, but has not confirmed it.
        self._clearing = False
        self._saved: set[Position] = set()
        # Whether the motor turns towards "up" when its counter increases. The
        # speed has the same sign, unless the blind says that it is reversed.
        self._up_increases: bool | None = None
        self._moved = False
        # Reports up to here belong to moves that were made on purpose.
        self._seen = 0
        # Where the slats were when the last connection ended, if that is known.
        self._left_at: int | None = None
        # Whether they were somewhere else when the next one began.
        self._displaced = False
        self._last_stored = float("-inf")

    @property
    def connected(self) -> bool:
        """Return whether this has a connection to the blind."""
        return self._session is not None and self._session.usable

    @property
    def has_cleared(self) -> bool:
        """Return whether the old positions are gone."""
        return self._cleared

    @property
    def from_scratch(self) -> bool:
        """Return whether this replaces all positions."""
        return self._from_scratch

    # Connecting

    async def connect(self) -> None:
        """Connect, or raise an error if the blind cannot be calibrated now."""
        async with self._exclusive():
            if self._closed:
                raise BlindConnectionError("The calibration has ended")
            if self.connected:
                return
            self._release()
            session = self._session = await self._hold()
            self._clearing = False
            self._seen = session.position
            await session.subscribe(CHAR_CALIBRATION)
            version = session.decode(decode_version, await session.read(CHAR_VERSION))
            if version is not None and version.protocol < CALIBRATION_PROTOCOL:
                raise BlindUnsupportedError("The blind is too old to be calibrated")
            await session.wait_for_fresh_sensors()
            self._require_battery(session)
            sensors = session.sensors
            percent = None if sensors is None else sensors.battery_percent
            if percent is not None and percent < MIN_BATTERY_PERCENT:
                raise BlindLowVoltageError("The battery is too low to calibrate")
            if self._up_increases is None:
                self._up_increases = StatusFlag.REVERSED not in session.status
            if StatusFlag.CALIBRATED in session.status:
                self._displaced |= (
                    self._left_at is not None
                    and session.angle is not None
                    and abs(session.angle - self._left_at) > ANGLE_TOLERANCE
                )
            elif not self._from_scratch:
                # There is nothing to correct any more.
                self.start_over()

    async def _hold(self) -> Session:
        """Get the connection, unless the calibration ends before that."""
        self._holding = holding = asyncio.create_task(self._client.hold())
        try:
            await asyncio.wait({holding})
        except asyncio.CancelledError:
            if not self._closed:
                holding.cancel()
                self._client.release()
            raise
        finally:
            self._holding = None
        if self._closed:
            raise BlindConnectionError("The calibration has ended")
        return holding.result()

    def close(self) -> None:
        """End it. The motor stops by itself, and this may be repeated."""
        self._closed = True
        if self._holding is not None:
            # Nobody waits for the connection any more, but others need the blind.
            self._holding.cancel()
            self._client.release()
        self._release()

    def _release(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        session, self._session = self._session, None
        if session is None:
            return
        self._client.release()
        status = session.status
        if self._clearing:
            # What it reported before that is out of date.
            status &= ~(StatusFlag.CALIBRATED | StatusFlag.REVERSED)
        self._left_at = session.angle if StatusFlag.CALIBRATED in status else None
        self._on_release(
            BlindState(status, session.angle, session.sensors, version=None)
        )

    @asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        """Run one step, and drop another one instead of carrying it out later.

        Someone who presses a button twice does not want the second one to happen
        after having seen the result of the first one.
        """
        if self._lock.locked():
            raise BlindBusyError("The previous step is still running")
        async with self._lock:
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
            try:
                yield
            except BlindBusyError, BlindMovedError, BlindMoveError:
                raise
            except BlindError:
                self._release()
                raise
            except Exception as err:
                self._release()
                _LOGGER.exception("%s: unexpected error", self._name)
                raise BlindUnexpectedError("Unexpected error") from err
            except BaseException:
                self._release()
                raise
            finally:
                if self._session is not None:
                    self._idle = asyncio.get_running_loop().call_later(
                        IDLE_TIMEOUT, self._release
                    )

    def _require_session(self) -> Session:
        if self._session is None or not self._session.usable:
            raise BlindConnectionError("The connection has ended")
        return self._session

    @staticmethod
    def _require_battery(session: Session) -> None:
        # The blind acknowledges everything all the same, but does not move.
        if StatusFlag.LOW_VOLTAGE_LOCKOUT in session.status:
            raise BlindLowVoltageError("The battery is too low to move")

    # Steps

    def turn_around(self) -> None:
        """Swap up and down, because the slats turned the other way."""
        self._up_increases = not self._up_increases

    def start_over(self) -> None:
        """Forget the saved positions, so that the next one replaces them all."""
        self._from_scratch = True
        self._cleared = False
        self._saved.clear()
        self._moved = False

    def adjust(self) -> None:
        """Correct single positions from now on."""
        self._from_scratch = False
        self._moved = False

    async def jog(self, *, up: bool, large: bool) -> None:
        """Turn the slats a bit, whatever the blind believes about its position."""
        async with self._exclusive():
            session = self._require_session()
            speed, repeats = JOG_LARGE if large else JOG_SMALL
            # The motor may run even if an error follows.
            self._moved = True
            loop = asyncio.get_running_loop()
            is_slow = False
            for _ in range(repeats):
                began = loop.time()
                sign = self._sign(session, up=up)
                await self._write(session, _jog_command(sign * speed))
                is_slow |= loop.time() - began > JOG_SLOW_WRITE
                # On a slow connection, the motor may have stopped before this
                # command, which then started it again.
                since = session.position
                stopped = await session.wait(
                    _is_angle, since, began + JOG_INTERVAL - loop.time()
                )
                if stopped is not None and not is_slow:
                    # Something is in the way.
                    break
            since, began = session.position, loop.time()
            await self._write(session, _STOP)
            is_slow |= loop.time() - began > JOG_SLOW_WRITE
            if not session.reported_since(CHAR_ANGLE, since):
                await session.wait(_is_angle, since, JOG_STOP_TIMEOUT)
            if is_slow or stopped is not None:
                # The motor may have stopped more than once. Later reports would look
                # as if someone had pulled the cord.
                for _ in range(repeats):
                    since = session.position
                    if await session.wait(_is_angle, since, JOG_SETTLE_TIME) is None:
                        break
            self._moved_on_purpose(session)
            self._require_battery(session)

    def _sign(self, session: Session, *, up: bool) -> int:
        """Return the sign of the speed that turns the slats that way.

        The blind may change its mind about the direction whenever something is
        stored, so this follows what it has reported last.
        """
        increases = self._up_increases if up else not self._up_increases
        reversed_ = StatusFlag.REVERSED in session.status
        return 1 if increases != reversed_ else -1

    async def go_to(self, position: Position) -> None:
        """Turn the slats to a saved position."""
        async with self._exclusive():
            session = self._require_session()
            self._require_battery(session)
            was_moved, self._moved = self._moved, False
            if not was_moved and self._is_at(session, position):
                return
            since = session.position
            await self._command(session, bytes([0x63, 1, position]), _GO_REPLY)
            await session.wait(_is_angle, since, MOVE_TIMEOUT)
            self._moved_on_purpose(session)
            self._require_battery(session)

    @staticmethod
    def _is_at(session: Session, position: Position) -> bool:
        """Return whether the slats are there, and would not report a move."""
        return (
            StatusFlag.CALIBRATED in session.status
            and session.angle is not None
            and abs(session.angle - ANGLES[position]) <= 1
        )

    async def test(self, position: Position) -> None:
        """Move the slats in the same way as the cover does."""
        async with self._exclusive():
            session = self._require_session()
            self._require_battery(session)
            self._moved = False
            target = ANGLES[position]
            try:
                angle = await session.move(target, lambda: None)
            except BlindMoveError:
                self._require_battery(session)
                raise
            finally:
                self._moved_on_purpose(session)
            if abs(angle - target) > ANGLE_TOLERANCE:
                raise BlindMoveError("The blind did not reach the position")

    async def save(self, position: Position) -> SaveResult:
        """Make the blind remember where its slats are now."""
        async with self._exclusive():
            session = self._require_session()
            self._require_battery(session)
            self._require_unmoved(session)
            # The connection may have ended right after it was stored.
            is_stored = position in self._saved and not self._moved
            if not (self._moved or self._is_first or is_stored):
                if self._from_scratch and position is not Position.OPEN:
                    return SaveResult.NOT_MOVED
                # The user is content with what the blind has.
                return SaveResult.SAVED
            if self._from_scratch and not self._cleared:
                await self._clear(session)
            was_reversed = StatusFlag.REVERSED in session.status
            if not is_stored:
                await self._store(session, position)
                self._saved.add(position)
                self._moved = False
                # What was stored may change what the blind calls its angle.
                self._moved_on_purpose(session)
            if position is Position.OPEN:
                return SaveResult.SAVED
            if not self._from_scratch:
                if await self._wait_for_status(
                    session,
                    StatusFlag.REVERSED,
                    is_set=not was_reversed,
                    timeout=SWAP_TIMEOUT,
                ):
                    # This end is now beyond the other one.
                    self.turn_around()
                    self.start_over()
                    return SaveResult.STARTED_OVER
                return SaveResult.SAVED
            if position is Position.CLOSED_UP:
                return SaveResult.SAVED
            # Knowing both ends, the blind calculates the middle itself.
            if not await self._wait_for_status(
                session, StatusFlag.CALIBRATED, is_set=True
            ):
                raise BlindConnectionError("The blind did not accept the positions")
            reversed_ = StatusFlag.REVERSED in session.status
            if reversed_ == self._up_increases:
                return SaveResult.CHECK_DIRECTION
            return SaveResult.SAVED

    @property
    def _is_first(self) -> bool:
        """Return whether the slats may have been in the right place already."""
        return self._from_scratch and not self._saved

    def _moved_on_purpose(self, session: Session) -> None:
        """Remember that the user has seen all moves so far."""
        self._seen = session.position
        self._displaced = False

    def _require_unmoved(self, session: Session) -> None:
        """Raise an error if the cord or a schedule has moved the slats meanwhile."""
        if self._displaced or session.reported_since(CHAR_ANGLE, self._seen):
            self._moved_on_purpose(session)
            # They are no longer in a place that was saved.
            self._moved = True
            raise BlindMovedError("The blind has moved by itself")

    async def _clear(self, session: Session) -> None:
        # From here on, the blind does not move until both ends are saved.
        await self._before_clearing()
        await self._wait_until_stored()
        self._require_battery(session)
        self._require_unmoved(session)
        self._clearing = StatusFlag.CALIBRATED in session.status
        try:
            await self._command(session, _CLEAR, _CLEAR_REPLY)
        finally:
            self._last_stored = asyncio.get_running_loop().time()
        if not await self._wait_for_status(
            session, StatusFlag.CALIBRATED, is_set=False
        ):
            raise BlindConnectionError("The blind did not clear its positions")
        self._clearing = False
        self._cleared = True

    async def _store(self, session: Session, position: Position) -> None:
        await self._wait_until_stored()
        self._require_unmoved(session)
        command = bytes([0x61, 2, position, 1])
        try:
            await self._command(session, command, command)
        finally:
            self._last_stored = asyncio.get_running_loop().time()

    async def _wait_until_stored(self) -> None:
        elapsed = asyncio.get_running_loop().time() - self._last_stored
        if elapsed < STORE_INTERVAL:
            await asyncio.sleep(STORE_INTERVAL - elapsed)

    @staticmethod
    async def _wait_for_status(
        session: Session,
        flag: StatusFlag,
        *,
        is_set: bool,
        timeout: float = STATUS_TIMEOUT,
    ) -> bool:
        def matches() -> bool:
            return (flag in session.status) is is_set

        if not matches():
            await session.wait(
                lambda char, _: char == CHAR_STATUS and matches(),
                session.position,
                timeout,
            )
        return matches()

    # Commands

    async def _command(self, session: Session, command: bytes, reply: bytes) -> None:
        """Send a command that may be repeated, as its reply can get lost."""
        for _ in range(2):
            since = session.position
            await self._write(session, command)
            found = await session.wait(
                # The blind fills up its replies to 20 bytes.
                lambda char, data: char == CHAR_CALIBRATION and data.startswith(reply),
                since,
                REPLY_TIMEOUT,
            )
            if found is not None:
                return
        raise BlindConnectionError("The blind did not answer")

    @staticmethod
    async def _write(session: Session, command: bytes) -> None:
        # Waiting for the response keeps jogs from piling up on the way.
        await session.write(CHAR_CALIBRATION, command)
