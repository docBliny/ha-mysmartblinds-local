"""Tests for replaced moves, and for connections that end at a bad moment."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
import pytest

from custom_components.mysmartblinds.blind.client import (
    ANGLE_TOLERANCE,
    BACKGROUND_POLICY,
    BlindClient,
)
from custom_components.mysmartblinds.blind.const import StatusFlag
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindConnectionError,
    BlindError,
    BlindMoveError,
    BlindSupersededError,
)

from .simulator import Fault, SimulatedBlind, make_client, run


def now() -> float:
    """Return the simulated time."""
    return asyncio.get_running_loop().time()


async def finish(blind: SimulatedBlind) -> None:
    """Wait until the motor and all disconnects are done."""
    while blind.is_moving:
        await asyncio.sleep(0.1)
    await asyncio.sleep(11)


def test_failed_attempt_before_a_good_connection() -> None:
    """One client and callback serve all attempts of bleak-retry-connector."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("connect", false_alarm=True)])
        assert (await make_client(blind).read(BACKGROUND_POLICY)).angle == 0
        assert blind.connections == 1
        await finish(blind)

    run(main())


def test_replaced_moves_do_not_connect() -> None:
    """Repeated taps on an unreachable blind cost one attempt more, not five."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("connect", hang=True, times=99)])
        client = make_client(blind)
        moves = []
        for angle in (10, 20, 30, 40, 50):
            moves.append(asyncio.create_task(client.move(angle)))
            await asyncio.sleep(0.1)
        *replaced, latest = await asyncio.gather(*moves, return_exceptions=True)
        assert all(isinstance(err, BlindSupersededError) for err in replaced)
        assert isinstance(latest, BlindConnectionError)
        assert blind.devices_requested == 2
        assert now() < 125
        await finish(blind)

    run(main())


@pytest.mark.parametrize("step", ["subscribe", "key"])
def test_replaced_move_does_not_restart(step: str) -> None:
    """The newer move takes over as soon as the older one loses its link."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault(step, hang=True)])
        client = make_client(blind)
        old = asyncio.create_task(client.move(200))
        await asyncio.sleep(1)
        assert (await client.move(50)).angle == 50
        with pytest.raises(BlindSupersededError):
            await old
        assert blind.moves == [50]
        assert blind.connections == 2
        await finish(blind)

    run(main())


def test_failing_blind_gives_up_its_slot() -> None:
    """Its queue goes behind the blinds that are waiting."""

    async def main() -> None:
        limiter = asyncio.Semaphore(1)
        broken = SimulatedBlind(faults=[Fault("connect", hang=True, times=99)])
        client = make_client(broken, limiter)
        reads = [asyncio.create_task(client.read()) for _ in range(3)]
        await asyncio.sleep(1)
        healthy = SimulatedBlind()
        assert (await make_client(healthy, limiter).move(100)).angle == 100
        assert now() < 70
        for read in reads:
            with pytest.raises(BlindConnectionError):
                await read
        await finish(healthy)
        assert limiter._value == 1  # noqa: SLF001

    run(main())


@pytest.mark.parametrize("target", [60, 130, 200])
def test_link_that_dies_after_every_write(target: int) -> None:
    """The motor carries on, so the move must not be reported as failed."""

    async def main(delay: float) -> None:
        blind = SimulatedBlind(faults=[Fault("move", drop=True, delay=delay, times=99)])
        angle = (await make_client(blind).move(target)).angle
        # It may still be closing in on the target when it is seen to be there.
        assert angle is not None
        assert abs(angle - target) <= ANGLE_TOLERANCE
        assert len(blind.moves) <= 2
        await finish(blind)
        assert blind.angle == target

    for tick in range(0, 90, 3):
        run(main(tick / 10))


@pytest.mark.parametrize("interruption", ["cancelled", "link lost", "write lost"])
def test_motor_passes_the_target(interruption: str) -> None:
    """An angle on the way to an older target is not an arrival."""

    async def main(delay: float) -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        old = asyncio.create_task(client.move(200))
        await asyncio.sleep(1 + delay)
        if interruption == "cancelled":
            old.cancel()
            await asyncio.wait({old})
        elif interruption == "link lost":
            blind.drop(blind.link)
        else:
            blind.faults.append(Fault("move", error=BleakError("lost")))
        state = await client.move(100)
        await asyncio.wait({old})
        assert state.angle == 100
        await finish(blind)
        assert blind.angle == 100

    for tick in range(60):
        run(main(tick / 10))


