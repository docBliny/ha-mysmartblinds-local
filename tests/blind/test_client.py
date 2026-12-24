"""Tests for the client's normal behaviour and its retries."""

import asyncio
import logging
from unittest.mock import patch

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache
import pytest

from custom_components.mysmartblinds.blind import client as client_module
from custom_components.mysmartblinds.blind.client import (
    BACKGROUND_POLICY,
    LOW_BATTERY_POLICY,
    USER_POLICY,
    BlindClient,
    RetryPolicy,
)
from custom_components.mysmartblinds.blind.const import (
    CHAR_ANGLE,
    CHAR_PASSKEY,
    CHAR_SENSORS,
    CHAR_STATUS,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindConnectionError,
    BlindError,
    BlindLowVoltageError,
    BlindMoveError,
    BlindNotCalibratedError,
    BlindSupersededError,
    BlindTimeoutError,
    BlindUnreachableError,
    BlindValueError,
)

from . import simulator
from .simulator import KEY, Fault, SimulatedBlind, make_client, run


def now() -> float:
    """Return the simulated time."""
    return asyncio.get_running_loop().time()


async def settle() -> None:
    """Let a background disconnect finish."""
    await asyncio.sleep(1)


def test_move() -> None:
    """A move ends when the motor reports that it stopped."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        task = asyncio.create_task(client.move(100))
        await asyncio.sleep(2)
        connected = [client.connected]
        state = await task
        assert state.angle == blind.angle == 100
        assert not blind.is_moving
        assert 5 < now() < 7
        await settle()
        connected.append(client.connected)
        assert connected == [True, False]
        assert blind.link is None
        assert blind.connections == 1

    run(main())


def test_read() -> None:
    """A plain read takes the fresh measurements, and nothing it doesn't need."""

    async def main() -> None:
        blind = SimulatedBlind(start=99)
        state = await make_client(blind).read()
        assert state.angle == 99
        assert StatusFlag.CALIBRATED in state.status
        assert state.sensors is not None
        assert state.sensors.battery_percent == 59, "The cached value was used"
        assert state.version is None
        assert now() < 2
        assert [char for char, _ in blind.writes] == [CHAR_PASSKEY]
        await settle()

    run(main())


def test_read_details() -> None:
    """The details come over the same connection."""

    async def main() -> None:
        blind = SimulatedBlind()
        state = await make_client(blind).read(details=True)
        assert state.version is not None
        assert state.version.protocol == 3
        assert blind.connections == 1
        await settle()

    run(main())


def test_details_are_optional() -> None:
    """Losing the link while reading details keeps what was read before."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("read", error=BleakError("gone"))])
        state = await make_client(blind).read(BACKGROUND_POLICY, details=True)
        assert state.angle == 0
        assert state.version is None
        assert blind.connections == 1
        await settle()

    run(main())


def test_identify() -> None:
    """Identify keeps the direction bit."""

    async def main() -> None:
        blind = SimulatedBlind(flags=StatusFlag.REVERSED)
        await make_client(blind).identify()
        assert blind.writes[-1] == (CHAR_STATUS, bytes.fromhex("09000000"))
        await settle()

    run(main())


@pytest.mark.parametrize("angle", [-1, 201, 0xF2, 0xF4])
def test_invalid_angle_never_connects(angle: int) -> None:
    """Values that could damage the calibration are refused up front."""

    async def main() -> None:
        blind = SimulatedBlind()
        with pytest.raises(BlindValueError):
            await make_client(blind).move(angle)
        assert blind.devices_requested == 0

    run(main())


def test_invalid_key() -> None:
    """A key of the wrong length is refused at once."""
    with pytest.raises(BlindValueError):
        make_client(SimulatedBlind(), key=b"short")


def test_already_there() -> None:
    """A blind that rests one step short of its target need not move."""

    async def main() -> None:
        blind = SimulatedBlind(start=99)
        state = await make_client(blind).move(100)
        assert state.angle == 99
        assert blind.moves == []
        await settle()

    run(main())


def test_newer_move_wins() -> None:
    """A newer move takes over at once, over the same connection."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        first = asyncio.create_task(client.move(200))
        await asyncio.sleep(3)
        second = asyncio.create_task(client.move(50))
        third = asyncio.create_task(client.move(20))
        results = await asyncio.gather(first, second, third, return_exceptions=True)
        assert isinstance(results[0], BlindSupersededError)
        assert isinstance(results[1], BlindSupersededError)
        assert not isinstance(results[2], BaseException)
        assert results[2].angle == blind.angle == 20
        assert blind.moves == [200, 20]
        assert blind.connections == 1
        assert now() < 7
        await settle()

    run(main())


