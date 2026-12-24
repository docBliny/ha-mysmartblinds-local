"""Tests for pairing. Losing a key means a physical reset and a new calibration."""

import asyncio
from collections.abc import Awaitable, Callable

from bleak.exc import BleakError
import pytest

from custom_components.mysmartblinds.blind.client import BlindClient
from custom_components.mysmartblinds.blind.const import CHAR_PASSKEY, StatusFlag
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindConnectionError,
    BlindDataError,
    BlindError,
    BlindKeyNotSavedError,
    BlindUnknownKeyError,
    BlindUnreachableError,
)
from custom_components.mysmartblinds.blind.models import BlindState

from .simulator import KEY, Fault, SimulatedBlind, make_client, run

OTHER_KEYS = [bytes([number]) * 6 for number in (201, 202, 203)]


class Pairing:
    """Pairs a simulated blind, and keeps the key like Home Assistant."""

    def __init__(self, blind: SimulatedBlind, known: list[bytes] | None = None) -> None:
        """Prepare a client that has no key."""
        self.blind = blind
        self.limiter = asyncio.Semaphore(1)
        self.client = BlindClient(
            "Test blind", None, blind.get_device, self.limiter, blind.connect
        )
        self.known = known or []

    async def save(self, key: bytes) -> None:
        """Save a key, which the blind must not have been told yet."""
        assert self.blind.writes == [] or not self.blind.is_paired
        await asyncio.sleep(0.05)
        self.known = [key]

    async def run(
        self, save: Callable[[bytes], Awaitable[None]] | None = None
    ) -> BlindState:
        """Pair, and check what must be true afterwards."""
        try:
            key, state = await self.client.pair(self.known, save or self.save)
        finally:
            await self.client.close()
            await asyncio.sleep(0)
            self.check()
        assert key == self.blind.key
        assert self.blind.is_paired
        assert self.blind.connections >= 1
        return state

    def check(self) -> None:
        """Check that the user can always go on from here."""
        assert self.blind.link is None
        assert not self.limiter.locked()
        if self.blind.is_paired:
            assert self.blind.key in self.known


def _unpaired() -> SimulatedBlind:
    blind = SimulatedBlind()
    blind.factory_reset()
    return blind


def test_pairing() -> None:
    """The second connection proves that the blind has saved its key."""

    async def main() -> None:
        blind = _unpaired()
        pairing = Pairing(blind)
        state = await pairing.run()
        assert blind.connections == 2
        assert StatusFlag.CALIBRATED not in state.status
        assert state.sensors is not None
        assert state.sensors.battery_percent == 59
        # It survives a power failure, and works with an ordinary client.
        blind.lose_power()
        client = make_client(blind, key=pairing.known[0])
        assert StatusFlag.KEY_VALID in (await client.read()).status
        # The new key can also be used right away.
        await client.close()

    run(main())


def test_key_that_cannot_be_saved() -> None:
    """The blind must not get it then, or nobody would know it."""

    async def main() -> None:
        async def save(_: bytes) -> None:
            raise BlindKeyNotSavedError("The disk is full")

        blind = _unpaired()
        with pytest.raises(BlindKeyNotSavedError):
            await Pairing(blind).run(save)
        assert not blind.is_paired
        assert blind.writes == []
        assert blind.connections == 1

    run(main())


@pytest.mark.parametrize("position", [0, 1, 2])
def test_known_key(position: int) -> None:
    """A blind that was paired before is found out, not changed."""

    async def main() -> None:
        blind = SimulatedBlind()
        known = [*OTHER_KEYS[:position], KEY, *OTHER_KEYS[position:]]
        await Pairing(blind, known).run()
        assert blind.connections == 1
        assert blind.key == KEY

    run(main())


