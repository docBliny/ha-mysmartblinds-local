"""Tests for the cover."""

import asyncio
from collections.abc import Generator
import contextlib
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
from homeassistant.components.cover import DOMAIN as COVER_DOMAIN
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotSupported
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.mysmartblinds import coordinator
from custom_components.mysmartblinds.blind.client import (
    USER_POLICY,
    BlindClient,
    RetryPolicy,
)
from custom_components.mysmartblinds.blind.const import CHAR_ANGLE
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindConnectionError,
    BlindError,
    BlindLowVoltageError,
    BlindMoveError,
    BlindNotCalibratedError,
    BlindSupersededError,
    BlindUnexpectedError,
)
from custom_components.mysmartblinds.const import CLOSE_DOWN, CLOSE_UP
from custom_components.mysmartblinds.cover import angle_to_tilt

from .blind import simulator
from .blind.simulator import Fault, SimulatedBlind
from .helpers import (
    ADDRESS,
    ENTITY,
    broadcast,
    cover_state,
    make_entry,
    raw_packet,
    setup,
    state,
    tilt,
)


async def _call(
    hass: HomeAssistant, service: str, *, wait: bool = True, **data: Any
) -> None:
    await hass.services.async_call(
        COVER_DOMAIN, service, {"entity_id": ENTITY, **data}, blocking=True
    )
    if wait:
        await hass.async_block_till_done()


async def _hear(hass: HomeAssistant, angle: int) -> None:
    broadcast(hass, None, raw=raw_packet(angle))
    await hass.async_block_till_done()


def test_every_angle_has_a_tilt() -> None:
    """Every tilt is reachable, and what was asked for is what is shown."""
    tilts = [angle_to_tilt(angle) for angle in range(201)]
    assert tilts == sorted(tilts)
    assert set(tilts) == {0, *range(6, 96), 100}
    for requested in range(6, 95):
        # Blinds usually rest one step short.
        assert angle_to_tilt(requested * 2) == requested
        assert angle_to_tilt(requested * 2 - 1) == requested
    assert angle_to_tilt(4) == 0
    assert angle_to_tilt(196) == 100


async def test_registration(
    hass: HomeAssistant, client: AsyncMock, entity_registry: er.EntityRegistry
) -> None:
    """The cover is closed at both ends."""
    await setup(hass, make_entry())
    await _hear(hass, 99)
    entity = entity_registry.async_get(ENTITY)
    assert entity is not None
    assert entity.unique_id == ADDRESS
    cover = hass.states.get(ENTITY)
    assert cover is not None
    assert cover.attributes == {
        "current_tilt_position": 50,
        "is_closed": False,
        "open_tilt_position": 50,
        "closed_tilt_positions": [0, 100],
        "device_class": "blind",
        "friendly_name": "Kitchen",
        "supported_features": 176,
    }


@pytest.mark.parametrize(
    ("angle", "expected"),
    [(0, "closed"), (10, "closed"), (11, "open"), (189, "open"), (199, "closed")],
)
async def test_state(
    hass: HomeAssistant, client: AsyncMock, angle: int, expected: str
) -> None:
    """Both ends count as closed."""
    await setup(hass, make_entry())
    await _hear(hass, angle)
    assert cover_state(hass) == expected


@pytest.mark.parametrize(
    ("open_position", "direction", "service", "data", "angle"),
    [
        (50, CLOSE_DOWN, "open_cover_tilt", {}, 100),
        (30, CLOSE_DOWN, "open_cover_tilt", {}, 60),
        (50, CLOSE_DOWN, "close_cover_tilt", {}, 0),
        (50, CLOSE_UP, "close_cover_tilt", {}, 200),
        (50, CLOSE_DOWN, "set_cover_tilt_position", {"tilt_position": 0}, 0),
        (50, CLOSE_DOWN, "set_cover_tilt_position", {"tilt_position": 73}, 146),
        (50, CLOSE_DOWN, "set_cover_tilt_position", {"tilt_position": 100}, 200),
    ],
)
async def test_services(
    hass: HomeAssistant,
    client: AsyncMock,
    open_position: int,
    direction: str,
    service: str,
    data: dict[str, Any],
    angle: int,
) -> None:
    """The options decide what open and close mean."""
    await setup(hass, make_entry(open_position, direction))
    broadcast(hass, None)
    await _call(hass, service, **data)
    client.move.assert_awaited_once_with(angle, USER_POLICY)
    assert tilt(hass) == angle // 2


