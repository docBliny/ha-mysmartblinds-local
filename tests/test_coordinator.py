"""Tests for checks, broadcasts and recovery from errors."""

import asyncio
from dataclasses import replace
from datetime import timedelta
import logging
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.components.cover import DOMAIN as COVER_DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import STATE_OPEN, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.bluetooth import (
    patch_all_discovered_devices,
    patch_bluetooth_time,
)

from custom_components.mysmartblinds.blind.client import (
    BACKGROUND_POLICY,
    LOW_BATTERY_POLICY,
    USER_POLICY,
)
from custom_components.mysmartblinds.blind.const import StatusFlag
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindConnectionError,
    BlindError,
    BlindTimeoutError,
    BlindUnexpectedError,
    BlindUnreachableError,
)
from custom_components.mysmartblinds.const import DOMAIN
from custom_components.mysmartblinds.coordinator import BlindCoordinator
from custom_components.mysmartblinds.models import BlindData

from .helpers import (
    ENTITY,
    OTHER_ADDRESS,
    READY,
    VERSION,
    bluetooth_device,
    broadcast,
    cover_state,
    make_entry,
    now,
    raw_packet,
    setup,
    state,
    tilt,
)

ERRORS = [
    BlindUnreachableError("out of range"),
    BlindTimeoutError("too slow"),
    BlindAuthError("rejected"),
    BlindUnexpectedError("strange"),
    RuntimeError("a bug"),
]


async def _pass_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, time: timedelta
) -> None:
    freezer.tick(time)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    # Blinds broadcast all the time, except while connected.
    broadcast(hass, None)
    await hass.async_block_till_done()


async def _setup_checked(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, client: AsyncMock
) -> MockConfigEntry:
    """Set up a blind and wait for its first check."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert client.read.call_count == 1
    client.read.reset_mock()
    return entry


# When to connect


async def test_first_check_waits_after_startup(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Blinds are not all contacted at once, right when everything starts."""
    await setup(hass, make_entry())
    await _pass_time(hass, freezer, timedelta(minutes=4))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(minutes=27))
    client.read.assert_awaited_once_with(BACKGROUND_POLICY, details=True, settings=ANY)


@pytest.mark.parametrize(
    ("age", "earliest", "latest"),
    [(1, 4.9, 5.1), (5.9, 0.08, 0.51), (100, 0.08, 0.51), (-100, 5.9, 6.1)],
)
async def test_checks_count_from_the_last_contact(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    age: float,
    earliest: float,
    latest: float,
) -> None:
    """Restarting often must neither add checks nor postpone them."""
    entry = make_entry()
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "data": BlindData(
            angle=0,
            status=7,
            last_contact=dt_util.utcnow() - timedelta(hours=age),
        ).as_dict(),
    }
    await setup(hass, entry)
    await _pass_time(hass, freezer, timedelta(hours=earliest))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(hours=latest - earliest))
    client.read.assert_awaited_once()


async def test_four_checks_a_day(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Broadcasts neither add checks nor postpone them."""
    await _setup_checked(hass, freezer, client)
    for hour in range(24):
        broadcast(hass, None, raw=raw_packet(hour))
        await _pass_time(hass, freezer, timedelta(hours=1, seconds=5))
    assert client.read.call_count == 4
    client.read.assert_awaited_with(BACKGROUND_POLICY, details=False, settings=ANY)


async def test_commands_replace_the_next_check(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Every connection brings the full state, so another one can wait."""
    entry = await _setup_checked(hass, freezer, client)
    await _pass_time(hass, freezer, timedelta(hours=5))
    await entry.runtime_data.async_move(0)
    await _pass_time(hass, freezer, timedelta(hours=5))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(hours=1, minutes=1))
    client.read.assert_awaited_once()


@pytest.mark.parametrize(
    "weak",
    [state(battery=15), state(status=READY | StatusFlag.LOW_VOLTAGE_LOCKOUT)],
)
async def test_weak_battery_is_spared(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory, weak: Any
) -> None:
    """It is checked once a day, and with fewer attempts."""
    client.read.side_effect = lambda _policy, *, details=False, settings=None: weak
    entry = await _setup_checked(hass, freezer, client)
    await _pass_time(hass, freezer, timedelta(hours=23))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(hours=1, minutes=1))
    client.read.assert_awaited_once()
    await entry.runtime_data.async_move(0)
    client.move.assert_awaited_once_with(0, LOW_BATTERY_POLICY)
    # That move reported a charged battery.
    await entry.runtime_data.async_move(0)
    client.move.assert_awaited_with(0, USER_POLICY)


