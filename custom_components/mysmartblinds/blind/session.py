"""One connection to a blind. Never reused after an error."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
import logging
import re

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError

from .codecs import (
    decode_ack,
    decode_angle,
    decode_offered_key,
    decode_sensors,
    decode_status,
    encode_angle,
    encode_key,
)
from .const import (
    CHAR_ACK,
    CHAR_ANGLE,
    CHAR_PASSKEY,
    CHAR_SENSORS,
    CHAR_STATUS,
    StatusFlag,
)
from .exceptions import (
    BlindConnectionError,
    BlindDataError,
    BlindMoveError,
    BlindUnreachableError,
)
from .models import Sensors

_LOGGER = logging.getLogger(__name__)

CALL_TIMEOUT = 15.0
DISCONNECT_TIMEOUT = 10.0
KEY_TIMEOUT = 5.0
SNAPSHOT_TIMEOUT = 2.0
FRESH_SENSORS_TIMEOUT = 1.5
ACK_TIMEOUT = 3.0
# A full sweep takes 9 seconds.
MOVE_TIMEOUT = 20.0

# Passkey first: with it off, a wrong key stalls the blind's send queue. Any
# other one left off stays queued on the blind and arrives at a confusing moment.
_SUBSCRIPTIONS = (CHAR_PASSKEY, CHAR_STATUS, CHAR_ANGLE, CHAR_SENSORS, CHAR_ACK)
_ACK_ANGLE = 0x1403
_ACK_VALUE = 5

# What Bleak, BlueZ, D-Bus and the proxies raise when a connection has problems.
# Only calls into those libraries are covered, so our own bugs stay visible.
LINK_ERRORS = (
    AttributeError,
    BleakError,
    EOFError,
    KeyError,
    OSError,  # Includes TimeoutError and BrokenPipeError.
)

# As libraries write it, and as BlueZ does in its paths.
_ADDRESS = re.compile(r"(?:[0-9a-f]{2}[:_]){5}[0-9a-f]{2}", re.IGNORECASE)

type Connector = Callable[[Callable[[], None]], Awaitable[BleakClient]]
type Check = Callable[[], None]


class KeyRejectedError(BlindConnectionError):
    """The blind rejected the key on this connection."""

    def __init__(self, message: str, *, was_reset: bool = False) -> None:
        """Remember whether the blind has no key any more."""
        super().__init__(message)
        self.was_reset = was_reset


class Session:
    """A connection that records everything the blind reports."""

    def __init__(self, name: str) -> None:
        """Prepare a session. Call connect() and unlock() before anything else."""
        self._name = name
        self._client: BleakClient | None = None
        self._lost = False
        self._events: list[tuple[str, bytes]] = []
        self._waiters: set[asyncio.Future[None]] = set()

    @property
    def usable(self) -> bool:
        """Return whether the connection is still up."""
        return self._client is not None and not self._lost

    @property
    def status(self) -> StatusFlag:
        """Return the latest status flags."""
        for data in self._reports(CHAR_STATUS):
            with suppress(BlindDataError):
                return decode_status(data)
        return StatusFlag(0)

    @property
    def angle(self) -> int | None:
        """Return the latest reported angle."""
        for data in self._reports(CHAR_ANGLE):
            return self.decode(decode_angle, data)
        return None

    @property
    def sensors(self) -> Sensors | None:
        """Return the latest measurements."""
        for data in self._reports(CHAR_SENSORS):
            if (sensors := self.decode(decode_sensors, data)) is not None:
                # Without a clock, the blind measures only its battery. Setting it
                # on this connection does not make the values received so far valid.
                return sensors if self._had_clock() else sensors.without_zeros()
        return None

    def _had_clock(self) -> bool:
        """Return whether the clock was already set when we connected."""
        reports = self._reports(CHAR_STATUS)
        status = self.decode(decode_status, reports[-1]) if reports else None
        return status is None or StatusFlag.CLOCK_VALID in status

    def _reports(self, char: str) -> list[bytes]:
        """Return everything reported for a characteristic, newest first."""
        return [data for uuid, data in reversed(self._events) if uuid == char]

    def decode[T](self, decoder: Callable[[bytes], T | None], data: bytes) -> T | None:
        """Decode data, treating malformed data as missing."""
        try:
            return decoder(data)
        except BlindDataError as err:
            _LOGGER.debug("%s: ignoring bad data: %s", self._name, err)
            return None

    @property
    def position(self) -> int:
        """Return how much was reported so far, to wait for what comes next."""
        return len(self._events)

    def reported_since(self, char: str, position: int) -> bool:
        """Return whether a characteristic was reported after a position."""
        return any(uuid == char for uuid, _ in self._events[position:])

    async def connect(self, connect: Connector, timeout: float) -> None:
        """Connect without unlocking, which limits this to reading the key."""
        try:
            async with asyncio.timeout(timeout):
                self._client = await connect(self._on_disconnect)
                # Failed attempts before the successful one also report a disconnect.
                self._lost = not self._client.is_connected
        except LINK_ERRORS as err:
            # Its text contains the address. Home Assistant would log that if this
            # error were the cause of ours.
            _LOGGER.debug("%s: could not connect: %s", self._name, _text(err))
            raise BlindUnreachableError("Could not connect") from None
        for char in _SUBSCRIPTIONS:
            await self.subscribe(char)

    async def subscribe(self, char: str) -> None:
        """Record what the blind reports for a characteristic."""
        client = self._require_client()
        await self._call(client.start_notify(char, self._receiver(char)), "Subscribing")

    async def read_offered_key(self) -> bytes | None:
        """Return the key of an unpaired blind, or None if it is paired.

        The key is only good for this connection. Once unlocked, a paired blind
        returns its key as well, so this must come first.
        """
        return decode_offered_key(await self.read(CHAR_PASSKEY))

    async def unlock(self, key: bytes) -> None:
        """Send the key and wait for the blind to report its angle.

        An unpaired blind is paired by this. It saves that once disconnected.
        """
        since = len(self._events)
        await self.write(CHAR_PASSKEY, encode_key(key))
        verdict = await self.wait(_is_key_verdict, since, KEY_TIMEOUT)
        if verdict is None:
            raise BlindConnectionError("The blind did not answer the key")
        status = decode_status(self._events[verdict][1])
        if StatusFlag.KEY_VALID not in status:
            raise KeyRejectedError(
                "The blind rejected the key", was_reset=StatusFlag.PAIRED not in status
            )
        # An angle that arrives after a move is written looks like its completion.
        if await self.wait(_is_angle, since, SNAPSHOT_TIMEOUT) is None:
            raise BlindConnectionError("The blind did not report its angle")

    async def close(self) -> None:
        """Disconnect. Never raises and never takes longer than its limit."""
        if self._client is None:
            return
        task = asyncio.ensure_future(self._disconnect(self._client))
        # Not asyncio.timeout(), which waits for a hung call to accept cancellation.
        await asyncio.wait({task}, timeout=DISCONNECT_TIMEOUT)
        if not task.done():
            _LOGGER.debug("%s: gave up waiting for the disconnect", self._name)
            task.cancel()

    async def _disconnect(self, client: BleakClient) -> None:
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: disconnecting failed: %s", self._name, _text(err))

    def wake(self) -> None:
        """Make a waiting operation check whether it should continue."""
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)

    def _on_disconnect(self) -> None:
        self._lost = True
        self.wake()

    def _receiver(
        self, char: str
    ) -> Callable[[BleakGATTCharacteristic, bytearray], None]:
        def receive(_: BleakGATTCharacteristic, data: bytearray) -> None:
            self._events.append((char, bytes(data)))
            self.wake()

        return receive

    async def _call[T](self, call: Awaitable[T], what: str) -> T:
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                return await call
        except LINK_ERRORS as err:
            _LOGGER.debug("%s: %s failed: %s", self._name, what, _text(err))
            raise BlindConnectionError(f"{what} failed") from None

    async def write(self, char: str, data: bytes) -> None:
        """Write a value."""
        client = self._require_client()
        await self._call(client.write_gatt_char(char, data, response=True), "Writing")

    async def read(self, char: str) -> bytes:
        """Read a value."""
        client = self._require_client()
        return bytes(await self._call(client.read_gatt_char(char), "Reading"))

    async def write_setting(self, char: str, data: bytes) -> None:
        """Write a setting and wait until the motor controller has accepted it.

        The Bluetooth chip accepts the write itself in any case, and would return
        the new value, so neither proves anything.
        """
        since = len(self._events)
        await self.write(char, data)

        def is_ack(uuid: str, ack: bytes) -> bool:
            return (
                uuid == CHAR_ACK
                and len(ack) > 2
                and decode_ack(ack)[0] == short_id(char)
            )

        acked = await self.wait(is_ack, since, ACK_TIMEOUT)
        if acked is None:
            raise BlindConnectionError("The blind did not acknowledge a setting")
        if result := decode_ack(self._events[acked][1])[1]:
            raise BlindDataError(f"The blind refused a setting with status {result}")

    def _require_client(self) -> BleakClient:
        if self._client is None or self._lost:
            raise BlindConnectionError("The connection was lost")
        return self._client

    async def wait(
        self,
        match: Callable[[str, bytes], bool],
        since: int,
        timeout: float,
        check: Check | None = None,
    ) -> int | None:
        """Return the position of the first matching report, or None in time out."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if check is not None:
                check()
            for index in range(since, len(self._events)):
                if match(*self._events[index]):
                    return index
            since = len(self._events)
            if self._lost:
                raise BlindConnectionError("The connection was lost")
            waiter = loop.create_future()
            self._waiters.add(waiter)
            try:
                async with asyncio.timeout_at(deadline):
                    await waiter
            except TimeoutError:
                return None
            finally:
                self._waiters.discard(waiter)

    async def wait_for_fresh_sensors(self) -> None:
        """Wait for measurements newer than the cached ones sent on unlocking."""
        cached = next(
            (i for i, (char, _) in enumerate(self._events) if char == CHAR_SENSORS), -1
        )
        needed = 1 if cached >= 0 else 2
        since = cached + 1
        for _ in range(needed):
            found = await self.wait(_is_sensors, since, FRESH_SENSORS_TIMEOUT)
            if found is None:
                return
            since = found + 1

    async def move(self, target: int, check: Check) -> int:
        """Move, wait for the motor to stop, and return the measured angle."""
        since = len(self._events)
        await self.write(CHAR_ANGLE, encode_angle(target))

        def is_ack(char: str, data: bytes) -> bool:
            """Match this move's acknowledgement, not that of a replaced one."""
            return (
                char == CHAR_ACK
                and len(data) > 2
                and decode_ack(data)[0] == _ACK_ANGLE
                and (len(data) <= _ACK_VALUE or data[_ACK_VALUE] == target)
            )

        acked = await self.wait(is_ack, since, ACK_TIMEOUT, check)
        if acked is None:
            raise BlindConnectionError("The blind did not acknowledge the move")
        if result := decode_ack(self._events[acked][1])[1]:
            raise BlindMoveError(f"The blind refused the move with status {result}")
        angle = await self.wait_until_stopped(acked + 1, MOVE_TIMEOUT, check)
        if angle is None:
            raise BlindConnectionError("The blind did not report where it stopped")
        return angle

    async def wait_until_stopped(
        self, since: int | None, timeout: float, check: Check
    ) -> int | None:
        """Wait for the motor to stop, from now on unless told otherwise."""
        since = len(self._events) if since is None else since
        stopped = await self.wait(_is_angle, since, timeout, check)
        if stopped is None:
            return None
        return self.decode(decode_angle, self._events[stopped][1])


def short_id(char: str) -> int:
    """Return the ID of a characteristic as acknowledgements contain it."""
    return int(char[4:8], 16)


def _is_angle(char: str, _: bytes) -> bool:
    return char == CHAR_ANGLE


def _is_sensors(char: str, _: bytes) -> bool:
    return char == CHAR_SENSORS


def _is_key_verdict(char: str, data: bytes) -> bool:
    return (
        char == CHAR_STATUS
        and len(data) >= 4
        and bool(decode_status(data) & (StatusFlag.KEY_VALID | StatusFlag.KEY_INVALID))
    )


def _text(err: BaseException) -> str:
    """Return the text of an error for the log, without addresses."""
    return _ADDRESS.sub("(address)", str(err)) or type(err).__name__
