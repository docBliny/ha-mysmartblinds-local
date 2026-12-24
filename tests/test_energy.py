"""Tests for the energy savings that a blind runs by itself."""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.mysmartblinds.blind.codecs import decode_energy
from custom_components.mysmartblinds.blind.const import (
    CHAR_ENERGY,
    CHAR_VERSION,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.models import EnergySettings
from custom_components.mysmartblinds.blind.settings import OldSettings
from custom_components.mysmartblinds.const import CHECK_INTERVAL, RESTART_DELAY

from .blind.simulator import (
    ENERGY,
    SCHEDULE,
    UNUSED_ENERGY,
    VERSION,
    Fault,
    SimulatedBlind,
)
from .helpers import broadcast, make_entry, setup, value

SWITCH = "switch.kitchen_energy_savings"
RESUME = "switch.kitchen_energy_savings_return_to_position"
TEMPERATURE = "number.kitchen_energy_savings_temperature"
POSITION = "number.kitchen_energy_savings_position"
ACTIVE = "binary_sensor.kitchen_energy_savings_active"


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    await hass.async_block_till_done()
    return entry


async def _switch(hass: HomeAssistant, entity_id: str, action: str = "turn_on") -> None:
    await hass.services.async_call(
        "switch", action, {"entity_id": entity_id}, blocking=True
    )


async def _set(hass: HomeAssistant, entity_id: str, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )


def _lost(step: str) -> Fault:
    return Fault(step, drop=True, error=BleakError("x"), times=99)


def _states(hass: HomeAssistant) -> list[str]:
    return [
        value(hass, entity_id) for entity_id in (SWITCH, RESUME, TEMPERATURE, POSITION)
    ]


def _running(blind: SimulatedBlind) -> EnergySettings:
    """Return what the motor controller goes by."""
    return decode_energy(blind.controller[CHAR_ENERGY])


def _writes(blind: SimulatedBlind) -> int:
    return [char for char, _ in blind.writes].count(CHAR_ENERGY)


async def test_energy_savings_from_the_app(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """They are shown after the first check, and left alone."""
    entry = await _setup(hass)
    assert _states(hass) == ["unknown"] * 4
    await entry.runtime_data.async_check()
    assert _states(hass) == ["on", "on", "32.0", "100"]
    assert _running(used_blind) == decode_energy(ENERGY)


async def test_simultaneous_changes_need_one_connection(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """A scene changes all of them, and each connection costs battery."""
    await _setup(hass)
    await asyncio.gather(
        _set(hass, TEMPERATURE, 28.5),
        _switch(hass, SWITCH),
        _set(hass, POSITION, 0),
        _switch(hass, RESUME, "turn_off"),
        _set(hass, TEMPERATURE, 29),
    )
    assert blind.connections == 1
    assert _states(hass) == ["on", "off", "29.0", "0"]
    assert blind.saves_energy
    energy = _running(blind)
    assert (energy.threshold, energy.energy_angle, energy.resume) == (29.0, 0, False)
    assert not blind.moves


async def test_change_during_another_one(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """It comes too late for that connection, but is not lost."""
    entry = await _setup(hass)
    first = hass.async_create_task(_set(hass, TEMPERATURE, 28))
    while not _writes(blind):
        await asyncio.sleep(0)
    assert entry.runtime_data.is_checking is False
    await asyncio.gather(_set(hass, POSITION, 0), _set(hass, TEMPERATURE, 30))
    await first
    energy = _running(blind)
    assert (energy.threshold, energy.energy_angle) == (30.0, 0)
    assert blind.connections <= 2


async def test_fahrenheit(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """Every whole degree can be set, and stays what it was."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _setup(hass)
    for degrees in (76, 77, 90, 91, 103, 104):
        await _set(hass, TEMPERATURE, degrees)
        assert round(float(_states(hass)[2])) == degrees
    assert _running(blind).threshold == 40.0


async def test_details_do_not_switch_them_on(
    hass: HomeAssistant, old_blind: SimulatedBlind
) -> None:
    """The old ones would start with a new temperature otherwise."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    # The blind has stored them as enabled, but does not follow them.
    assert _states(hass)[0] == "off"
    await _set(hass, TEMPERATURE, 25)
    assert not _running(old_blind).enabled
    entry.runtime_data.async_decide_old_settings(OldSettings.KEEP)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old_blind.runs_schedule
    assert not old_blind.saves_energy
    assert _states(hass) == ["off", "on", "25.0", "100"]


async def test_user_learns_that_they_are_off(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """The switch was on, and only the temperature was changed."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    assert _states(hass)[0] == "on"
    used_blind.lose_power()
    with pytest.raises(HomeAssistantError, match="energy savings are off now"):
        await _set(hass, TEMPERATURE, 25)
    assert not used_blind.saves_energy
    assert _states(hass) == ["off", "on", "25.0", "100"]
    # Now that is known, so there is nothing to complain about.
    await _set(hass, TEMPERATURE, 26)
    await _switch(hass, SWITCH)
    assert used_blind.saves_energy


@pytest.mark.parametrize("loses_power", [False, True])
async def test_old_copy_does_not_show_up(
    hass: HomeAssistant, used_blind: SimulatedBlind, loses_power: bool
) -> None:
    """The blind has it only until the end of the same check."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    await _switch(hass, SWITCH, "turn_off")
    used_blind.set_up(SCHEDULE, ENERGY)
    if loses_power:
        used_blind.reset_controller()
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    await entry.runtime_data.async_check()
    await hass.async_block_till_done()
    assert not used_blind.saves_energy
    assert SWITCH not in {event.data["entity_id"] for event in changes}


async def test_change_survives_a_reset(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The user need not do anything after charging an empty battery."""
    entry = await _setup(hass)
    await _switch(hass, SWITCH)
    await _set(hass, TEMPERATURE, 26)
    blind.lose_power()
    await entry.runtime_data.async_check()
    assert blind.saves_energy
    assert _running(blind).threshold == 26.0
    # Even if the app was faster, the weekly update brings them back.
    blind.lose_power()
    blind.flags |= StatusFlag.CLOCK_VALID
    await hass.config.async_update(latitude=52.4, longitude=4.9)
    await entry.runtime_data.async_check()
    assert blind.saves_energy


async def test_toggle_needs_the_state(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """Home Assistant would switch on what is on already."""
    await _setup(hass)
    await _switch(hass, SWITCH, "toggle")
    assert (used_blind.saves_energy, used_blind.connections) == (False, 2)
    await _switch(hass, SWITCH, "toggle")
    assert (used_blind.saves_energy, used_blind.connections) == (True, 3)


async def test_blind_without_energy_savings(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """That is only known once the version has been read."""
    used_blind.faults.append(_lost("read energy"))
    old = VERSION[:7] + b"\x01" + VERSION[8:]
    used_blind.corrupt[CHAR_VERSION] = old
    entry = await _setup(hass)
    with pytest.raises(HomeAssistantError, match="does not know"):
        await _switch(hass, SWITCH, "toggle")
    assert entry.runtime_data.data.version.protocol == 1
    assert entry.runtime_data.last_error is None
    assert entry.runtime_data.data.settings.energy.latest is None
    assert entry.runtime_data.data.settings.schedule.latest is not None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for entity_id in (SWITCH, RESUME, TEMPERATURE, POSITION):
        state = hass.states.get(entity_id)
        assert state is None or state.attributes.get("restored")


async def test_failed_change(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The next one starts afresh, without the values that failed."""
    entry = await _setup(hass)
    blind.in_range = False
    results = await asyncio.gather(
        _switch(hass, SWITCH), _set(hass, POSITION, 0), return_exceptions=True
    )
    assert [type(result) for result in results] == [HomeAssistantError] * 2
    assert "Could not reach Kitchen" in str(results[0])
    assert entry.runtime_data.unreachable_commands == 1
    blind.in_range = True
    await _set(hass, TEMPERATURE, 25)
    energy = _running(blind)
    assert (energy.enabled, energy.threshold, energy.energy_angle) == (False, 25, 200)


async def test_unconfirmed_change(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """It may have arrived. The next check makes sure of it."""
    entry = await _setup(hass)
    blind.faults.append(_lost("energy"))
    with pytest.raises(HomeAssistantError, match="did not confirm the change"):
        await _switch(hass, SWITCH)
    assert not blind.saves_energy
    assert _states(hass)[0] in ("off", "unknown")
    blind.faults.clear()
    # What the blind has says that it did not arrive, and the user knows that.
    await entry.runtime_data.async_check()
    assert not blind.saves_energy
    assert _states(hass)[0] == "off"
    assert entry.runtime_data.data.settings.energy.pending is None


async def test_question_comes_first(
    hass: HomeAssistant, old_blind: SimulatedBlind
) -> None:
    """Setting the clock would start the old schedule as well."""
    entry = await _setup(hass)
    with pytest.raises(HomeAssistantError, match="First decide"):
        await _switch(hass, SWITCH)
    assert not old_blind.runs_schedule
    assert not old_blind.saves_energy
    entry.runtime_data.async_decide_old_settings(OldSettings.CLEAR)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not old_blind.runs_schedule
    assert old_blind.saves_energy


async def test_home_without_a_time_zone(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """They are saved, but cannot run without a clock."""
    entry = await _setup(hass)
    await hass.config.async_update(latitude=0, longitude=0, time_zone="UTC")
    with pytest.raises(HomeAssistantError, match="does not know the right time"):
        await _switch(hass, SWITCH)
    assert _states(hass)[0] == "on"
    # Nothing is wrong with switching them off.
    await _switch(hass, SWITCH, "turn_off")
    with pytest.raises(HomeAssistantError, match="does not know the right time"):
        await _switch(hass, SWITCH)
    await hass.config.async_update(latitude=32.9, longitude=-117.2)
    await entry.runtime_data.async_check()
    assert blind.saves_energy


async def test_clock_that_cannot_be_set(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The change has arrived, and starts as soon as the clock does."""
    entry = await _setup(hass)
    blind.faults.append(_lost("clock"))
    with pytest.raises(HomeAssistantError, match="tries again later"):
        await _switch(hass, SWITCH)
    assert entry.runtime_data.update_interval == timedelta(minutes=30)
    blind.faults.clear()
    await entry.runtime_data.async_check()
    assert blind.saves_energy


async def test_stopped_script_does_not_stop_the_change(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Others may have joined it."""
    await _setup(hass)
    script = hass.async_create_task(_switch(hass, SWITCH))
    other = hass.async_create_task(_set(hass, TEMPERATURE, 26))
    while not blind.connections:
        await asyncio.sleep(0)
    script.cancel()
    await other
    assert blind.saves_energy
    assert _running(blind).threshold == 26.0


async def test_unloading_during_a_change(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """It fails, but neither hangs nor prevents loading again."""
    entry = await _setup(hass)
    blind.faults.append(Fault("energy", hang=True))
    changing = hass.async_create_task(_switch(hass, SWITCH))
    while not blind.link:
        await asyncio.sleep(0)
    for _ in range(30):
        await asyncio.sleep(0)
    assert await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await changing
    broadcast(hass, None)
    await hass.async_block_till_done()
    await _switch(hass, SWITCH)
    assert blind.saves_energy


@pytest.mark.parametrize(
    ("flags", "enabled", "expected"),
    [
        (StatusFlag.ENERGY_SAVINGS_MOVED | StatusFlag.ENERGY_SAVINGS_ACTIVE, 1, "on"),
        # The blind does not clear them when they are switched off.
        (StatusFlag.ENERGY_SAVINGS_MOVED | StatusFlag.ENERGY_SAVINGS_ACTIVE, 0, "off"),
        (StatusFlag.ENERGY_SAVINGS_MOVED, 1, "off"),
        (StatusFlag(0), 1, "off"),
    ],
)
async def test_active(
    hass: HomeAssistant,
    used_blind: SimulatedBlind,
    flags: StatusFlag,
    enabled: int,
    expected: str,
) -> None:
    """It tells why the blind has moved."""
    energy: Any = bytearray(ENERGY)
    energy[9] = energy[9] & ~1 | enabled
    used_blind.set_up(SCHEDULE, bytes(energy))
    used_blind.flags |= flags
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    assert value(hass, ACTIVE) == expected


@pytest.mark.parametrize(
    ("schedule", "clock", "expected"),
    [(SCHEDULE, True, "on"), (SCHEDULE[:4], True, "off"), (SCHEDULE, False, "off")],
)
async def test_running_schedule(
    hass: HomeAssistant,
    blind: SimulatedBlind,
    schedule: bytes,
    clock: bool,
    expected: str,
) -> None:
    """One that the user has to decide about does not run."""
    blind.set_up(schedule, UNUSED_ENERGY)
    if clock:
        blind.flags |= StatusFlag.CLOCK_VALID
    entry = await _setup(hass)
    entity_id = "binary_sensor.kitchen_schedule_running"
    assert value(hass, entity_id) == "unknown"
    await entry.runtime_data.async_check()
    assert value(hass, entity_id) == expected


@pytest.mark.parametrize("is_lost", [False, True])
async def test_calibration_right_after_a_restart(
    hass: HomeAssistant, used_blind: SimulatedBlind, is_lost: bool
) -> None:
    """The blind may only need a few seconds to load its positions."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    position = value(hass, "cover.kitchen")
    used_blind.reset_controller()
    used_blind.flags &= ~StatusFlag.CALIBRATED
    await coordinator.async_check()
    assert value(hass, "cover.kitchen") == position != "unknown"
    assert not _uncalibrated(hass)
    assert coordinator.update_interval == RESTART_DELAY
    # A second contact right after that proves nothing, although the clock runs again.
    await coordinator.async_check()
    assert used_blind.runs_schedule
    assert value(hass, "cover.kitchen") == position
    assert not _uncalibrated(hass)
    assert coordinator.update_interval == RESTART_DELAY
    if is_lost:
        used_blind.reset_controller()
    else:
        used_blind.flags |= StatusFlag.CALIBRATED
    with patch("custom_components.mysmartblinds.coordinator.RESTART_GRACE", 0):
        await coordinator.async_check()
    assert (value(hass, "cover.kitchen") == "unknown") is is_lost
    assert _uncalibrated(hass) is is_lost
    assert coordinator.update_interval is not None
    assert coordinator.update_interval > RESTART_DELAY
    assert coordinator.update_interval <= CHECK_INTERVAL * 1.2


async def test_reload_right_after_a_restart(
    hass: HomeAssistant, used_blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """The check that decides is not forgotten."""
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    used_blind.reset_controller()
    used_blind.flags &= ~StatusFlag.CALIBRATED
    await entry.runtime_data.async_check()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not _uncalibrated(hass)
    freezer.tick(timedelta(minutes=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _uncalibrated(hass)
    assert not entry.runtime_data.data.is_calibrated


async def test_restart_during_a_move(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """The uncertain position does not make the next check later."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    used_blind.reset_controller()
    used_blind.flags &= ~StatusFlag.CALIBRATED
    coordinator.client.has_unconfirmed_move = True
    with pytest.raises(HomeAssistantError):
        await coordinator.async_move(0)
    assert coordinator.client.has_unconfirmed_move
    assert coordinator.update_interval == RESTART_DELAY


def _uncalibrated(hass: HomeAssistant) -> bool:
    issues = ir.async_get(hass).issues.values()
    return any(i.active and i.translation_key == "not_calibrated" for i in issues)


async def test_limits_and_scale(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The blind counts positions from 0 to 200, and cannot use 10 degrees."""
    await _setup(hass)
    await _set(hass, POSITION, 60)
    assert _running(blind).energy_angle == 120
    assert _states(hass)[3] == "60"
    with pytest.raises(HomeAssistantError, match="10"):
        await _set(hass, TEMPERATURE, 10)
    assert _running(blind).threshold == 32


async def test_oldest_blind_with_energy_savings(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """Protocol 2 has them, which must not change after a restart."""
    used_blind.settings[CHAR_VERSION] = VERSION[:7] + b"\x02" + VERSION[8:]
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    await hass.config_entries.async_reload(entry.entry_id)
    broadcast(hass, None)
    await hass.async_block_till_done()
    assert _states(hass) == ["on", "on", "32.0", "100"]


@pytest.mark.parametrize(
    "flag", [StatusFlag.ENERGY_SAVINGS_ACTIVE, StatusFlag.ENERGY_SAVINGS_MOVED]
)
async def test_either_flag_proves_that_they_are_in_use(
    hass: HomeAssistant, used_blind: SimulatedBlind, flag: StatusFlag
) -> None:
    """So they come back by themselves after a loss of power."""
    entry = await _setup(hass)
    used_blind.flags |= flag
    await entry.runtime_data.async_check()
    used_blind.lose_power()
    await entry.runtime_data.async_check()
    assert used_blind.saves_energy
    assert not entry.runtime_data.data.settings.question