# Recovery


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: type(error).__name__)
async def test_failed_checks_continue_and_recover(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """No error stops the checks or disables the cover, and logs stay short."""
    entry = await _setup_checked(hass, freezer, client)
    working = client.read.side_effect
    client.read.side_effect = error
    caplog.clear()
    caplog.set_level(logging.INFO)
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))
    assert client.read.call_count == 1
    retries: tuple[float, ...] = (6, 6)
    if isinstance(error, BlindAuthError):
        # Someone has to do something first.
        retries = (24, 24)
    elif isinstance(error, BlindError):
        retries = (0.5, 1, 2, 4, 6, 6)
    for number, hours in enumerate(retries, start=2):
        await _pass_time(hass, freezer, timedelta(hours=hours, seconds=-60))
        assert client.read.call_count == number - 1
        await _pass_time(hass, freezer, timedelta(seconds=65))
        assert client.read.call_count == number
        assert cover_state(hass) == STATE_OPEN
        assert tilt(hass) == 50
    failures = [r for r in caplog.records if "coordinator" in r.name and r.levelno > 20]
    if isinstance(error, BlindError):
        assert len(failures) <= 1
    is_rejected = isinstance(error, BlindAuthError)
    requests = list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    assert len(requests) == is_rejected
    assert entry.runtime_data.data.key_rejected is is_rejected
    await entry.runtime_data.async_move(0)
    assert tilt(hass) == 0

    client.read.side_effect = working
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))
    assert tilt(hass) == 50
    client.read.reset_mock()
    client.read.side_effect = BlindTimeoutError("again")
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))
    # The delays start from the beginning.
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert client.read.call_count == 2


async def test_weak_battery_is_spared_after_failures(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Retrying soon would empty it completely."""
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=5
    )
    await _setup_checked(hass, freezer, client)
    client.read.side_effect = BlindUnreachableError("gone")
    await _pass_time(hass, freezer, timedelta(hours=24, seconds=5))
    assert client.read.call_count == 1
    await _pass_time(hass, freezer, timedelta(hours=23))
    assert client.read.call_count == 1
    await _pass_time(hass, freezer, timedelta(hours=1, minutes=1))
    assert client.read.call_count == 2


@pytest.mark.parametrize(
    ("battery", "error", "checks"),
    [
        (5, BlindUnreachableError("asleep"), 3),
        (59, BlindAuthError("x"), 3),
        # This one gets another chance soon after a restart.
        (59, BlindUnreachableError("asleep"), None),
    ],
)
async def test_restarts_do_not_repeat_failed_checks(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    battery: int,
    error: BlindError,
    checks: int | None,
) -> None:
    """Someone who changes options all day must not empty a weak battery."""
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=battery
    )
    entry = await _setup_checked(hass, freezer, client)
    client.read.side_effect = error
    for _ in range(24):
        await _pass_time(hass, freezer, timedelta(hours=1))
    client.read.reset_mock()
    for _ in range(3 * 24):
        await _pass_time(hass, freezer, timedelta(hours=1))
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    if checks is None:
        assert client.read.call_count > 10
    else:
        assert client.read.call_count == checks


async def test_success_ends_the_wait_after_a_failure(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A later restart counts from the last contact again."""
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=5
    )
    working = client.read.side_effect
    entry = await _setup_checked(hass, freezer, client)
    client.read.side_effect = BlindUnreachableError("asleep")
    await _pass_time(hass, freezer, timedelta(hours=24, seconds=5))
    client.read.side_effect = working
    await _pass_time(hass, freezer, timedelta(hours=24, seconds=5))
    assert client.read.call_count == 2
    await _pass_time(hass, freezer, timedelta(hours=1))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _pass_time(hass, freezer, timedelta(hours=22))
    assert client.read.call_count == 2