def test_energy_savings_would_undo_the_move() -> None:
    """Only a real command makes the blind stay where it is."""

    async def main() -> None:
        flags = StatusFlag.CALIBRATED | StatusFlag.ENERGY_SAVINGS_MOVED
        for reports_stop in (True, False):
            blind = SimulatedBlind(start=200, flags=flags, reports_stop=reports_stop)
            assert (await make_client(blind).move(200)).angle == 200
            assert blind.moves == [200]
            await finish(blind)

    run(main())


@pytest.mark.parametrize("start", [94, 95, 98])
def test_small_move_that_got_lost(start: int) -> None:
    """The unchanged angle shows that the command never arrived."""

    async def main() -> None:
        blind = SimulatedBlind(
            start=start, faults=[Fault("move", error=BleakError("lost"))]
        )
        assert (await make_client(blind).move(100)).angle == 100
        assert blind.moves == [100]
        await finish(blind)

    run(main())


def test_blind_that_always_rests_short() -> None:
    """It has arrived, although it does not move and the link keeps dying."""

    async def main() -> None:
        blind = SimulatedBlind(
            start=96,
            motor_works=False,
            faults=[Fault("move", drop=True, times=99)],
        )
        assert (await make_client(blind).move(100)).angle == 96
        assert blind.moves == [100, 100]
        await finish(blind)

    run(main())


def test_read_while_moving() -> None:
    """The last reported angle is out of date until the motor stops."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        old = asyncio.create_task(client.move(200))
        await asyncio.sleep(3)
        read = asyncio.create_task(client.read(details=True))
        await asyncio.sleep(1)
        new = asyncio.create_task(client.move(150))
        assert (await read).angle is None
        assert (await new).angle == 150
        assert (await client.read()).angle == 150
        with pytest.raises(BlindSupersededError):
            await old
        await finish(blind)

    run(main())


def test_reversing_to_the_starting_angle() -> None:
    """The last report still says that the blind is there."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        old = asyncio.create_task(client.move(200))
        await asyncio.sleep(3)
        assert (await client.move(0)).angle == 0
        assert old.done()
        assert isinstance(old.exception(), BlindSupersededError)
        assert blind.moves == [200, 0]
        await finish(blind)
        assert blind.angle == 0

    run(main())


def test_new_move_just_as_the_old_one_ends() -> None:
    """The old stop report may arrive before the new acknowledgement."""

    async def main(delay: float) -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        old = asyncio.create_task(client.move(50))
        await asyncio.sleep(delay)
        assert (await client.move(150)).angle == 150
        await asyncio.wait({old})
        assert not old.cancelled()
        old.exception()
        assert blind.moves == [50, 150]
        await finish(blind)

    for tick in range(100):
        run(main(3 + tick / 100))


# Operations queued behind one that fails


@pytest.mark.parametrize(
    "failure", ["hang", "time limit", "bug", "cancelled", "wrong key"]
)
def test_queued_behind_a_failure(failure: str) -> None:
    """The next operation in the queue never inherits a broken connection."""

    async def main() -> None:
        blind = SimulatedBlind()
        if failure == "wrong key":
            blind.key = b"other!"
        elif failure == "bug":
            blind.faults.append(Fault("key", error=ValueError("bug")))
        else:
            blind.faults.append(Fault("key", hang=True))
        client = make_client(blind)
        limit = 5 if failure == "time limit" else BACKGROUND_POLICY.total_timeout
        policy = replace(BACKGROUND_POLICY, total_timeout=limit)
        first = asyncio.create_task(client.read(policy))
        await asyncio.sleep(0)
        queued = asyncio.create_task(client.read(BACKGROUND_POLICY))
        await asyncio.sleep(0.55)
        if failure == "cancelled":
            first.cancel()
        await asyncio.wait({first, queued})
        if failure == "wrong key":
            assert isinstance(first.exception(), BlindAuthError)
            assert isinstance(queued.exception(), BlindAuthError)
        else:
            assert first.cancelled() or isinstance(first.exception(), BlindError)
            assert queued.result().angle == 0
            assert queued.result().sensors is not None
            assert blind.connections == 2
        await finish(blind)

    run(main())


def test_link_lost_between_operations() -> None:
    """A dead connection is not passed on, even without any restarts."""

    async def main() -> None:
        blind = SimulatedBlind(drops_after_stop=True)
        client = make_client(blind)
        move = asyncio.create_task(client.move(50))
        await asyncio.sleep(1)
        read = asyncio.create_task(client.read(BACKGROUND_POLICY))
        assert (await move).angle == (await read).angle == 50
        assert blind.connections == 2
        await finish(blind)

    run(main())


