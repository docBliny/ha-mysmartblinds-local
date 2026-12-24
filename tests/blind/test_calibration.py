"""Tests for the calibration."""

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
import itertools
from typing import Any

from bleak.exc import BleakError
import pytest

from custom_components.mysmartblinds.blind.calibration import (
    IDLE_TIMEOUT,
    Calibration,
    Position,
    SaveResult,
    _jog_command,
)
from custom_components.mysmartblinds.blind.const import (
    CHAR_CALIBRATION,
    CHAR_SENSORS,
    CHAR_STATUS,
    CHAR_VERSION,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.exceptions import (
    BlindBusyError,
    BlindConnectionError,
    BlindLowVoltageError,
    BlindMovedError,
    BlindMoveError,
    BlindNotCalibratedError,
    BlindUnexpectedError,
    BlindUnreachableError,
    BlindUnsupportedError,
)
from custom_components.mysmartblinds.blind.models import BlindState

from .simulator import SENSORS_CACHED, VERSION, Fault, SimulatedBlind, make_client, run

UP, OPEN, DOWN = Position.CLOSED_UP, Position.OPEN, Position.CLOSED_DOWN


class Wizard:
    """What Home Assistant and its user do."""

    def __init__(self, blind: SimulatedBlind, *, from_scratch: bool = True) -> None:
        """Prepare without connecting."""
        self.blind = blind
        self.limiter = asyncio.Semaphore(1)
        self.client = make_client(blind, self.limiter)
        self.released: list[BlindState] = []
        self.warnings = 0
        self.pause = 0.05
        self.calibration = Calibration(
            "Test blind",
            self.client,
            from_scratch=from_scratch,
            before_clearing=self.before_clearing,
            on_release=self.released.append,
        )

    async def before_clearing(self) -> None:
        """Remember that the calibration is about to be cleared."""
        self.warnings += 1
        await asyncio.sleep(self.pause)

    async def turn_to(self, slats: float, *, wrong_buttons: bool = False) -> None:
        """Press the buttons until the slats are there, as the user sees them."""
        for _ in range(60):
            distance = slats - self.blind.slats
            if abs(distance) < 6:
                return
            await self.calibration.jog(
                up=(distance > 0) != wrong_buttons, large=abs(distance) > 45
            )
        raise AssertionError(f"The slats are at {self.blind.slats}")

    def assert_state(self, *, connected: bool, cleared: bool) -> None:
        """Check whether the blind is connected, and has lost its positions."""
        assert self.calibration.connected is connected
        assert self.client.held is connected
        assert self.calibration.has_cleared is cleared

    @property
    def commands(self) -> list[int]:
        """Return the first byte of every calibration command."""
        return [data[0] for char, data in self.blind.writes if char == CHAR_CALIBRATION]


@asynccontextmanager
async def _wizard(
    blind: SimulatedBlind, *, from_scratch: bool = True
) -> AsyncIterator[Wizard]:
    """Connect, and check that nothing is left behind."""
    wizard = Wizard(blind, from_scratch=from_scratch)
    await wizard.calibration.connect()
    try:
        yield wizard
    finally:
        wizard.calibration.close()
        await wizard.client.close()
        await asyncio.sleep(1)
        assert blind.link is None
        assert not blind.is_moving
        assert not wizard.limiter.locked()


def _uncalibrated(*, mirrored: bool = False, slats: float = 120) -> SimulatedBlind:
    blind = SimulatedBlind(flags=StatusFlag.PAIRED, mirrored=mirrored)
    blind.slats = slats
    return blind


def _assert_calibrated(blind: SimulatedBlind) -> None:
    assert StatusFlag.CALIBRATED in blind.flags
    assert abs(blind.points[1] - 200) < 6
    assert abs(blind.points[2] - 100) < 6
    assert abs(blind.points[3]) < 6


@pytest.mark.parametrize("mirrored", [False, True])
@pytest.mark.parametrize("calibrated", [False, True])
def test_from_scratch(mirrored: bool, calibrated: bool) -> None:
    """The user saves both ends, and the blind calculates the middle."""

    async def main() -> None:
        blind = _uncalibrated(mirrored=mirrored)
        if calibrated:
            # In the wrong places, but in the right order.
            blind = SimulatedBlind(mirrored=mirrored, start=120)
            blind.store_calibration({1: 170, 3: 20})
        async with _wizard(blind) as wizard:
            calibration = wizard.calibration
            if mirrored and not calibrated:
                # Only the user can see that.
                before = blind.slats
                await calibration.jog(up=True, large=False)
                assert blind.slats < before
                calibration.turn_around()
            await wizard.turn_to(200)
            assert (StatusFlag.CALIBRATED in blind.flags) is calibrated
            assert wizard.warnings == 0
            assert await calibration.save(UP) is SaveResult.SAVED
            wizard.assert_state(connected=True, cleared=True)
            assert wizard.warnings == 1
            await wizard.turn_to(0)
            assert await calibration.save(DOWN) is SaveResult.SAVED
            _assert_calibrated(blind)
            assert wizard.commands.count(0x64) == 1
            await calibration.go_to(OPEN)
            assert abs(blind.slats - 100) < 6
            # The user is content with that, so nothing has to be written.
            assert await calibration.save(OPEN) is SaveResult.SAVED
            assert wizard.commands.count(0x61) == 2
            for position, slats in ((UP, 200), (DOWN, 0), (OPEN, 100)):
                await calibration.test(position)
                assert abs(blind.slats - slats) < 6
        # What the blind reported last is passed on, once.
        assert [StatusFlag.CALIBRATED in s.status for s in wizard.released] == [True]
        assert wizard.released[0].angle == 100
        # Afterwards, the client works as usual.
        client = make_client(blind)
        assert (await client.move(200)).angle == 200
        assert abs(blind.slats - 200) < 6
        await client.close()

    run(main())


def test_middle_can_be_corrected() -> None:
    """Many like their slats a bit off the middle."""

    async def main() -> None:
        blind = _uncalibrated(slats=200)
        async with _wizard(blind) as wizard:
            # The slats may already be in the right place, but only at first.
            assert await wizard.calibration.save(UP) is SaveResult.SAVED
            await wizard.turn_to(0)
            await wizard.calibration.save(DOWN)
            await wizard.calibration.go_to(OPEN)
            await wizard.turn_to(120)
            assert await wizard.calibration.save(OPEN) is SaveResult.SAVED
            assert abs(blind.points[2] - 120) < 6
            assert blind.points[1] == 200

    run(main())


@pytest.mark.parametrize("mirrored", [False, True])
def test_adjusting(mirrored: bool) -> None:
    """The blind works all the time, and only what is wrong is changed."""

    async def main() -> None:
        blind = SimulatedBlind(mirrored=mirrored, start=30)
        blind.store_calibration({1: 160, 2: 100, 3: 0})
        assert (StatusFlag.REVERSED in blind.flags) is mirrored
        async with _wizard(blind, from_scratch=False) as wizard:
            calibration = wizard.calibration
            await calibration.go_to(UP)
            assert abs(blind.slats - 160) < 2
            await wizard.turn_to(200)
            assert await calibration.save(UP) is SaveResult.SAVED
            for position in (DOWN, OPEN):
                await calibration.go_to(position)
                assert await calibration.save(position) is SaveResult.SAVED
            _assert_calibrated(blind)
            assert wizard.commands.count(0x61) == 1
            assert 0x64 not in wizard.commands
            assert wizard.warnings == 0

    run(main())


def test_double_press() -> None:
    """Both ends in the same place would make the blind useless."""

    async def main() -> None:
        async with _wizard(_uncalibrated(slats=200)) as wizard:
            calibration = wizard.calibration
            first = asyncio.create_task(calibration.save(UP))
            await asyncio.sleep(0.1)
            with pytest.raises(BlindBusyError):
                await calibration.save(DOWN)
            with pytest.raises(BlindBusyError):
                await calibration.jog(up=False, large=True)
            assert await first is SaveResult.SAVED
            assert await calibration.save(DOWN) is SaveResult.NOT_MOVED
            assert set(wizard.blind.points) == {1}
            # The connection is still there.
            await wizard.turn_to(0)
            assert await calibration.save(DOWN) is SaveResult.SAVED

    run(main())


@pytest.mark.parametrize("mirrored", [False, True])
def test_confused_directions(mirrored: bool) -> None:
    """The blind would accept that, and then close the other way for good."""

    async def main() -> None:
        blind = _uncalibrated(mirrored=mirrored)
        async with _wizard(blind) as wizard:
            calibration = wizard.calibration
            if mirrored:
                calibration.turn_around()
            await wizard.turn_to(0)
            await calibration.save(UP)
            await wizard.turn_to(200)
            assert await calibration.save(DOWN) is SaveResult.CHECK_DIRECTION
            # The user sees that the slats are up, not down.
            calibration.start_over()
            assert await calibration.save(UP) is SaveResult.SAVED
            assert wizard.commands.count(0x64) == 2
            await wizard.turn_to(0)
            assert await calibration.save(DOWN) is SaveResult.SAVED
            _assert_calibrated(blind)

    run(main())


def test_user_who_ignores_the_wrong_buttons() -> None:
    """The positions are right all the same, which only the user can tell."""

    async def main() -> None:
        blind = _uncalibrated(mirrored=True)
        async with _wizard(blind) as wizard:
            await wizard.turn_to(200, wrong_buttons=True)
            await wizard.calibration.save(UP)
            await wizard.turn_to(0, wrong_buttons=True)
            result = await wizard.calibration.save(DOWN)
            assert result is SaveResult.CHECK_DIRECTION
            _assert_calibrated(blind)
            # From now on, the blind knows its direction, and so do the buttons.
            await wizard.calibration.go_to(OPEN)
            wizard.calibration.turn_around()
            await wizard.turn_to(150)

    run(main())


def test_moved_by_cord() -> None:
    """The user has not seen the slats where they are now."""

    async def main() -> None:
        blind = SimulatedBlind(start=150)
        async with _wizard(blind, from_scratch=False) as wizard:
            calibration = wizard.calibration
            await calibration.go_to(UP)
            await wizard.turn_to(190)
            points = dict(blind.points)
            blind.turn(60)
            await asyncio.sleep(10)
            with pytest.raises(BlindMovedError):
                await calibration.save(UP)
            assert blind.points == points
            # Having looked again, the user may save it.
            assert await calibration.save(UP) is SaveResult.SAVED
            assert abs(blind.points[1] - 60) < 1

    run(main())


def test_idle() -> None:
    """A forgotten dialog must not keep the blind to itself."""

    async def main() -> None:
        blind = _uncalibrated(slats=200)
        async with _wizard(blind) as wizard:
            calibration = wizard.calibration
            await calibration.save(UP)
            await asyncio.sleep(IDLE_TIMEOUT - 1)
            wizard.assert_state(connected=True, cleared=True)
            await calibration.jog(up=False, large=True)
            await asyncio.sleep(IDLE_TIMEOUT - 1)
            wizard.assert_state(connected=True, cleared=True)
            await asyncio.sleep(2)
            wizard.assert_state(connected=False, cleared=True)
            assert not wizard.limiter.locked()
            assert blind.link is None
            assert len(wizard.released) == 1
            with pytest.raises(BlindConnectionError):
                await calibration.jog(up=False, large=True)
            # Other commands work meanwhile, as far as the blind does.
            with pytest.raises(BlindNotCalibratedError):
                await wizard.client.move(100)
            # What was saved is still there, so it must not be cleared again.
            await calibration.connect()
            await calibration.connect()
            await wizard.turn_to(0)
            assert await calibration.save(DOWN) is SaveResult.SAVED
            _assert_calibrated(blind)
            assert wizard.commands.count(0x64) == 1

    run(main())


@pytest.mark.parametrize("step", ["connect", "subscribe", "key"])
@pytest.mark.parametrize("cancel", [False, True])
def test_closing_while_connecting(step: str, cancel: bool) -> None:
    """The next one does not have to wait until the blind is found."""

    async def main() -> None:
        blind = SimulatedBlind(faults=[Fault(step, hang=True)])
        first = Wizard(blind)
        connecting = asyncio.create_task(first.calibration.connect())
        await asyncio.sleep(3)
        assert not connecting.done()
        assert first.client.held
        if cancel:
            connecting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await connecting
        first.calibration.close()
        # This one uses the same client, and starts before the other one is gone.
        second = Calibration(
            "Test blind",
            first.client,
            from_scratch=False,
            before_clearing=first.before_clearing,
            on_release=first.released.append,
        )
        async with asyncio.timeout(5):
            await second.connect()
        if not cancel:
            with pytest.raises(BlindConnectionError):
                await connecting
        assert first.client.held
        assert second.connected
        second.close()
        async with asyncio.timeout(10):
            await first.client.move(0)
        await first.client.close()
        await asyncio.sleep(1)
        assert blind.link is None
        assert not first.limiter.locked()

    run(main())


def test_commands_fail_at_once() -> None:
    """Carrying them out minutes later would surprise everyone."""

    async def main() -> None:
        blind = SimulatedBlind(start=100)
        wizard = Wizard(blind)
        client = wizard.client
        running = asyncio.create_task(client.move(150))
        waiting = asyncio.create_task(client.move(20))
        reading = asyncio.create_task(client.read())
        await asyncio.sleep(2)
        connecting = asyncio.create_task(wizard.calibration.connect())
        await asyncio.sleep(0.1)
        for operation in (client.move(0), client.read(), client.identify()):
            with pytest.raises(BlindBusyError):
                await operation
        with pytest.raises(BlindBusyError):
            async with client.paused():
                raise AssertionError("It is not paused")
        with pytest.raises(BlindBusyError):
            await client.hold()
        await connecting
        results = await asyncio.gather(
            running, waiting, reading, return_exceptions=True
        )
        assert BlindBusyError in map(type, results)
        moves = list(blind.moves)
        assert moves
        assert wizard.calibration.connected
        wizard.calibration.close()
        await asyncio.sleep(60)
        assert blind.moves == moves
        # After that, everything works again.
        assert (await client.move(0)).angle == 0
        await client.close()

    run(main())


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"flags": StatusFlag.LOW_VOLTAGE_LOCKOUT}, BlindLowVoltageError),
        ({CHAR_SENSORS: b"\x13" + SENSORS_CACHED[1:]}, BlindLowVoltageError),
        ({CHAR_VERSION: VERSION[:7] + b"\x02" + VERSION[8:]}, BlindUnsupportedError),
        ({"in_range": False}, BlindUnreachableError),
    ],
)
def test_blind_that_cannot_be_calibrated(
    change: dict[str, Any], error: type[Exception]
) -> None:
    """Nothing is changed, and the connection is given up."""

    async def main() -> None:
        blind = SimulatedBlind()
        blind.flags |= change.pop("flags", StatusFlag(0))
        blind.in_range = change.pop("in_range", True)
        blind.corrupt.update(change)
        wizard = Wizard(blind)
        with pytest.raises(error):
            await wizard.calibration.connect()
        assert wizard.commands == []
        assert not wizard.client.held
        await asyncio.sleep(1)
        assert blind.link is None
        assert not wizard.limiter.locked()
        await wizard.client.close()

    run(main())