def test_newer_move_while_connecting() -> None:
    """An outdated move is never sent."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        first = asyncio.create_task(client.move(200))
        await asyncio.sleep(0.1)
        state = await client.move(50)
        with pytest.raises(BlindSupersededError):
            await first
        assert state.angle == 50
        assert blind.moves == [50]
        await settle()

    run(main())


def test_simultaneous_reads_share_a_connection() -> None:
    """Several refreshes at once cost one connection."""

    async def main() -> None:
        blind = SimulatedBlind()
        client = make_client(blind)
        states = await asyncio.gather(*(client.read() for _ in range(3)))
        assert states[0] == states[1] == states[2]
        assert blind.connections == 1
        await settle()

    run(main())


def test_blinds_share_the_limiter() -> None:
    """A room-wide command waits for free slots instead of failing."""

    async def main() -> None:
        limiter = asyncio.Semaphore(2)
        blinds = [SimulatedBlind() for _ in range(5)]
        clients = [make_client(blind, limiter) for blind in blinds]
        tasks = [asyncio.create_task(client.move(100)) for client in clients]
        while not all(task.done() for task in tasks):
            assert sum(blind.link is not None for blind in blinds) <= 2
            await asyncio.sleep(0.05)
        assert [task.result().angle for task in tasks] == [100] * 5
        await settle()
        assert limiter._value == 2  # noqa: SLF001

    run(main())


# Retries


def test_out_of_range() -> None:
    """Without a device there is nothing to retry with."""

    async def main() -> None:
        blind = SimulatedBlind(in_range=False)
        with pytest.raises(BlindUnreachableError, match="out of range"):
            await make_client(blind).move(100)
        assert blind.devices_requested == 1

    run(main())


@pytest.mark.parametrize("step", ["subscribe", "key"])
def test_restarts_are_limited(step: str) -> None:
    """A link lost before the move starts the whole operation again, twice.

    That one or two losses are survived is tested in test_recovery.py.
    """

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault(step, drop=True, times=99)])
        with pytest.raises(BlindConnectionError):
            await make_client(blind).move(100)
        assert blind.connections == 3
        assert blind.moves == []
        await settle()

    run(main())


def test_never_moves_without_a_starting_angle() -> None:
    """A late starting angle would look like the end of the move."""

    async def main() -> None:
        blind = SimulatedBlind(silent={CHAR_ANGLE})
        with pytest.raises(BlindConnectionError, match="did not report its angle"):
            await make_client(blind).move(100)
        assert blind.moves == []
        await settle()

    run(main())


def test_missing_measurements() -> None:
    """The rest of the state is still useful."""

    async def main() -> None:
        blind = SimulatedBlind(start=99, silent={CHAR_SENSORS})
        state = await make_client(blind).read()
        assert state.angle == 99
        assert state.sensors is None
        await settle()

    run(main())


def test_background_reads_do_not_restart() -> None:
    """The next scheduled check is soon enough."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("key", drop=True)])
        with pytest.raises(BlindConnectionError):
            await make_client(blind).read(BACKGROUND_POLICY)
        assert blind.connections == 1
        await settle()

    run(main())


def test_link_lost_during_move() -> None:
    """A new connection shows whether the move has to be sent again."""

    async def main() -> None:
        # The motor finishes a short move before the new connection reports.
        blind = SimulatedBlind(start=90, faults=[Fault("move", drop=True)])
        assert (await make_client(blind).move(100)).angle == 100
        assert blind.moves == [100]
        assert blind.connections == 2
        await settle()

        # A long move is still under way, so the same target is sent again.
        blind = SimulatedBlind(faults=[Fault("move", drop=True)])
        assert (await make_client(blind).move(200)).angle == 200
        assert blind.moves == [200, 200]
        await settle()

    run(main())