@pytest.mark.parametrize("service", ["open_cover", "close_cover", "toggle"])
async def test_the_blind_only_tilts(
    hass: HomeAssistant, client: AsyncMock, service: str
) -> None:
    """Actions for raising and lowering are refused and do not move the slats."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    with pytest.raises(ServiceNotSupported):
        await _call(hass, service)
    client.move.assert_not_awaited()


@pytest.mark.parametrize("angle", [0, 200])
async def test_toggle_opens_from_both_ends(
    hass: HomeAssistant, client: AsyncMock, angle: int
) -> None:
    """Toggling must not turn a closed blind over to its other side."""
    await setup(hass, make_entry())
    await _hear(hass, angle)
    await _call(hass, "toggle_cover_tilt")
    client.move.assert_awaited_once_with(100, USER_POLICY)
    await _call(hass, "toggle_cover_tilt")
    client.move.assert_awaited_with(0, USER_POLICY)


@pytest.mark.parametrize(
    ("start", "target", "expected"),
    [
        (None, 50, "opening"),
        (None, 0, "closing"),
        (0, 50, "opening"),
        (200, 50, "opening"),
        (99, 50, "opening"),
        (100, 50, "opening"),
        (50, 75, "opening"),
        (50, 100, "closing"),
        (150, 0, "closing"),
        (0, 100, "closing"),
    ],
)
async def test_direction(
    hass: HomeAssistant,
    client: AsyncMock,
    start: int | None,
    target: int,
    expected: str,
) -> None:
    """The slats open towards the middle, wherever they are."""
    await setup(hass, make_entry())
    broadcast(hass, None, raw=raw_packet(start) if start is not None else None)
    await hass.async_block_till_done()
    states = []

    async def move(angle: int, _policy: Any) -> Any:
        states.append((cover_state(hass), tilt(hass)))
        return state(angle)

    client.move.side_effect = move
    await _call(hass, "set_cover_tilt_position", tilt_position=target)
    assert states == [(expected, None if start is None else angle_to_tilt(start))]
    assert cover_state(hass) == ("closed" if target in (0, 100) else "open")


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (BlindConnectionError("no answer"), "Could not reach Kitchen: no answer"),
        (BlindAuthError("x"), "Kitchen no longer accepts its key"),
        (BlindLowVoltageError("x"), "The battery of Kitchen is too low"),
        (BlindNotCalibratedError("x"), "Kitchen cannot move until"),
        (BlindMoveError("stuck"), "Kitchen did not reach its position: stuck"),
        (BlindUnexpectedError("x"), "Something unexpected went wrong with Kitchen"),
    ],
)
async def test_failed_move(
    hass: HomeAssistant, client: AsyncMock, error: BlindError, message: str
) -> None:
    """The user learns why, the last position stays, and the next move works."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    working = client.move.side_effect
    client.move.side_effect = error
    with pytest.raises(HomeAssistantError) as raised:
        await _call(hass, "open_cover_tilt")
    assert str(raised.value).startswith(message)
    await hass.async_block_till_done()
    assert (cover_state(hass), tilt(hass)) == ("closed", 0)
    client.move.side_effect = working
    await _call(hass, "open_cover_tilt")
    assert (cover_state(hass), tilt(hass)) == ("open", 50)