def test_battery_gets_too_low_meanwhile() -> None:
    """The blind acknowledges everything, but does not move any more."""

    async def main() -> None:
        blind = SimulatedBlind(start=100)
        for number in range(3):
            blind.flags &= ~StatusFlag.LOW_VOLTAGE_LOCKOUT
            async with _wizard(blind, from_scratch=False) as wizard:
                blind.flags |= StatusFlag.LOW_VOLTAGE_LOCKOUT
                blind.report(
                    "00001402-1212-efde-1600-785feabcd123", blind.status_report()
                )
                calibration = wizard.calibration
                step = (
                    calibration.jog(up=True, large=True)
                    if number == 0
                    else calibration.go_to(UP)
                    if number == 1
                    else calibration.test(UP)
                )
                with pytest.raises(BlindLowVoltageError):
                    await step
                assert not calibration.connected
            assert blind.slats == 100

    run(main())


def test_blind_that_does_not_reach_a_position() -> None:
    """The user can try again or correct it, as the connection is fine."""

    async def main() -> None:
        blind = SimulatedBlind(start=100, stops_short=[-40])
        async with _wizard(blind, from_scratch=False) as wizard:
            with pytest.raises(BlindMoveError):
                await wizard.calibration.test(UP)
            await wizard.calibration.test(UP)
            assert blind.angle == 200

    run(main())