def test_link_lost_during_every_move() -> None:
    """A move is sent at most twice."""

    async def main() -> None:
        blind = SimulatedBlind(
            motor_works=False, faults=[Fault("move", drop=True, times=99)]
        )
        with pytest.raises(BlindMoveError):
            await make_client(blind).move(200)
        assert blind.moves == [200, 200]
        assert blind.connections == 3
        await settle()

    run(main())


@pytest.mark.parametrize("missing", ["reports_stop", "acknowledges"])
def test_missing_reports_are_verified(missing: str) -> None:
    """Without the reports, only a new connection proves the move."""

    async def main() -> None:
        blind = SimulatedBlind(start=60, **{missing: False})  # type: ignore[arg-type]
        state = await make_client(blind).move(100)
        assert state.angle == 100
        assert blind.moves == [100]
        assert blind.connections == 2
        await settle()

    run(main())


def test_blind_stops_short() -> None:
    """A stalled motor gets one more chance over the same connection."""

    async def main() -> None:
        blind = SimulatedBlind(stops_short=[-30])
        assert (await make_client(blind).move(100)).angle == 100
        assert blind.moves == [100, 100]
        assert blind.connections == 1
        await settle()

        blind = SimulatedBlind(stops_short=[-30, -21])
        with pytest.raises(BlindMoveError, match="40% instead of 50%") as err:
            await make_client(blind).move(100)
        assert err.value.state is not None
        assert err.value.state.angle == 79
        await settle()

    run(main())


def test_normal_deviation_is_accepted() -> None:
    """Blinds can rest up to 4 steps short."""

    async def main() -> None:
        blind = SimulatedBlind(stops_short=[-4])
        assert (await make_client(blind).move(200)).angle == 196
        assert blind.moves == [200]
        await settle()

    run(main())


@pytest.mark.parametrize(
    ("blind", "error"),
    [
        (SimulatedBlind(flags=StatusFlag.PAIRED), BlindNotCalibratedError),
        (
            SimulatedBlind(
                flags=StatusFlag.CALIBRATED | StatusFlag.LOW_VOLTAGE_LOCKOUT
            ),
            BlindLowVoltageError,
        ),
    ],
)
def test_never_retried(blind: SimulatedBlind, error: type[Exception]) -> None:
    """Problems that only the user can fix are reported right away."""

    async def main() -> None:
        with pytest.raises(error):
            await make_client(blind).move(100)
        assert blind.moves == []
        assert blind.connections == 1
        await settle()

    run(main())


def test_refused_move() -> None:
    """A refusal is final."""

    async def main() -> None:
        blind = SimulatedBlind(ack_status=1)
        with pytest.raises(BlindMoveError, match="status 1"):
            await make_client(blind).move(100)
        assert blind.moves == [100]
        await settle()

    run(main())


def test_wrong_key_needs_two_rejections() -> None:
    """Only a second connection makes the user enter a new key."""

    async def main() -> None:
        blind = SimulatedBlind(key=b"other!")
        client = make_client(blind)
        with pytest.raises(BlindAuthError):
            await client.read()
        assert blind.connections == 2
        await settle()

        # Any later success clears it.
        blind.key = KEY
        assert (await client.read()).angle == 0
        await settle()
        blind.connections = 0
        blind.key = b"other!"
        with pytest.raises(BlindAuthError):
            await client.read()
        assert blind.connections == 2
        await settle()

    run(main())


def test_one_false_rejection() -> None:
    """A single rejection is not believed."""

    async def main() -> None:
        blind = SimulatedBlind(key=b"other!")
        task = asyncio.create_task(make_client(blind).read())
        await asyncio.sleep(0.6)
        blind.key = KEY
        assert (await task).angle == 0
        assert blind.connections == 2
        await settle()

    run(main())


