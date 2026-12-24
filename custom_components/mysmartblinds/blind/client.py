"""Operations on one blind, with retries and recovery from every error.

Each operation is its own task and starts from a clean slate: any error drops the
connection, so nothing that goes wrong can affect the next operation.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
import logging
from typing import Any

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .codecs import decode_version, encode_angle, encode_identify, encode_key
from .const import CHAR_STATUS, CHAR_VERSION, ENERGY_PROTOCOL, StatusFlag
from .exceptions import (
    BlindAuthError,
    BlindBusyError,
    BlindConnectionError,
    BlindDataError,
    BlindError,
    BlindLowVoltageError,
    BlindMoveError,
    BlindNotCalibratedError,
    BlindSupersededError,
    BlindTimeoutError,
    BlindUnexpectedError,
    BlindUnknownKeyError,
    BlindUnreachableError,
)
from .models import BlindState, ClockResult, EnergyChange, ScheduleEvent, Version
from .schedule import encode_schedule
from .session import MOVE_TIMEOUT, KeyRejectedError, Session
from .settings import ENERGY, SCHEDULE, RecordType, changed_energy
from .sync import SettingsAccess, read_records, synchronize, write_record

_LOGGER = logging.getLogger(__name__)

# Enough for four settings over a weak connection.
SYNC_TIMEOUT = 25.0
MAX_SENDS = 2
MAX_KEY_REJECTIONS = 2
# Blinds can stop up to 4 steps short of the requested angle.
ANGLE_TOLERANCE = 5
# They normally rest 1 step short, so moving again would change nothing.
ALREADY_THERE = 1


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How hard to try before giving up."""

    connect_attempts: int
    connect_timeout: float
    # How often to start again after losing a connection before sending anything.
    restarts: int
    total_timeout: float


USER_POLICY = RetryPolicy(
    connect_attempts=4, connect_timeout=60, restarts=2, total_timeout=120
)
# Every attempt drains a weak battery further.
LOW_BATTERY_POLICY = RetryPolicy(
    connect_attempts=2, connect_timeout=45, restarts=1, total_timeout=90
)
# Pairing takes two connections, and the user is standing at the window.
PAIRING_POLICY = RetryPolicy(
    connect_attempts=4, connect_timeout=60, restarts=3, total_timeout=180
)
BACKGROUND_POLICY = RetryPolicy(
    connect_attempts=2, connect_timeout=45, restarts=0, total_timeout=75
)

type ConnectFunction = Callable[
    [BLEDevice, str, int, Callable[[], None]], Awaitable[BleakClient]
]


async def _connect(
    device: BLEDevice, name: str, attempts: int, on_disconnect: Callable[[], None]
) -> BleakClient:
    return await establish_connection(
        BleakClientWithServiceCache,
        device,
        name,
        disconnected_callback=lambda _: on_disconnect(),
        max_attempts=attempts,
    )