def test_something_in_the_way() -> None:
    """The motor must not push against it for longer than necessary."""

    async def main() -> None:
        blind = SimulatedBlind(start=100)
        async with _wizard(blind) as wizard:
            blind.motor_works = False
            blind.report("00001403-1212-efde-1600-785feabcd123", b"\x64", 0.35)
            await wizard.calibration.jog(up=True, large=True)
            assert wizard.commands == [0x62] * 3

    run(main())


def test_lost_replies() -> None:
    """The blind sends them only once. Repeating a command does no harm."""

    async def main(losses: int) -> None:
        blind = _uncalibrated(slats=200)
        report, left = blind.report, losses

        def lossy(char: str, data: bytes, delay: float = 0) -> None:
            nonlocal left
            if char == CHAR_CALIBRATION and data[0] == 0x61 and left:
                left -= 1
            else:
                report(char, data, delay)

        blind.report = lossy  # type: ignore[method-assign]
        async with _wizard(blind) as wizard:
            if losses == 1:
                assert await wizard.calibration.save(UP) is SaveResult.SAVED
                return
            with pytest.raises(BlindConnectionError, match="did not answer"):
                await wizard.calibration.save(UP)
            # The user goes on with the same position.
            await wizard.calibration.connect()
            assert await wizard.calibration.save(UP) is SaveResult.SAVED
            assert wizard.commands.count(0x64) == 1

    run(main(1))
    run(main(2))