async def test_move_that_stops_early(hass: HomeAssistant, client: AsyncMock) -> None:
    """The real position is shown, not the requested one."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    error = BlindMoveError("jammed")
    error.state = state(40)
    client.move.side_effect = error
    with pytest.raises(HomeAssistantError):
        await _call(hass, "open_cover_tilt")
    await hass.async_block_till_done()
    assert (cover_state(hass), tilt(hass)) == ("open", 20)


async def _record(hass: HomeAssistant) -> list[tuple[str, int | None]]:
    """Return a list that receives every state of the cover."""
    states: list[tuple[str, int | None]] = []

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        if (new := event.data["new_state"]) and new.entity_id == ENTITY:
            states.append((new.state, new.attributes.get("current_tilt_position")))

    hass.bus.async_listen(EVENT_STATE_CHANGED, changed)
    return states


@pytest.mark.parametrize(
    ("start", "open_position", "service", "data", "stop", "expected"),
    [
        (0, 50, "open_cover_tilt", {}, 100, [("opening", 0), ("open", 50)]),
        (0, 50, "open_cover_tilt", {}, 99, [("opening", 0), ("open", 50)]),
        (0, 60, "open_cover_tilt", {}, 119, [("opening", 0), ("open", 60)]),
        (100, 50, "open_cover_tilt", {}, 100, [("opening", 50), ("open", 50)]),
        (99, 30, "open_cover_tilt", {}, 60, [("opening", 50), ("open", 30)]),
        (99, 50, "close_cover_tilt", {}, 0, [("closing", 50), ("closed", 0)]),
        (
            0,
            50,
            "set_cover_tilt_position",
            {"tilt_position": 75},
            149,
            [("opening", 0), ("open", 75)],
        ),
        (
            99,
            50,
            "set_cover_tilt_position",
            {"tilt_position": 75},
            149,
            [("closing", 50), ("open", 75)],
        ),
    ],
)
async def test_state_history(
    hass: HomeAssistant,
    client: AsyncMock,
    start: int,
    open_position: int,
    service: str,
    data: dict[str, Any],
    stop: int,
    expected: list[tuple[str, int]],
) -> None:
    """A move never passes through a state that starts the wrong automation."""
    await setup(hass, make_entry(open_position))
    await _hear(hass, start)
    client.move.side_effect = lambda _angle, _policy: state(stop)
    states = await _record(hass)
    await _call(hass, service, **data)
    assert states == expected


@pytest.mark.parametrize(("start", "angles"), [(0, [100, 0]), (99, [0, 100])])
async def test_toggle_reverses_a_move(
    hass: HomeAssistant, client: AsyncMock, start: int, angles: list[int]
) -> None:
    """Pressing a button twice brings the blind back."""
    await setup(hass, make_entry())
    await _hear(hass, start)
    replaced = asyncio.Event()

    async def move(angle: int, _policy: Any) -> Any:
        if angle == angles[0]:
            await replaced.wait()
            raise BlindSupersededError("newer")
        return state(angle)

    client.move.side_effect = move
    first = hass.async_create_task(_call(hass, "toggle_cover_tilt", wait=False))
    await asyncio.sleep(0.01)
    await _call(hass, "toggle_cover_tilt", wait=False)
    replaced.set()
    await first
    await hass.async_block_till_done()
    assert [call.args[0] for call in client.move.call_args_list] == angles
    assert tilt(hass) == angles[1] // 2


async def test_replaced_move(hass: HomeAssistant, client: AsyncMock) -> None:
    """The cover shows the newer move, and the older one is not an error."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    replaced, finish = asyncio.Event(), asyncio.Event()

    async def move(angle: int, _policy: Any) -> Any:
        if angle == 100:
            await replaced.wait()
            raise BlindSupersededError("newer")
        await finish.wait()
        return state(angle)

    client.move.side_effect = move
    # Waiting for all tasks inside of a task would never end.
    first = hass.async_create_task(_call(hass, "open_cover_tilt", wait=False))
    await asyncio.sleep(0.01)
    assert cover_state(hass) == "opening"
    second = hass.async_create_task(_call(hass, "close_cover_tilt", wait=False))
    await asyncio.sleep(0.01)
    # The client gets the newer move at once, instead of after the older one.
    assert [call.args[0] for call in client.move.call_args_list] == [100, 0]
    replaced.set()
    await asyncio.sleep(0.01)
    assert cover_state(hass) == "closing"
    finish.set()
    await asyncio.gather(first, second)
    await hass.async_block_till_done()
    assert cover_state(hass) == "closed"


# With the real client and a simulated blind


@pytest.fixture
def blind(bluetooth: None) -> Generator[SimulatedBlind]:
    """Connect the integration to a simulated blind with a fast motor."""
    blind = SimulatedBlind()

    def create(name: str, key: bytes, _: Any, limiter: Any) -> BlindClient:
        return BlindClient(name, key, blind.get_device, limiter, blind.connect)

    with (
        patch("custom_components.mysmartblinds.coordinator.BlindClient", create),
        patch.object(simulator, "STEPS_PER_SECOND", 2000),
    ):
        yield blind
    blind.switch_off()


async def test_real_move(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """A move works from the service call down to the packets."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    await _call(hass, "open_cover_tilt")
    assert blind.moves == [100]
    assert (cover_state(hass), tilt(hass)) == ("open", 50)
    assert blind.link is None


async def test_real_recovery(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """After any fault, the next command works without a reload."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    for fault in (
        Fault("connect", RuntimeError("bug"), times=9),
        Fault("subscribe", OSError("adapter gone"), times=9),
        Fault("move", ValueError("bad data"), times=9),
    ):
        blind.faults = [fault]
        with pytest.raises(HomeAssistantError):
            await _call(hass, "open_cover_tilt")
        blind.faults = []
        await _call(hass, "open_cover_tilt")
        assert tilt(hass) == 50
        await _call(hass, "close_cover_tilt")
        assert tilt(hass) == 0