# Connections


@pytest.mark.parametrize("same_blind", [True, False])
def test_waits_for_a_slow_disconnect(same_blind: bool) -> None:
    """Until the old connection is gone, it occupies the blind and the slot."""

    async def main() -> None:
        limiter = asyncio.Semaphore(1)
        blind = SimulatedBlind(faults=[Fault("disconnect", hang=True)])
        client = make_client(blind, limiter)
        await client.read()
        began = now()
        other = client if same_blind else make_client(SimulatedBlind(), limiter)
        await other.read()
        assert now() - began > 10
        await finish(blind)

    run(main())


def test_waits_for_a_slow_disconnect_before_retrying() -> None:
    """A blind accepts one connection at a time."""

    async def main() -> None:
        blind = SimulatedBlind(
            faults=[
                Fault("subscribe", error=BleakError("failed")),
                Fault("disconnect", hang=True),
            ]
        )
        assert (await make_client(blind).read()).angle == 0
        assert now() > 10
        await finish(blind)

    run(main())


def test_acknowledgement_of_the_replaced_move() -> None:
    """It says nothing about the new move, which the blind never answers."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        old = asyncio.create_task(client.move(200))
        while not blind.moves:
            await asyncio.sleep(0.001)
        blind.acknowledges = blind.motor_works = blind.reports_stop = False
        with pytest.raises(BlindMoveError):
            await client.move(20)
        assert now() < 35
        await asyncio.wait({old})
        assert isinstance(old.exception(), BlindSupersededError)
        await finish(blind)

    run(main())


def test_every_connection_uses_a_fresh_device() -> None:
    """A stored one keeps failing after an adapter or proxy restarts."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("key", drop=True, times=2)])
        devices: list[BLEDevice] = []
        connect = blind.connect

        async def record(
            device: BLEDevice, name: str, attempts: int, lost: Callable[[], None]
        ) -> object:
            devices.append(device)
            return await connect(device, name, attempts, lost)

        client = make_client(blind)
        client._connect = record  # type: ignore[assignment]  # noqa: SLF001
        await client.read()
        assert len({id(device) for device in devices}) == 3
        await finish(blind)

    run(main())


def test_connecting_succeeds_after_close() -> None:
    """A library that ignores cancellation must not move an unloaded blind."""

    async def main() -> None:
        blind = SimulatedBlind()
        connect = blind.connect

        async def stubborn(*args: object) -> object:
            task = asyncio.ensure_future(connect(*args))  # type: ignore[arg-type]
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                await asyncio.sleep(2)
            return await task

        client = make_client(blind)
        client._connect = stubborn  # type: ignore[assignment]  # noqa: SLF001
        move = asyncio.create_task(client.move(100))
        await asyncio.sleep(1)
        await client.close()
        with pytest.raises(BlindConnectionError):
            await move
        await finish(blind)
        assert blind.moves == []
        assert blind.link is None

    run(main())


# Time limits


@pytest.mark.parametrize(
    ("fault", "operation", "limit"),
    [
        (Fault("connect", hang=True, times=99), lambda c: c.move(100), 61),
        (Fault("subscribe", hang=True, times=99), lambda c: c.move(100), 50),
        (Fault("key", hang=True, times=99), lambda c: c.move(100), 50),
        (
            Fault("connect", hang=True, times=99),
            lambda c: c.read(BACKGROUND_POLICY),
            46,
        ),
        (Fault("read", hang=True, times=99), lambda c: c.read(details=True), 20),
    ],
)
def test_time_limits(
    fault: Fault, operation: Callable[[BlindClient], Awaitable[object]], limit: float
) -> None:
    """Hanging calls end long before the limit for the whole operation."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault(**vars(fault))])
        await asyncio.gather(operation(make_client(blind)), return_exceptions=True)
        assert now() < limit
        await finish(blind)

    run(main())


def test_missing_reports_are_noticed_soon() -> None:
    """A dead motor or link costs seconds, not minutes."""

    async def main() -> None:
        blind = SimulatedBlind(acknowledges=False, motor_works=False)
        with pytest.raises(BlindMoveError):
            await make_client(blind).move(100)
        assert now() < 35
        await finish(blind)

        began = now()
        blind = SimulatedBlind(start=60, faults=[Fault("move", drop=True, delay=1)])
        await make_client(blind).move(100)
        assert now() - began < 10
        await finish(blind)

    run(main())