def test_unexpected_error(caplog: pytest.LogCaptureFixture) -> None:
    """It is logged, and the connection is given up."""

    async def main() -> None:
        blind = SimulatedBlind()
        async with _wizard(blind) as wizard:
            blind.faults.append(Fault("calibrate", error=ZeroDivisionError("bug")))
            with pytest.raises(BlindUnexpectedError):
                await wizard.calibration.jog(up=True, large=True)
            assert not wizard.calibration.connected
            await wizard.calibration.connect()
            await wizard.calibration.jog(up=True, large=True)

    run(main())
    assert "ZeroDivisionError" in caplog.text


def _steps(wizard: Wizard) -> list[Coroutine[Any, Any, Any]]:
    calibration = wizard.calibration
    return [
        calibration.connect(),
        calibration.jog(up=True, large=False),
        calibration.save(UP),
        *(calibration.jog(up=False, large=True) for _ in range(5)),
        calibration.save(DOWN),
        calibration.go_to(OPEN),
        calibration.save(OPEN),
        calibration.test(DOWN),
    ]


@pytest.mark.parametrize("what", ["close", "client", "cancel", "link", "power"])
@pytest.mark.parametrize("part", range(4))
def test_interruption_at_any_moment(what: str, part: int) -> None:
    """The motor stops, nobody is locked out, and the user can go on or start over."""

    async def main(moment: float) -> bool:
        blind = SimulatedBlind(start=195)
        wizard = Wizard(blind)

        async def calibrate() -> None:
            steps = _steps(wizard)
            try:
                while steps:
                    await steps.pop(0)
            finally:
                for step in steps:
                    step.close()

        task = asyncio.create_task(calibrate())
        await asyncio.wait({task}, timeout=moment)
        finished = task.done()
        if what == "close":
            wizard.calibration.close()
        elif what == "client":
            await wizard.client.close()
        elif what == "cancel":
            task.cancel()
        elif what == "link":
            blind.drop(blind.link)
        else:
            blind.lose_power()
        await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()):
            assert isinstance(error, BlindConnectionError), error
        # Nobody may lose their calibration without having been warned.
        assert len(blind.points) == 3 or wizard.warnings
        assert not (0 < len(blind.points) < 3) or 1 in blind.points
        wizard.calibration.close()
        await wizard.client.close()
        await asyncio.sleep(1)
        assert blind.link is None
        assert not blind.is_moving or blind.speed == 22
        assert not wizard.limiter.locked()
        assert not wizard.client.held
        # Starting over always works.
        await asyncio.sleep(12)
        async with _wizard(blind) as again:
            await again.turn_to(200)
            assert await again.calibration.save(UP) is SaveResult.SAVED
            await again.turn_to(0)
            assert await again.calibration.save(DOWN) is SaveResult.SAVED
        _assert_calibrated(blind)
        return finished

    for number in itertools.count(part, 4):
        if run(main(number * 0.09)):
            break
    assert number > 200