class BlindClient:
    """Controls one blind. Raises only BlindError, apart from cancellation."""

    def __init__(
        self,
        name: str,
        key: bytes | None,
        get_device: Callable[[], BLEDevice | None],
        limiter: asyncio.Semaphore,
        connect: ConnectFunction = _connect,
    ) -> None:
        """Create a client, which needs no key for pairing.

        Blinds share the limiter, as adapters have few slots.
        """
        if key is not None:
            encode_key(key)
        self._name = name
        self._key = key
        self._get_device = get_device
        self._limiter = limiter
        self._connect = connect
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._session: Session | None = None
        self._closing: asyncio.Task[None] | None = None
        self._has_slot = False
        self._operations = 0
        self._latest_move = 0
        self._rejections = 0
        # Until then, the motor may still run for a move that was never confirmed.
        self._moving_until = 0.0
        self._closed = False
        # Whoever has called hold(), until release().
        self._holder: object | None = None
        # A move was sent, but where the blind stopped was never measured. Until
        # the next connection ends, the blind may broadcast the requested angle.
        self.has_unconfirmed_move = False

    @property
    def connected(self) -> bool:
        """Return whether a connection is up, during which a blind is silent."""
        return self._session is not None and self._session.usable

    @property
    def held(self) -> bool:
        """Return whether someone keeps the connection to themselves."""
        return self._holder is not None

    async def move(self, angle: int, policy: RetryPolicy = USER_POLICY) -> BlindState:
        """Move to an angle from 0 to 200, replacing any earlier move."""
        encode_angle(angle)
        self._latest_move += 1
        number = self._latest_move
        if self._session is not None:
            self._session.wake()

        def check() -> None:
            if number != self._latest_move:
                raise BlindSupersededError("A newer move replaced this one")

        return await self._run(lambda: self._move(angle, policy, check), policy)

    async def read(
        self,
        policy: RetryPolicy = USER_POLICY,
        *,
        details: bool = False,
        settings: SettingsAccess | None = None,
    ) -> BlindState:
        """Read the state. Details add the version.

        This is also the opportunity to read and repair the settings, and to set the
        clock.
        """

        async def operation() -> BlindState:
            end = _end_of(policy)
            state = await self._read(policy, details)
            if settings is None:
                return state
            access = settings
            if (version := state.version) and version.protocol < ENERGY_PROTOCOL:
                # Whoever keeps the settings does not know that yet.
                access = replace(access, has_energy=lambda: False)
            return replace(state, clock=await self._synchronize(access, end))

        return await self._run(operation, policy)

    async def write_schedule(
        self,
        events: Iterable[ScheduleEvent],
        settings: SettingsAccess,
        policy: RetryPolicy = USER_POLICY,
    ) -> BlindState:
        """Replace the schedule."""
        events = tuple(events)
        # Raises for events that a blind cannot store, before connecting.
        encode_schedule(events, datetime.now(UTC))

        def compose(current: bytes, _: bool) -> bytes:
            record = settings.load().schedule
            return encode_schedule(
                events, record.new_timestamp(datetime.now(UTC), current)
            )

        return await self._write_record(SCHEDULE, compose, settings, policy)

    async def change_energy(
        self,
        take_change: Callable[[], EnergyChange],
        settings: SettingsAccess,
        policy: RetryPolicy = USER_POLICY,
    ) -> BlindState:
        """Change energy savings. The change is taken once connected."""

        def compose(current: bytes, clock_runs: bool) -> bytes:
            return changed_energy(
                take_change(),
                settings.load(),
                current,
                clock_runs=clock_runs,
                now=datetime.now(UTC),
            )

        return await self._write_record(ENERGY, compose, settings, policy)

    async def identify(self, policy: RetryPolicy = USER_POLICY) -> BlindState:
        """Make the blind identify itself."""

        async def action(session: Session) -> BlindState:
            await session.write(CHAR_STATUS, encode_identify(session.status))
            return self._resting_state(session)

        return await self._run(lambda: self._with_session(policy, action), policy)

    async def pair(
        self,
        known_keys: Iterable[bytes],
        save_key: Callable[[bytes], Awaitable[None]],
        policy: RetryPolicy = PAIRING_POLICY,
    ) -> tuple[bytes, BlindState]:
        """Pair the blind, or find out which of the known keys it has.

        A paired blind never reveals its key again. So save_key must have stored it
        for good when it returns, and must raise an error if that is impossible.
        """
        keys = list(dict.fromkeys(known_keys))
        return await self._run(lambda: self._pair(keys, save_key, policy), policy)

    async def hold(self, policy: RetryPolicy = USER_POLICY) -> Session:
        """Connect, and stay connected until release().

        Until then, all operations fail at once, including those that are waiting.
        They must not be carried out minutes later.
        """
        self._require_open()
        self._require_free()
        holder = self._holder = object()
        try:
            return await self._run(
                lambda: self._with_session(policy, _itself), policy, holds=True
            )
        except BaseException:
            # After release(), someone else may have called this.
            if self._holder is holder:
                self.release()
            raise

    def release(self) -> None:
        """Disconnect after hold(). This never fails, and may be repeated.

        If hold() is still connecting, it must be cancelled just before this.
        """
        if self._holder is not None:
            self._holder = None
            self._drop_session()
            self._release_slot()

    @asynccontextmanager
    async def paused(self) -> AsyncIterator[None]:
        """Disconnect and make operations wait, so that another client can connect."""
        async with self._lock:
            self._require_free()
            self._drop_session()
            self._release_slot()
            if self._closing is not None:
                await asyncio.wait({self._closing})
            yield

    @property
    def key(self) -> bytes | None:
        """Return the key that the next connection uses."""
        return self._key

    def replace_key(self, key: bytes) -> None:
        """Use another key from the next connection on."""
        encode_key(key)
        self._key = key
        self._rejections = 0

    async def close(self) -> None:
        """Stop everything. Never raises, so that unloading always succeeds."""
        self._closed = True
        self.release()
        tasks = [task for task in self._tasks if task is not self._closing]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1)
        self._drop_session()
        if self._closing is not None:
            await asyncio.wait({self._closing})

    # Running operations

    def _spawn[T](self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run[T](
        self,
        operation: Callable[[], Awaitable[T]],
        policy: RetryPolicy,
        *,
        holds: bool = False,
    ) -> T:
        """Run an operation in its own task, one at a time.

        The connection passes to the next operation in the queue, if there is one.
        """
        self._require_open()
        if not holds:
            self._require_free()
        self._operations += 1
        task = self._spawn(self._exclusive(operation, policy, holds))
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and current is not None and not current.cancelling():
                # close() cancelled the operation, not its caller.
                raise BlindConnectionError("The client was closed") from None
            raise
        finally:
            self._operations -= 1
            if not self._operations and self._holder is None:
                self._drop_session()
                self._release_slot()

    async def _exclusive[T](
        self, operation: Callable[[], Awaitable[T]], policy: RetryPolicy, holds: bool
    ) -> T:
        async with self._lock:
            if not holds:
                # This may have begun while the operation was waiting.
                self._require_free()
            if not self._has_slot:
                await self._limiter.acquire()
                self._has_slot = True
            try:
                async with asyncio.timeout(policy.total_timeout):
                    return await operation()
            except BlindSupersededError:
                raise
            except BlindError:
                self._drop_session()
                raise
            except TimeoutError:
                self._drop_session()
                # Its context may be an error that contains the address.
                raise BlindTimeoutError("The blind took too long") from None
            except Exception as err:
                self._drop_session()
                _LOGGER.exception("%s: unexpected error", self._name)
                raise BlindUnexpectedError("Unexpected error") from err
            except BaseException:
                self._drop_session()
                raise
            finally:
                # Without a connection to pass on, other blinds go first.
                if not self.connected:
                    self._drop_session()
                    self._release_slot()

    def _drop_session(self) -> None:
        """Disconnect in the background, so that a hung disconnect blocks nobody."""
        session, self._session = self._session, None
        if session is not None:
            self._closing = self._spawn(session.close())

    def _release_slot(self) -> None:
        """Give up the connection slot once the connection is really gone."""
        if not self._has_slot:
            return
        self._has_slot = False
        if self._closing is None or self._closing.done():
            self._limiter.release()
        else:
            self._closing.add_done_callback(lambda _: self._limiter.release())

    # Connections

    async def _open(self, policy: RetryPolicy) -> Session:
        """Return the current connection or make a new one, and unlock it."""
        if self._session is not None and self._session.usable:
            return self._session
        if self._key is None:
            raise BlindAuthError("There is no key yet", was_reset=True)
        while True:
            session = await self._link(policy)
            try:
                await session.unlock(self._key)
            except KeyRejectedError as err:
                self._rejections += 1
                if err.was_reset or self._rejections >= MAX_KEY_REJECTIONS:
                    raise BlindAuthError(
                        "The blind rejected the key", was_reset=err.was_reset
                    ) from err
                continue
            self._rejections = 0
            if self._session is not session:
                # close() gave up waiting for a connection that succeeded after all.
                self._session = session
                self._require_open()
            return session

    async def _link(self, policy: RetryPolicy) -> Session:
        """Make a new connection, which is still locked."""
        self._drop_session()
        self._require_open()
        if self._closing is not None:
            await asyncio.wait({self._closing})
        device = self._get_device()
        if device is None:
            raise BlindUnreachableError("The blind is out of range")
        session = self._session = Session(self._name)
        await session.connect(
            partial(self._connect, device, self._name, policy.connect_attempts),
            policy.connect_timeout,
        )
        return session

    def _require_open(self) -> None:
        if self._closed:
            raise BlindConnectionError("The client is closed")

    def _require_free(self) -> None:
        if self._holder is not None:
            raise BlindBusyError("The blind is being calibrated")

    async def _with_session[T](
        self,
        policy: RetryPolicy,
        action: Callable[[Session], Awaitable[T]],
        check: Callable[[], None] = lambda: None,
        extra_restarts: Callable[[], int] = lambda: 0,
    ) -> T:
        """Run an action, starting again with a new connection if one is lost.

        The check ends an operation that was replaced before it connects again.
        """
        failures = 0
        while True:
            check()
            try:
                result = await action(await self._open(policy))
            except BlindConnectionError as err:
                self._drop_session()
                check()
                failures += 1
                if (
                    isinstance(err, BlindUnreachableError)
                    or failures > policy.restarts + extra_restarts()
                ):
                    raise
                _LOGGER.debug("%s: starting again: %s", self._name, err)
            else:
                self.has_unconfirmed_move = False
                return result

    # Pairing

    async def _pair(
        self,
        keys: list[bytes],
        save_key: Callable[[bytes], Awaitable[None]],
        policy: RetryPolicy,
    ) -> tuple[bytes, BlindState]:
        """Pair on one connection, and prove it on another one.

        The blind saves its key only after the first one. If anything goes wrong in
        between, only the next connection shows whether the blind is paired.
        """
        rejected = False
        # Success takes two connections.
        for left in range(policy.restarts + 1, -1, -1):
            error: BlindError = BlindConnectionError("The blind has lost its key")
            try:
                session = await self._link(policy)
                offered = await session.read_offered_key()
                if offered is None:
                    self._key = await self._find_key(session, keys)
                    self._rejections = 0
                    await session.wait_for_fresh_sensors()
                    return self._key, _state(session)
                # Every older key is useless now.
                keys = [offered]
                await save_key(offered)
                await session.unlock(offered)
                _LOGGER.debug("%s: paired", self._name)
            except BlindUnreachableError:
                raise
            except BlindUnknownKeyError:
                if rejected or not keys:
                    raise
                # Make sure, because the only way out would be a reset.
                rejected = True
            except (BlindConnectionError, BlindDataError) as err:
                error = err
                _LOGGER.debug("%s: trying to pair again: %s", self._name, err)
            if not left:
                break
        raise error

    async def _find_key(self, session: Session, keys: list[bytes]) -> bytes:
        """Return the key that a paired blind accepts. It is unlocked then."""
        for key in keys:
            try:
                await session.unlock(key)
            except KeyRejectedError as err:
                _LOGGER.debug("%s: %s", self._name, err)
            else:
                return key
        raise BlindUnknownKeyError("The blind has a key that is not known")

    # Operations

    def _may_be_moving(self) -> bool:
        return asyncio.get_running_loop().time() < self._moving_until

    async def _move(
        self, target: int, policy: RetryPolicy, check: Callable[[], None]
    ) -> BlindState:
        sends = 0
        start: int | None = None
        # An earlier move, not this one, may be driving the motor past the target.
        interrupts = False

        def arrived(session: Session) -> bool:
            """Return whether a new connection shows that nothing has to be sent."""
            if session.angle is None:
                return False
            distance = abs(session.angle - target)
            if sends == MAX_SENDS:
                return distance <= ANGLE_TOLERANCE
            if interrupts:
                return False
            if not sends:
                # Unless told to stay, energy savings will move the blind back.
                return (
                    distance <= ALREADY_THERE
                    and StatusFlag.ENERGY_SAVINGS_MOVED not in session.status
                )
            # A blind that has not moved at all probably never got the command.
            return distance <= (
                ALREADY_THERE if session.angle == start else ANGLE_TOLERANCE
            )

        async def action(session: Session) -> BlindState:
            nonlocal sends, start, interrupts
            check()
            if StatusFlag.LOW_VOLTAGE_LOCKOUT in session.status:
                raise _with_state(
                    BlindLowVoltageError("The battery is too low to move"), session
                )
            if StatusFlag.CALIBRATED not in session.status:
                raise _with_state(
                    BlindNotCalibratedError("The blind is not calibrated"), session
                )
            if not sends:
                start = session.angle
                interrupts = self._may_be_moving()
            if arrived(session):
                return _state(session)
            while sends < MAX_SENDS:
                sends += 1
                self._moving_until = asyncio.get_running_loop().time() + MOVE_TIMEOUT
                self.has_unconfirmed_move = True
                angle = await session.move(target, check)
                self._moving_until = 0
                if abs(angle - target) <= ANGLE_TOLERANCE:
                    return _state(session)
            if self._may_be_moving():
                # The motor still runs, but the connection that started it is gone.
                left = self._moving_until - asyncio.get_running_loop().time()
                await session.wait_until_stopped(None, left, check)
                self._moving_until = 0
                if arrived(session):
                    return _state(session)
            self.has_unconfirmed_move = False
            raise _with_state(
                BlindMoveError(
                    f"The blind stopped at {_percent(session.angle)} "
                    f"instead of {_percent(target)}"
                ),
                session,
            )

        # Each send may lose its connection once, to find out what happened.
        return await self._with_session(policy, action, check, lambda: sends)

    async def _read(self, policy: RetryPolicy, details: bool) -> BlindState:
        async def action(session: Session) -> BlindState:
            await session.wait_for_fresh_sensors()
            if not details:
                return self._resting_state(session)
            version: Version | None = None
            try:
                version = session.decode(
                    decode_version, await session.read(CHAR_VERSION)
                )
            except BlindConnectionError as err:
                # What was read already is worth more than another connection.
                _LOGGER.debug("%s: incomplete read: %s", self._name, err)
                self._drop_session()
            return replace(self._resting_state(session), version=version)

        return await self._with_session(policy, action)

    async def _write_record(
        self,
        kind: RecordType,
        compose: Callable[[bytes, bool], bytes],
        settings: SettingsAccess,
        policy: RetryPolicy,
    ) -> BlindState:
        """Write a record based on the current one, and make sure that it runs."""
        data: bytes | None = None

        async def action(session: Session) -> BlindState:
            nonlocal data
            current = kind.trim(await session.read(kind.char))
            if data is None:
                clock_runs = StatusFlag.CLOCK_VALID in session.status
                data = compose(current, clock_runs)
            await write_record(session, settings, kind, data, current)
            return self._resting_state(session)

        async def operation() -> BlindState:
            end = _end_of(policy)
            state = await self._with_session(policy, action)
            return replace(
                state, clock=await self._synchronize(settings, end, just_written=kind)
            )

        return await self._run(operation, policy)

    async def _synchronize(
        self,
        settings: SettingsAccess,
        end: float,
        just_written: RecordType | None = None,
    ) -> ClockResult:
        """Bring clock and settings in order. Never loses what was read before."""
        session = self._session
        result = ClockResult.UNREAD
        if session is None or not session.usable:
            return result

        def may_write(clock_runs: bool) -> bool:
            if self._may_be_moving():
                return False
            # Someone is waiting, so leave it for next time. But what the user has
            # just set must not wait for a clock.
            return self._operations == 1 or (
                just_written is not None and not clock_runs
            )

        try:
            async with asyncio.timeout_at(
                min(asyncio.get_running_loop().time() + SYNC_TIMEOUT, end)
            ):
                records = await read_records(session, settings, just_written)
                result = ClockResult.FAILED
                return await synchronize(session, settings, records, may_write)
        except (BlindError, TimeoutError) as err:
            _LOGGER.debug("%s: could not set the clock: %s", self._name, err)
            self._drop_session()
            return result

    def _resting_state(self, session: Session) -> BlindState:
        """Return the state, without an angle that is about to change."""
        state = _state(session)
        return replace(state, angle=None) if self._may_be_moving() else state


async def _itself(session: Session) -> Session:
    return session


def _end_of(policy: RetryPolicy) -> float:
    """Return when to stop, just before the whole operation would time out."""
    return asyncio.get_running_loop().time() + policy.total_timeout - 1


def _percent(angle: int | None) -> str:
    """Describe an angle on the scale that users know."""
    return "an unknown position" if angle is None else f"{(angle + 1) // 2}%"


def _with_state[T: BlindError](err: T, session: Session) -> T:
    """Add what the blind reported, as this explains the error."""
    err.state = _state(session)
    return err


def _state(session: Session) -> BlindState:
    return BlindState(
        status=session.status,
        angle=session.angle,
        sensors=session.sensors,
        version=None,
    )