@pytest.mark.parametrize(
    "error", [BlindUnreachableError("asleep"), BlindAuthError("x")]
)
async def test_failure_is_saved(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    error: BlindError,
) -> None:
    """A power cut must not lose it."""
    entry = await _setup_checked(hass, freezer, client)
    # Saves what is known so far.
    await _pass_time(hass, freezer, timedelta(seconds=31))
    client.read.side_effect = error
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))
    assert client.read.call_count == 1
    await _pass_time(hass, freezer, timedelta(seconds=31))
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert stored["failed_at"] is not None
    assert stored["key_rejected"] is isinstance(error, BlindAuthError)


async def test_rejected_key_without_any_contact(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """The wait counts from the rejection, if there is nothing else."""
    entry = make_entry()
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "data": BlindData(
            failed_at=dt_util.utcnow() - timedelta(hours=1), key_rejected=True
        ).as_dict(),
    }
    await setup(hass, entry)
    await _pass_time(hass, freezer, timedelta(hours=22))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(hours=1, minutes=1))
    client.read.assert_awaited_once()


async def test_check_that_is_cut_short_has_not_failed(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Changing an option during the daily check must not cost another day."""
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=5
    )
    working = client.read.side_effect
    entry = await _setup_checked(hass, freezer, client)
    closed = asyncio.Event()

    async def read(*_: Any, **__: Any) -> Any:
        await closed.wait()
        raise BlindConnectionError("The client was closed")

    async def close() -> None:
        closed.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    client.read.side_effect = read
    client.close.side_effect = close
    freezer.tick(timedelta(hours=24, seconds=5))
    async_fire_time_changed(hass)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    client.read.assert_called_once()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data.failed_at is None
    client.read.side_effect = working
    await _pass_time(hass, freezer, timedelta(minutes=31))
    assert client.read.call_count == 2


async def test_error_in_packet_handling(hass: HomeAssistant, client: AsyncMock) -> None:
    """One bad packet does not stop the next one."""
    await setup(hass, make_entry())
    with patch(
        "custom_components.mysmartblinds.blind.broadcast.decode_advertisement",
        side_effect=RuntimeError,
    ):
        broadcast(hass, None, raw=raw_packet(0))
    broadcast(hass, None, raw=raw_packet(200))
    await hass.async_block_till_done()
    assert tilt(hass) == 100


async def test_silence_during_repeated_failures(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Home Assistant reports only the first failure to entities."""
    entry = await _setup_checked(hass, freezer, client)
    client.read.side_effect = BlindUnreachableError("gone")
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))

    async def read(_policy: Any, *, details: bool, settings: Any = None) -> Any:
        entry.runtime_data._async_on_silence(None)  # noqa: SLF001
        raise BlindUnreachableError("gone")

    client.read.side_effect = read
    freezer.tick(timedelta(minutes=31))
    # Otherwise, Home Assistant would notice the silence by itself.
    broadcast(hass, None)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cover_state(hass) == STATE_UNAVAILABLE


@pytest.mark.parametrize(
    ("unconfirmed", "battery", "hours"),
    [(True, 59, 0.5), (False, 59, 6), (True, 5, 24)],
)
async def test_unconfirmed_move_is_checked_soon(
    hass: HomeAssistant,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    unconfirmed: bool,
    battery: int,
    hours: float,
) -> None:
    """Until a connection ends, such a blind may broadcast a wrong angle."""
    client.read.side_effect = lambda _policy, *, details=False, settings=None: state(
        battery=battery
    )
    entry = await _setup_checked(hass, freezer, client)
    client.has_unconfirmed_move = unconfirmed
    client.move.side_effect = BlindTimeoutError("lost")
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_move(0)
    await _pass_time(hass, freezer, timedelta(hours=hours, minutes=-1))
    client.read.assert_not_called()
    await _pass_time(hass, freezer, timedelta(minutes=2))
    client.read.assert_awaited_once()


