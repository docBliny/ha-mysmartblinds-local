"""Whatever goes wrong, the next operation must work without a restart."""

import asyncio
from collections.abc import Awaitable, Callable

from bleak.exc import BleakDBusError, BleakDeviceNotFoundError, BleakError
import pytest

from custom_components.mysmartblinds.blind.client import (
    BACKGROUND_POLICY,
    USER_POLICY,
    BlindClient,
)
from custom_components.mysmartblinds.blind.const import (
    CHAR_ACK,
    CHAR_ANGLE,
    CHAR_ENERGY,
    CHAR_LOCATION,
    CHAR_SCHEDULE,
    CHAR_SENSORS,
    CHAR_STATUS,
    CHAR_VERSION,
)
from custom_components.mysmartblinds.blind.exceptions import (
    BlindConnectionError,
    BlindError,
    BlindUnexpectedError,
)
from custom_components.mysmartblinds.blind.models import EnergyChange
from custom_components.mysmartblinds.blind.settings import Settings, SettingsRecord

from .simulator import (
    ENERGY,
    KEPT_SCHEDULE,
    SCHEDULE,
    Fault,
    Memory,
    SimulatedBlind,
    clock_update,
    make_client,
    run,
)

SETTING_STEPS = ["schedule", "energy", "location", "clock"]
ERRORS: list[Exception] = [
    BleakError("failed"),
    BleakDBusError("org.bluez.Error.Failed", ["Software caused connection abort"]),
    BleakDeviceNotFoundError("AA", "adapter unplugged"),
    TimeoutError(),
    EOFError(),
    BrokenPipeError(),
    ConnectionResetError(),
    AttributeError("'NoneType' object has no attribute 'call'"),
    KeyError("org.bluez.GattService1"),
    ValueError("a bug"),
    RuntimeError("a bug"),
    TypeError("a bug"),
]
STEPS = ["connect", "subscribe", "key", "read", "move", "disconnect", *SETTING_STEPS]
OPERATIONS: dict[str, Callable[[BlindClient], Awaitable[object]]] = {
    "move": lambda client: client.move(100),
    "read": lambda client: client.read(details=True),
    "poll": lambda client: client.read(BACKGROUND_POLICY),
    "clock": lambda client: client.read(
        settings=Memory(clock=clock_update(has_coordinates=False)).access
    ),
    "restore": lambda client: client.read(settings=_memory().access),
    "schedule": lambda client: client.write_schedule((), _memory().access),
    "energy": lambda client: client.change_energy(
        lambda: EnergyChange(enabled=True), _memory().access
    ),
}


def _memory() -> Memory:
    """Return a memory of settings that differ from what the blind has."""
    return Memory(
        Settings(
            schedule=SettingsRecord(ours=KEPT_SCHEDULE, replaced=(SCHEDULE[:4],)),
            energy=SettingsRecord(ours=ENERGY),
            clock_known=True,
        )
    )


async def assert_recovered(
    blind: SimulatedBlind, client: BlindClient, limiter: asyncio.Semaphore
) -> None:
    """Check that the next operations work and that nothing is left over."""
    blind.faults.clear()
    blind.corrupt.clear()
    state = await client.move(150)
    assert state.angle == blind.angle == 150
    assert (await client.read(BACKGROUND_POLICY)).angle == 150
    await asyncio.sleep(1)
    assert blind.link is None, "A connection was left open"
    assert limiter._value == 1, "The connection slot was not given back"  # noqa: SLF001


async def run_with_faults(
    operation: str, *faults: Fault
) -> tuple[SimulatedBlind, BlindError | None]:
    """Run an operation with faults, then check that the client recovered."""
    blind = SimulatedBlind(faults=list(faults))
    limiter = asyncio.Semaphore(1)
    client = make_client(blind, limiter)
    result = None
    try:
        await OPERATIONS[operation](client)
    except BlindError as err:
        result = err
    assert asyncio.get_running_loop().time() < USER_POLICY.total_timeout + 5
    await assert_recovered(blind, client, limiter)
    return blind, result


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("error", ERRORS, ids=lambda err: type(err).__name__)
@pytest.mark.parametrize("times", [1, 99])
def test_errors(operation: str, step: str, error: Exception, times: int) -> None:
    """Any error at any step, once or every time."""
    run(run_with_faults(operation, Fault(step, error=error, times=times)))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("times", [1, 99])
@pytest.mark.parametrize("kind", ["hang", "drop"])
def test_hangs_and_drops(operation: str, step: str, times: int, kind: str) -> None:
    """A call that never returns, or a link that goes down right after it."""
    fault = Fault(step, hang=kind == "hang", drop=kind == "drop", times=times)
    run(run_with_faults(operation, fault))


def test_bugs_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    """An unforeseen error fails one operation and leaves a traceback."""
    _, error = run(run_with_faults("move", Fault("move", error=ValueError("a bug"))))
    assert isinstance(error, BlindUnexpectedError)
    assert "Traceback" in caplog.text