def test_only_harmless_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """The simulated blind refuses all others, but a speed needs its own check."""
    assert _jog_command(100) == b"\x62\x01\x64"
    assert _jog_command(-100) == b"\x62\x01\x9c"
    for speed in (0, 101, -101, -128):
        with pytest.raises(ValueError, match="out of range"):
            _jog_command(speed)


def test_lost_connection_while_storing() -> None:
    """Whether it arrived does not matter, because the user confirms it again."""

    async def main(drop: bool) -> None:
        blind = SimulatedBlind(start=200)
        async with _wizard(blind) as wizard:
            error = BleakError("lost")
            for _ in range(3):
                fault = Fault("calibrate", drop=True, error=None if drop else error)
                blind.faults.append(fault)
                with pytest.raises(BlindConnectionError):
                    await wizard.calibration.save(UP)
                await wizard.calibration.connect()
            assert await wizard.calibration.save(UP) is SaveResult.SAVED
            assert blind.points == {1: 200}

    run(main(True))
    run(main(False))


def test_moved_by_cord_after_saving() -> None:
    """The slats are no longer where the first position was saved."""

    async def main() -> None:
        async with _wizard(_uncalibrated(slats=200)) as wizard:
            await wizard.calibration.save(UP)
            wizard.blind.turn(0)
            await asyncio.sleep(10)
            with pytest.raises(BlindMovedError):
                await wizard.calibration.save(DOWN)
            assert await wizard.calibration.save(DOWN) is SaveResult.SAVED
            _assert_calibrated(wizard.blind)

    run(main())