@pytest.mark.parametrize("known", [[], OTHER_KEYS])
def test_unknown_key(known: list[bytes]) -> None:
    """It sends the user into a reset, so it has to be certain."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = BlindClient(
            "Test blind", None, blind.get_device, asyncio.Semaphore(1), blind.connect
        )

        async def save(_: bytes) -> None:
            raise AssertionError("There is nothing to save")

        with pytest.raises(BlindUnknownKeyError):
            await client.pair(known, save)
        assert blind.connections == (2 if known else 1)
        # A weak connection proves nothing.
        blind.faults.append(Fault("key", error=BleakError("lost"), times=99))
        if known:
            with pytest.raises(BlindConnectionError):
                await client.pair(known, save)
        await client.close()

    run(main())


def test_missing_blind() -> None:
    """There is no point in trying that more than once."""

    async def main() -> None:
        blind = _unpaired()
        blind.in_range = False
        with pytest.raises(BlindUnreachableError):
            await Pairing(blind).run()
        assert blind.devices_requested == 1

    run(main())


@pytest.mark.parametrize(
    "data", ["", "010203040506", "00020304050600", "010203FE050600", "01020304050601"]
)
def test_damaged_key(data: str) -> None:
    """Saving it as a key would lock everyone out."""

    async def main() -> None:
        blind = _unpaired()
        blind.corrupt[CHAR_PASSKEY] = bytes.fromhex(data)
        pairing = Pairing(blind)
        with pytest.raises(BlindDataError):
            await pairing.run()
        assert pairing.known == []
        assert blind.writes == []
        del blind.corrupt[CHAR_PASSKEY]

    run(main())


@pytest.mark.parametrize("step", ["connect", "subscribe", "read key", "key"])
@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize(
    "fault",
    [
        {"error": BleakError("lost"), "drop": True},
        {"drop": True},
        {"drop": True, "delay": 0.12},
        {"hang": True},
    ],
)
def test_weak_connection(step: str, times: int, fault: dict[str, object]) -> None:
    """The next connection shows whether the blind has taken the key."""

    async def main() -> None:
        blind = _unpaired()
        blind.faults.append(Fault(step, times=times, **fault))  # type: ignore[arg-type]
        pairing = Pairing(blind)
        try:
            await pairing.run()
        except BlindUnreachableError:
            # Connecting has retries of its own.
            assert step == "connect"
            blind.faults.clear()
            pairing = Pairing(blind, pairing.known)
            await pairing.run()

    run(main())


def test_blind_that_forgets_its_key() -> None:
    """It loses power before it has saved the key, and then every time."""

    async def main(failures: int) -> None:
        blind = _unpaired()
        drop, left = blind.drop, failures

        def lose_power(link: object, *, save: bool = True) -> None:
            nonlocal left
            if save and left and blind.is_paired:
                left -= 1
                blind.lose_power()
            else:
                drop(link, save=save)  # type: ignore[arg-type]

        blind.drop = lose_power  # type: ignore[method-assign]
        if failures < 4:
            await Pairing(blind).run()
            return
        with pytest.raises(BlindConnectionError, match="lost its key"):
            await Pairing(blind).run()
        assert not blind.is_paired

    for failures in (1, 2, 3, 99):
        run(main(failures))


@pytest.mark.parametrize("what", ["power", "link", "close", "cancel"])
def test_interruption_at_any_moment(what: str) -> None:
    """Nobody may ever be locked out, whatever happens at whichever moment."""

    async def main(moment: float) -> bool:
        blind = _unpaired()
        pairing = Pairing(blind)
        task = asyncio.create_task(pairing.client.pair([], pairing.save))
        await asyncio.wait({task}, timeout=moment)
        finished = task.done()
        if what == "power":
            blind.lose_power()
        elif what == "link":
            blind.drop(blind.link)
        elif what == "close":
            await pairing.client.close()
        else:
            task.cancel()
        await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()):
            assert isinstance(error, BlindError)
            # Connecting has retries of its own.
            assert what != "link" or isinstance(error, BlindUnreachableError)
        await pairing.client.close()
        await asyncio.sleep(0)
        pairing.check()
        # Trying again always works.
        await Pairing(blind, pairing.known).run()
        return finished

    moment = 0.0
    while not run(main(moment)):
        moment += 0.01
    assert moment > 1


def test_ordinary_client_of_a_blind_that_was_reset() -> None:
    """One rejection is enough, because the blind says that it has no key."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        await client.read()
        blind.factory_reset()
        connections = blind.connections
        with pytest.raises(BlindAuthError) as info:
            await client.read()
        assert info.value.was_reset
        assert blind.connections == connections + 1
        await client.close()

        blind = SimulatedBlind()
        client = make_client(blind, key=OTHER_KEYS[0])
        with pytest.raises(BlindAuthError) as info:
            await client.read()
        assert not info.value.was_reset
        assert blind.connections == 2
        await client.close()

    run(main())


def test_client_without_a_key() -> None:
    """It can only pair, but works normally after that."""

    async def main() -> None:
        blind = _unpaired()
        pairing = Pairing(blind)
        with pytest.raises(BlindAuthError):
            await pairing.client.read()
        assert blind.connections == 0
        await pairing.client.pair([], pairing.save)
        await pairing.client.read()
        assert blind.connections == 3
        await pairing.client.close()

    run(main())