async def test_rejected_key_is_checked_once_a_day(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A check could not find out either where the blind stopped."""
    entry = await _setup_checked(hass, freezer, client)
    client.has_unconfirmed_move = True
    client.read.side_effect = client.move.side_effect = BlindAuthError("x")
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))
    client.read.reset_mock()
    for _ in range(23):
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_move(0)
        await _pass_time(hass, freezer, timedelta(hours=1))
    client.read.assert_not_called()


async def test_failing_moves_do_not_prevent_checks(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """An automation may repeat a move that fails for hours."""
    entry = await _setup_checked(hass, freezer, client)
    client.has_unconfirmed_move = True
    client.move.side_effect = BlindTimeoutError("lost")
    for _ in range(6):
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_move(0)
        await _pass_time(hass, freezer, timedelta(minutes=20))
    assert client.read.call_count >= 2


async def test_cancelled_move_is_checked_soon(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A script that is stopped during a move leaves the same uncertainty."""
    entry = await _setup_checked(hass, freezer, client)

    async def move(_angle: int, _policy: Any) -> Any:
        client.has_unconfirmed_move = True
        await asyncio.sleep(1000)

    client.move.side_effect = move
    task = hass.async_create_task(entry.runtime_data.async_move(0))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _pass_time(hass, freezer, timedelta(minutes=31))
    client.read.assert_awaited_once()


async def test_missing_values_keep_the_last_ones(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A value that could not be read is not a new value."""
    entry = await _setup_checked(hass, freezer, client)
    before = entry.runtime_data.data
    client.read.side_effect = lambda _policy, *, details=False, settings=None: replace(
        state(angle=None), sensors=None
    )
    await _pass_time(hass, freezer, timedelta(hours=6, seconds=5))
    data = entry.runtime_data.data
    assert (data.angle, data.sensors) == (before.angle, before.sensors)
    assert data.last_contact > before.last_contact


# Broadcasts


async def test_cord_moves_appear_without_connecting(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """Broadcasts are how the state stays correct between checks."""
    await setup(hass, make_entry())
    for angle, expected in ((99, 50), (0, 0), (199, 100), (150, 75)):
        broadcast(hass, None, raw=raw_packet(angle))
        await hass.async_block_till_done()
        assert tilt(hass) == expected
        # This one still contains an old angle, but only from merging.
        broadcast(hass, 20, raw=raw_packet(None))
        await hass.async_block_till_done()
        assert tilt(hass) == expected
    client.read.assert_not_called()


async def test_position_of_another_blind_is_ignored(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """A scanner may attribute the scan response of one blind to another."""
    await setup(hass, make_entry())
    broadcast(hass, None, raw=raw_packet(99))
    broadcast(hass, 0, raw=raw_packet(0, OTHER_ADDRESS), data_of=OTHER_ADDRESS)
    await hass.async_block_till_done()
    assert tilt(hass) == 50
    broadcast(hass, None, raw=raw_packet(199))
    await hass.async_block_till_done()
    assert tilt(hass) == 100


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(BluetoothScanningMode.ACTIVE, 0), (BluetoothScanningMode.PASSIVE, None)],
)
async def test_adapter_without_raw_packets(
    hass: HomeAssistant,
    client: AsyncMock,
    mode: BluetoothScanningMode,
    expected: int | None,
) -> None:
    """Here, only an active scan proves that the angle is current."""
    await setup(hass, make_entry())
    start = now()
    with patch(
        "custom_components.mysmartblinds.coordinator.bluetooth.async_scanner_by_source"
    ) as scanner:
        scanner.return_value.current_mode = mode
        for second in range(5):
            broadcast(hass, 0, at=start + second)
        await hass.async_block_till_done()
        assert tilt(hass) is None
        broadcast(hass, 0, at=start + 5)
    await hass.async_block_till_done()
    assert tilt(hass) == expected


@pytest.mark.parametrize(
    "mode", [BluetoothScanningMode.ACTIVE, BluetoothScanningMode.PASSIVE]
)
@pytest.mark.parametrize("leftover", [0, 150])
async def test_leftovers_after_a_move(
    hass: HomeAssistant, client: AsyncMock, mode: BluetoothScanningMode, leftover: int
) -> None:
    """An adapter merges an angle from before the move into packets after it."""
    entry = make_entry()
    await setup(hass, entry)
    start = now()
    with patch(
        "custom_components.mysmartblinds.coordinator.bluetooth.async_scanner_by_source"
    ) as scanner:
        scanner.return_value.current_mode = mode
        for second in range(7):
            broadcast(hass, 0, at=start + second)

        async def move(angle: int, _policy: Any) -> Any:
            broadcast(hass, leftover, at=start + 7)
            return state(angle)

        client.move.side_effect = move
        await entry.runtime_data.async_move(100)
        for second in range(8, 20):
            broadcast(hass, leftover, at=start + second)
        await hass.async_block_till_done()
        assert tilt(hass) == 50
        # A real change still counts.
        broadcast(hass, 200, at=start + 20)
        await hass.async_block_till_done()
        assert tilt(hass) == 100


async def test_unknown_scanner(hass: HomeAssistant, client: AsyncMock) -> None:
    """A scanner that was just removed proves nothing."""
    await setup(hass, make_entry())
    for second in range(8):
        broadcast(hass, 0, at=now() + second)
    await hass.async_block_till_done()
    assert tilt(hass) is None


async def test_packets_during_a_connection_do_not_count(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """They are from before the move, but may arrive later."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(0))
    finish = asyncio.Event()

    async def move(angle: int, _policy: Any) -> Any:
        await finish.wait()
        return state(angle)

    client.move.side_effect = move
    task = hass.async_create_task(entry.runtime_data.async_move(100))
    await asyncio.sleep(0)
    broadcast(hass, None, raw=raw_packet(30))
    assert tilt(hass) == 0
    finish.set()
    await task
    await hass.async_block_till_done()
    assert tilt(hass) == 50


async def test_silence(hass: HomeAssistant, client: AsyncMock) -> None:
    """A silent blind is unavailable, unless a connection silences it."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(100))
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    states: list[str] = []

    async def move(angle: int, _policy: Any) -> Any:
        coordinator._async_on_silence(None)  # noqa: SLF001
        await hass.async_block_till_done()
        states.append(cover_state(hass))
        return state(angle)

    client.move.side_effect = move
    await coordinator.async_move(0)
    assert states == ["closing"]
    await hass.async_block_till_done()
    assert cover_state(hass) == STATE_UNAVAILABLE
    broadcast(hass, None)
    await hass.async_block_till_done()
    assert cover_state(hass) == "closed"


async def test_blind_that_disappears(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Home Assistant notices this, and the cover follows."""
    await setup(hass, make_entry())
    broadcast(hass, None, raw=raw_packet(100))
    await hass.async_block_till_done()
    assert cover_state(hass) == STATE_OPEN
    with (
        patch_bluetooth_time(now() + 3600),
        # It answers only once, which is meant for Home Assistant.
        patch_all_discovered_devices([]),
        patch.object(BlindCoordinator, "_passive_scanners", return_value=None),
    ):
        freezer.tick(timedelta(minutes=6))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert cover_state(hass) == STATE_UNAVAILABLE


# Asking for an update


async def _update_entity(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": ENTITY}, blocking=True
    )
    await hass.async_block_till_done()


async def test_manual_update(hass: HomeAssistant, client: AsyncMock) -> None:
    """Updating an entity is the way to check a blind right now."""
    await setup(hass, make_entry())
    broadcast(hass, None)
    await _update_entity(hass)
    client.read.assert_awaited_once_with(USER_POLICY, details=True, settings=ANY)
    assert tilt(hass) == 50
    await _update_entity(hass)
    client.read.assert_awaited_with(USER_POLICY, details=False, settings=ANY)


async def test_manual_update_fails(
    hass: HomeAssistant, client: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The user can read why, without a traceback."""
    await setup(hass, make_entry())
    broadcast(hass, None, raw=raw_packet(0))
    client.read.side_effect = BlindUnreachableError("The blind is out of range.")
    await _update_entity(hass)
    assert "Could not reach Kitchen: The blind is out of range" in caplog.text
    assert "Traceback" not in caplog.text
    assert cover_state(hass) == "closed"


async def test_disabled_entity_is_not_updated(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """Disabled entities never connect."""
    await setup(hass, make_entry())
    entity = hass.data[COVER_DOMAIN].get_entity(ENTITY)
    assert entity is not None
    with patch.object(type(entity), "enabled", False):
        await entity.async_update()
    client.read.assert_not_called()


async def test_version_reaches_the_device(
    hass: HomeAssistant, client: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """It is only known after the first connection."""

    entry = await _setup_checked(hass, freezer, client)
    device = bluetooth_device(hass, entry)
    assert device.sw_version == VERSION.motor_firmware