@pytest.mark.parametrize("moment", ["clear", "store"])
def test_moved_while_saving(moment: str) -> None:
    """The user has not seen the place that would be saved."""

    async def main() -> None:
        blind = SimulatedBlind(start=200)
        async with _wizard(blind) as wizard:
            calibration = wizard.calibration
            points = dict(blind.points)
            await calibration.jog(up=True, large=False)
            if moment == "clear":
                wizard.pause = 1
            saving = asyncio.create_task(calibration.save(UP))
            # Clearing takes 2 seconds, as the blind needs a pause after it.
            await asyncio.sleep(0.01 if moment == "clear" else 0.5)
            blind.turn(170, speed=1000)
            with pytest.raises(BlindMovedError):
                await saving
            assert blind.points == (points if moment == "clear" else {})
            await wizard.turn_to(200)
            assert await calibration.save(UP) is SaveResult.SAVED
            assert wizard.commands.count(0x64) == 1

    run(main())


@pytest.mark.parametrize("moved", [False, True])
def test_moved_after_the_connection_ended(moved: bool) -> None:
    """Without a connection, commands and the schedule can move the blind."""

    async def main() -> None:
        blind = SimulatedBlind(start=100)
        async with _wizard(blind) as wizard:
            calibration = wizard.calibration
            await calibration.jog(up=True, large=True)
            await asyncio.sleep(IDLE_TIMEOUT + 1)
            wizard.assert_state(connected=False, cleared=False)
            if moved:
                await wizard.client.move(20)
            await calibration.connect()
            if moved:
                with pytest.raises(BlindMovedError):
                    await calibration.save(UP)
            assert blind.points == {1: 200, 2: 100, 3: 0}
            assert await calibration.save(UP) is SaveResult.SAVED

    run(main())