def test_total_time_limit() -> None:
    """However the time is spent, the user gets an answer."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault("key", hang=True, times=99)])
        policy = RetryPolicy(4, 60, 99, 40)
        with pytest.raises(BlindTimeoutError):
            await make_client(blind).move(100, policy)
        assert 40 <= now() < 41
        await settle()

    run(main())


@pytest.mark.parametrize(
    ("policy", "attempts"),
    [(USER_POLICY, 4), (LOW_BATTERY_POLICY, 2), (BACKGROUND_POLICY, 2)],
)
def test_default_connector(policy: RetryPolicy, attempts: int) -> None:
    """The number of attempts reaches bleak-retry-connector."""
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def establish(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        raise BleakError("no")

    async def main() -> None:
        client = BlindClient(
            "Test", KEY, SimulatedBlind().get_device, asyncio.Semaphore(1)
        )
        with (
            patch.object(client_module, "establish_connection", establish),
            pytest.raises(BlindUnreachableError, match="no"),
        ):
            await client.move(1, policy)

    run(main())
    ((args, kwargs),) = calls
    assert args[0] is BleakClientWithServiceCache
    assert kwargs["max_attempts"] == attempts


def test_unconfirmed_move() -> None:
    """The caller learns when nobody knows where the blind stopped."""

    results = []

    async def main() -> None:
        # Nothing was sent.
        blind = SimulatedBlind(in_range=False)
        client = make_client(blind)
        with pytest.raises(BlindConnectionError):
            await client.move(100)
        results.append(client.has_unconfirmed_move)

        # The blind stopped somewhere else, which was measured.
        client = make_client(SimulatedBlind(stops_short=[-50, -50]))
        with pytest.raises(BlindMoveError):
            await client.move(100)
        results.append(client.has_unconfirmed_move)

        # The blind refused, but broadcasts the angle anyway.
        blind = SimulatedBlind(ack_status=1)
        client = make_client(blind)
        with pytest.raises(BlindMoveError):
            await client.move(100)
        results.append(client.has_unconfirmed_move)
        await client.read()
        results.append(client.has_unconfirmed_move)

        # The link was lost after sending, and could not be restored.
        blind = SimulatedBlind(faults=[Fault("move", drop=True)])
        client = make_client(blind)
        move = asyncio.create_task(client.move(100))
        while not blind.moves:
            await asyncio.sleep(0.01)
        blind.in_range = False
        with pytest.raises(BlindConnectionError):
            await move
        results.append(client.has_unconfirmed_move)
        blind.in_range = True
        await client.move(0)
        results.append(client.has_unconfirmed_move)
        await settle()

    run(main())
    assert results == [False, False, True, False, True, False]


def test_key_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Not even at debug level or in errors."""
    caplog.set_level(logging.DEBUG, "custom_components.mysmartblinds")

    async def main() -> None:
        for step in ("connect", "key", "move"):
            blind = SimulatedBlind(faults=[Fault(step, error=ValueError("bug"))])
            with pytest.raises(BlindError):
                await make_client(blind).move(100)
            await settle()
        with pytest.raises(BlindAuthError):
            await make_client(SimulatedBlind(key=b"other!")).read()
        await settle()

    run(main())
    text = caplog.text.lower()
    assert "unexpected error" in text
    assert KEY.hex() not in text
    assert repr(KEY).lower() not in text
    assert CHAR_ANGLE not in text


def test_new_key_starts_without_rejections() -> None:
    """One false rejection of the new key must not count as the third."""

    async def main() -> None:
        other = b"other!"
        blind = SimulatedBlind(key=other)
        client = make_client(blind)
        with pytest.raises(BlindAuthError):
            await client.read()
        await settle()
        client.replace_key(other)
        blind.key = KEY
        task = asyncio.create_task(client.read())
        await asyncio.sleep(0.6)
        blind.key = other
        assert (await task).angle == 0
        await settle()

    run(main())


def test_no_measurements_without_clock() -> None:
    """After a reset, zeros mean that the blind has not measured anything."""

    async def main() -> None:
        blind = SimulatedBlind()
        blind.flags &= ~StatusFlag.CLOCK_VALID
        state = await make_client(blind).read()
        assert state.sensors is not None
        assert state.sensors.battery_percent == 59
        assert state.sensors.battery_millivolts == 3288
        assert state.sensors.window_temperature is None
        assert state.sensors.battery_temperature is None
        assert state.sensors.solar_millivolts is None
        assert state.sensors.light is None
        await settle()

    run(main())


def test_measured_zero() -> None:
    """With a clock, zero degrees and darkness are real."""

    async def main() -> None:
        blind = SimulatedBlind()
        blind.flags |= StatusFlag.CLOCK_VALID
        nothing = simulator.without_measurements(simulator.SENSORS_FRESH)
        with patch.object(simulator, "SENSORS_FRESH", nothing):
            state = await make_client(blind).read()
        assert state.sensors is not None
        assert state.sensors.window_temperature == 0
        assert state.sensors.light == 0
        await settle()

    run(main())