def test_error_while_looking_up_the_device() -> None:
    """Even Home Assistant's own lookup may fail."""

    async def main() -> None:
        blind = SimulatedBlind()
        limiter = asyncio.Semaphore(1)
        client = make_client(blind, limiter)
        works = blind.get_device

        def fails() -> None:
            raise RuntimeError("Bluetooth is restarting")

        client._get_device = fails  # noqa: SLF001
        with pytest.raises(BlindUnexpectedError):
            await client.move(100)
        client._get_device = works  # noqa: SLF001
        await assert_recovered(blind, client, limiter)

    run(main())


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "char",
    [
        CHAR_ACK,
        CHAR_ANGLE,
        CHAR_STATUS,
        CHAR_SENSORS,
        CHAR_VERSION,
        CHAR_SCHEDULE,
        CHAR_ENERGY,
        CHAR_LOCATION,
    ],
)
@pytest.mark.parametrize("data", [b"", b"\x01", b"\xf0" * 20, b"\xff" * 72, bytes(72)])
def test_corrupt_data(operation: str, char: str, data: bytes) -> None:
    """Data that makes no sense never causes an unexpected error."""

    async def main() -> None:
        blind = SimulatedBlind(corrupt={char: data})
        limiter = asyncio.Semaphore(1)
        client = make_client(blind, limiter)
        result = await asyncio.gather(
            OPERATIONS[operation](client), return_exceptions=True
        )
        assert not isinstance(result[0], BlindUnexpectedError)
        assert all(move == 100 for move in blind.moves)
        assert len(blind.moves) <= 2
        await assert_recovered(blind, client, limiter)

    run(main())


@pytest.mark.parametrize("operation", OPERATIONS)
def test_cancellation_at_any_moment(operation: str) -> None:
    """A stopped script or automation leaves nothing behind."""

    async def main(delay: float) -> None:
        blind = SimulatedBlind()
        limiter = asyncio.Semaphore(1)
        client = make_client(blind, limiter)
        task = asyncio.ensure_future(OPERATIONS[operation](client))
        await asyncio.sleep(delay)
        task.cancel()
        await asyncio.wait({task})
        await assert_recovered(blind, client, limiter)

    for tick in range(60):
        run(main(tick * 0.11))


def test_cancelled_while_waiting() -> None:
    """Cancelling a queued operation does not disturb the running one."""

    async def main() -> None:
        blind = SimulatedBlind()
        limiter = asyncio.Semaphore(1)
        client = make_client(blind, limiter)
        running = asyncio.create_task(client.move(100))
        await asyncio.sleep(1)
        queued = asyncio.create_task(client.read())
        await asyncio.sleep(1)
        queued.cancel()
        assert (await running).angle == 100
        assert queued.cancelled()
        await assert_recovered(blind, client, limiter)

    run(main())


def test_one_failing_blind_does_not_block_others() -> None:
    """Blinds are independent as long as there is a free slot."""

    async def main() -> None:
        limiter = asyncio.Semaphore(2)
        broken = SimulatedBlind(faults=[Fault("connect", hang=True, times=99)])
        failing = asyncio.create_task(make_client(broken, limiter).move(100))
        await asyncio.sleep(1)
        assert (await make_client(SimulatedBlind(), limiter).move(100)).angle == 100
        assert asyncio.get_running_loop().time() < 10
        with pytest.raises(BlindError):
            await failing

    run(main())


# Unloading


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("disconnect", ["works", "fails", "hangs", "stubborn"])
def test_close_at_any_moment(operation: str, disconnect: str) -> None:
    """Closing always succeeds, or unloading would need a restart."""
    faults = {
        "works": [],
        "fails": [Fault("disconnect", error=RuntimeError("bug"))],
        "hangs": [Fault("disconnect", hang=True)],
        "stubborn": [Fault("disconnect", hang=True, stubborn=True)],
    }

    async def main(delay: float) -> None:
        blind = SimulatedBlind(faults=[Fault(**vars(f)) for f in faults[disconnect]])
        client = make_client(blind)
        task = asyncio.ensure_future(OPERATIONS[operation](client))
        await asyncio.sleep(delay)
        began = asyncio.get_running_loop().time()
        await client.close()
        assert asyncio.get_running_loop().time() - began <= 11
        assert blind.link is None
        assert task.done()
        assert not task.cancelled(), "Only the caller may cancel its own task"
        if error := task.exception():
            assert isinstance(error, BlindConnectionError)
        with pytest.raises(BlindConnectionError):
            await client.move(1)
        await client.close()
        if disconnect == "stubborn":
            await asyncio.sleep(2000)

    for tick in range(0, 60, 4):
        run(main(tick * 0.11))


def test_close_an_idle_client() -> None:
    """Closing without ever having connected does nothing."""
    run(make_client(SimulatedBlind()).close())