def test_link_lost_right_after_clearing() -> None:
    """The last report of the blind is out of date then."""

    async def main() -> None:
        blind = SimulatedBlind(start=200)
        async with _wizard(blind) as wizard:
            blind.silent.add(CHAR_STATUS)
            with pytest.raises(BlindConnectionError):
                await wizard.calibration.save(UP)
            assert blind.points == {}
            assert StatusFlag.CALIBRATED not in wizard.released[-1].status
            assert StatusFlag.PAIRED in wizard.released[-1].status
            blind.silent.clear()
            await wizard.calibration.connect()
            assert await wizard.calibration.save(UP) is SaveResult.SAVED

    run(main())


def test_link_lost_right_after_storing() -> None:
    """The position is not stored again, and the user need not move the slats."""

    async def main() -> None:
        blind = _uncalibrated(slats=200)
        async with _wizard(blind) as wizard:
            calibration = wizard.calibration
            await calibration.save(UP)
            await wizard.turn_to(0)
            blind.silent.add(CHAR_STATUS)
            with pytest.raises(BlindConnectionError):
                await calibration.save(DOWN)
            _assert_calibrated(blind)
            blind.silent.clear()
            await calibration.connect()
            assert await calibration.save(DOWN) is SaveResult.SAVED
            assert wizard.commands.count(0x61) == 2

    run(main())


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("delay", [0.05, 0.15, 0.3, 0.45, 0.6])
@pytest.mark.parametrize("every", [1, 2, 3])
def test_slow_connection(large: bool, delay: float, every: int) -> None:
    """The motor stops in between, which is not the cord."""

    async def main() -> None:
        async with _wizard(_uncalibrated(slats=100)) as wizard:
            for _ in range(3):
                delays = [0 if n % every else delay for n in range(9 if large else 4)]
                wizard.blind.slow_writes = delays
                before = wizard.blind.slats
                await wizard.calibration.jog(up=True, large=large)
                assert wizard.blind.slats > before
                wizard.blind.slow_writes = []
                assert not wizard.blind.is_moving
                await asyncio.sleep(5)
                assert await wizard.calibration.save(UP) is SaveResult.SAVED

    run(main())


@pytest.mark.parametrize("notices", [False, True])
def test_ends_that_were_confused_before(notices: bool) -> None:
    """Correcting one of them would put both in the same place."""

    async def main() -> None:
        blind = SimulatedBlind(start=100)
        blind.store_calibration({1: 0, 2: 100, 3: 200})
        async with _wizard(blind, from_scratch=False) as wizard:
            calibration = wizard.calibration
            await calibration.go_to(UP)
            assert abs(blind.slats) < 2
            if notices:
                # The buttons turn the slats the wrong way.
                calibration.turn_around()
                calibration.start_over()
            else:
                await wizard.turn_to(206, wrong_buttons=True)
                assert await calibration.save(UP) is SaveResult.STARTED_OVER
            assert calibration.from_scratch
            await wizard.turn_to(200)
            assert await calibration.save(UP) is SaveResult.SAVED
            await wizard.turn_to(0)
            assert await calibration.save(DOWN) is SaveResult.SAVED
            _assert_calibrated(blind)

    run(main())


def test_nothing_to_correct() -> None:
    """Another dialog may have cleared the positions meanwhile."""

    async def main() -> None:
        async with _wizard(_uncalibrated(), from_scratch=False) as wizard:
            assert wizard.calibration.from_scratch

    run(main())


def test_battery_too_low_to_save() -> None:
    """The blind would lose its positions, and could not get new ones."""

    async def main() -> None:
        blind = SimulatedBlind(start=200)
        points = dict(blind.points)
        async with _wizard(blind) as wizard:
            blind.flags |= StatusFlag.LOW_VOLTAGE_LOCKOUT
            blind.report(CHAR_STATUS, blind.status_report())
            await asyncio.sleep(1)
            with pytest.raises(BlindLowVoltageError):
                await wizard.calibration.save(UP)
            assert blind.points == points

    run(main())