async def test_errors_do_not_reveal_the_address(
    hass: HomeAssistant, blind: SimulatedBlind, caplog: pytest.LogCaptureFixture
) -> None:
    """Users share error messages and logs, and libraries put addresses in them."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    caplog.clear()
    caplog.set_level(logging.INFO)
    for error in (BleakError, RuntimeError):
        text = f"{ADDRESS}: Failed to connect"
        blind.faults = [Fault("connect", error(text), times=9)]
        with pytest.raises(HomeAssistantError) as raised:
            await _call(hass, "open_cover_tilt")
        assert ADDRESS not in str(raised.value)
    for record in caplog.records:
        if record.name.startswith("custom_components"):
            assert ADDRESS not in record.getMessage()


@pytest.mark.parametrize("problem", ["error", "timeout"])
@pytest.mark.parametrize("wait", [True, False])
async def test_tracebacks_do_not_reveal_the_address(
    hass: HomeAssistant,
    blind: SimulatedBlind,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
    wait: bool,
) -> None:
    """If nobody waits for a command, Home Assistant logs its whole error."""
    path = f"/org/bluez/hci0/dev_{ADDRESS.replace(':', '_')}"

    async def connect(*_: Any) -> None:
        try:
            raise BleakError(f"device '{path}' not found")  # noqa: TRY301
        except BleakError as err:
            if problem == "timeout":
                await asyncio.sleep(5)
            raise BleakError(f"{ADDRESS}: Failed to connect") from err

    monkeypatch.setattr(blind, "connect", connect)
    monkeypatch.setattr(coordinator, "USER_POLICY", RetryPolicy(1, 60, 0, 0.2))
    await setup(hass, make_entry())
    await _hear(hass, 0)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    with contextlib.suppress(HomeAssistantError):
        await hass.services.async_call(
            COVER_DOMAIN, "open_cover_tilt", {"entity_id": ENTITY}, blocking=wait
        )
    await asyncio.sleep(0.3)
    await hass.async_block_till_done()
    formatter = logging.Formatter("%(message)s")
    logged = "\n".join(
        formatter.format(record)
        for record in caplog.records
        # It logs the data of entries itself, but only while debugging.
        if record.name != "homeassistant.config_entries"
    )
    assert "Could not" in logged or "too long" in logged or wait
    if problem == "error":
        assert "could not connect: (address): Failed to connect" in logged
    assert ADDRESS not in logged
    assert ADDRESS.replace(":", "_") not in logged


@pytest.mark.parametrize("step", ["subscribe", "disconnect"])
@pytest.mark.parametrize("wait", [True, False])
async def test_later_errors_do_not_reveal_the_address(
    hass: HomeAssistant,
    blind: SimulatedBlind,
    caplog: pytest.LogCaptureFixture,
    step: str,
    wait: bool,
) -> None:
    """Every call to a library can fail with one, in either notation."""
    # Unlike the other one, this address contains letters.
    address = "AA:BB:CC:DD:EE:0F"
    path = f"/org/bluez/hci0/dev_{address.replace(':', '_')}"
    error = BleakError(f"{address.lower()}: no {CHAR_ANGLE} at {path}")
    await setup(hass, make_entry())
    await _hear(hass, 0)
    blind.faults = [Fault(step, error, times=9)]
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    with contextlib.suppress(HomeAssistantError):
        await hass.services.async_call(
            COVER_DOMAIN, "open_cover_tilt", {"entity_id": ENTITY}, blocking=wait
        )
    masked = f"failed: (address): no {CHAR_ANGLE} at /org/bluez/hci0/dev_(address)"
    ending = "Traceback" if step == "subscribe" and not wait else masked
    formatter = logging.Formatter("%(message)s")
    logged = ""
    async with asyncio.timeout(10):
        while ending not in logged:
            await asyncio.sleep(0.05)
            logged = "\n".join(formatter.format(record) for record in caplog.records)
    assert masked in logged
    assert address.lower() not in logged.lower()
    assert address.replace(":", "_") not in logged


async def test_error_without_a_text(
    hass: HomeAssistant, blind: SimulatedBlind, caplog: pytest.LogCaptureFixture
) -> None:
    """The log names its type instead."""
    await setup(hass, make_entry())
    await _hear(hass, 0)
    caplog.set_level(logging.DEBUG)
    blind.faults = [Fault("connect", TimeoutError(), times=9)]
    with pytest.raises(HomeAssistantError):
        await _call(hass, "open_cover_tilt")
    assert "could not connect: TimeoutError" in caplog.text


async def test_unload_during_a_move(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The caller gets an error, and the blind can be set up again."""
    entry = make_entry()
    await setup(hass, entry)
    await _hear(hass, 0)
    blind.faults = [Fault("move", hang=True)]
    move = hass.async_create_task(_call(hass, "open_cover_tilt", wait=False))
    await asyncio.sleep(0.8)
    assert await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await move
    assert blind.link is None
    await _hear(hass, 0)
    await _call(hass, "open_cover_tilt")
    assert tilt(hass) == 50
