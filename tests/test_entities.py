"""Tests for sensors, status sensors and buttons."""

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

import custom_components.mysmartblinds as integration
from custom_components.mysmartblinds.blind.client import USER_POLICY
from custom_components.mysmartblinds.blind.const import StatusFlag
from custom_components.mysmartblinds.blind.exceptions import (
    BlindLowVoltageError,
    BlindNotCalibratedError,
    BlindUnreachableError,
)

from .helpers import (
    ADDRESS,
    READY,
    bluetooth_device,
    broadcast,
    make_entry,
    raw_packet,
    setup,
    state,
)

# Entity, unique ID, whether it is enabled, category, and its first value.
ENTITIES = [
    ("cover.kitchen", "", True, None, "open"),
    ("sensor.kitchen_battery", "battery", True, "diagnostic", "59"),
    ("sensor.kitchen_window_temperature", "window_temperature", True, None, "21.6"),
    (
        "sensor.kitchen_battery_temperature",
        "battery_temperature",
        False,
        "diagnostic",
        "27.3",
    ),
    ("sensor.kitchen_battery_voltage", "battery_voltage", False, "diagnostic", "3.288"),
    (
        "sensor.kitchen_solar_panel_voltage",
        "solar_voltage",
        False,
        "diagnostic",
        "4.988",
    ),
    ("sensor.kitchen_light", "light", False, "diagnostic", "16"),
    ("sensor.kitchen_last_contact", "last_contact", True, "diagnostic", None),
    ("sensor.kitchen_signal_strength", "signal_strength", False, "diagnostic", None),
    ("binary_sensor.kitchen_charging", "charging", True, "diagnostic", "off"),
    (
        "binary_sensor.kitchen_energy_savings_active",
        "energy_savings_active",
        True,
        "diagnostic",
        "off",
    ),
    (
        "binary_sensor.kitchen_battery_too_low_to_move",
        "low_voltage_lockout",
        True,
        "diagnostic",
        "off",
    ),
    ("binary_sensor.kitchen_calibration", "calibration", True, "diagnostic", "off"),
    ("binary_sensor.kitchen_schedule_running", "schedule", True, "diagnostic", None),
    ("switch.kitchen_energy_savings", "energy_savings", True, "config", None),
    (
        "switch.kitchen_energy_savings_return_to_position",
        "energy_savings_resume",
        True,
        "config",
        None,
    ),
    (
        "number.kitchen_energy_savings_temperature",
        "energy_savings_temperature",
        True,
        "config",
        None,
    ),
    (
        "number.kitchen_energy_savings_position",
        "energy_savings_position",
        True,
        "config",
        None,
    ),
    ("button.kitchen_identify", "identify", True, "diagnostic", None),
    ("button.kitchen_refresh", "refresh", True, "diagnostic", None),
]


@pytest.fixture
async def entry(
    hass: HomeAssistant, client: AsyncMock, entity_registry_enabled_by_default: None
) -> MockConfigEntry:
    """Provide a blind with all of its entities."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None, raw=raw_packet(100))
    await hass.async_block_till_done()
    return entry


def _value(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()


async def test_entities(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """All of them have a name, a place and a value, and stay the same."""
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {entity.entity_id for entity in entities} == {e[0] for e in ENTITIES}
    device = bluetooth_device(hass, entry)
    await entry.runtime_data.async_check()
    await hass.async_block_till_done()
    for entity_id, key, _, category, value in ENTITIES:
        entity = registry.async_get(entity_id)
        assert entity is not None
        assert entity.unique_id == (f"{ADDRESS}-{key}" if key else ADDRESS)
        assert entity.device_id == device.id
        assert entity.entity_category == (category and EntityCategory(category))
        if value is not None:
            assert _value(hass, entity_id) == value


async def test_enabled_entities(hass: HomeAssistant, client: AsyncMock) -> None:
    """Details do not clutter the user interface."""
    entry = make_entry()
    await setup(hass, entry)
    registry = er.async_get(hass)
    enabled = {
        entity.entity_id: entity.disabled_by is None
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert enabled == {e[0]: e[2] for e in ENTITIES}


async def test_unknown_until_the_first_contact(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Broadcasts contain nothing but the angle."""
    for entity_id, *_ in ENTITIES[1:]:
        if "signal_strength" not in entity_id:
            assert _value(hass, entity_id) == STATE_UNKNOWN


async def test_silent_blind(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Only the time of the last contact still means something."""
    await entry.runtime_data.async_check()
    entry.runtime_data._async_on_silence(None)  # noqa: SLF001
    await hass.async_block_till_done()
    for entity_id, *_ in ENTITIES:
        if "last_contact" in entity_id:
            value = dt_util.parse_datetime(_value(hass, entity_id))
            assert value is not None
            assert dt_util.utcnow() - value < timedelta(minutes=1)
        else:
            assert _value(hass, entity_id) == STATE_UNAVAILABLE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (READY | StatusFlag.CHARGING_SOLAR, {"charging"}),
        (READY | StatusFlag.CHARGING_USB, {"charging"}),
        # Either of them alone does not mean that they hold the blind.
        (READY | StatusFlag.ENERGY_SAVINGS_MOVED, set()),
        (READY | StatusFlag.ENERGY_SAVINGS_ACTIVE, set()),
        (READY | StatusFlag.LOW_VOLTAGE_LOCKOUT, {"battery_too_low_to_move"}),
        ((READY | StatusFlag.CLOCK_VALID) & ~StatusFlag.CALIBRATED, {"calibration"}),
    ],
)
async def test_status(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: AsyncMock,
    status: StatusFlag,
    expected: set[str],
) -> None:
    """Each condition has its own entity."""
    client.move.side_effect = lambda angle, _policy: state(angle, status=status)
    await entry.runtime_data.async_move(0)
    await hass.async_block_till_done()
    active = {
        state.entity_id.removeprefix("binary_sensor.kitchen_")
        for state in hass.states.async_all("binary_sensor")
        if state.state == "on"
    }
    assert active == expected


@pytest.mark.parametrize(
    ("error", "status", "entity_id", "cover"),
    [
        (
            BlindLowVoltageError("x"),
            READY | StatusFlag.LOW_VOLTAGE_LOCKOUT,
            "binary_sensor.kitchen_battery_too_low_to_move",
            "open",
        ),
        # Without its positions, the angles of a blind mean nothing.
        (
            BlindNotCalibratedError("x"),
            (READY | StatusFlag.CLOCK_VALID) & ~StatusFlag.CALIBRATED,
            "binary_sensor.kitchen_calibration",
            STATE_UNKNOWN,
        ),
    ],
)
async def test_failed_move_explains_itself(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: AsyncMock,
    error: BlindLowVoltageError | BlindNotCalibratedError,
    status: StatusFlag,
    entity_id: str,
    cover: str,
) -> None:
    """The blind has just told why it does not move."""
    error.state = state(20, status=status)
    client.move.side_effect = error
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_move(0)
    await hass.async_block_till_done()
    assert _value(hass, entity_id) == "on"
    assert _value(hass, "cover.kitchen") == cover
    assert _value(hass, "sensor.kitchen_last_contact") != STATE_UNKNOWN


async def test_signal_strength(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """It follows the packets every few minutes, without connecting."""
    entity_id = "sensor.kitchen_signal_strength"
    path = "custom_components.mysmartblinds.sensor.async_last_service_info"
    with patch(path) as info:
        for rssi, expected in (
            (-60, "-60"),
            (-83, "-83"),
            (0, STATE_UNKNOWN),
            (-127, STATE_UNKNOWN),
        ):
            info.return_value.rssi = rssi
            freezer.tick(timedelta(minutes=5, seconds=1))
            broadcast(hass, None)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            assert _value(hass, entity_id) == expected
        assert info.call_args.kwargs == {"connectable": True}
        info.return_value = None
        freezer.tick(timedelta(minutes=5, seconds=1))
        broadcast(hass, None)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert _value(hass, entity_id) == STATE_UNKNOWN
    # Apart from the first regular check, which is due by now.
    assert client.read.call_count <= 1


# Buttons


async def test_refresh(
    hass: HomeAssistant, entry: MockConfigEntry, client: AsyncMock
) -> None:
    """It reads everything, with the patience of a user command."""
    await _press(hass, "button.kitchen_refresh")
    client.read.assert_awaited_once()
    assert client.read.call_args.args == (USER_POLICY,)
    assert _value(hass, "sensor.kitchen_battery") == "59"


async def test_identify(
    hass: HomeAssistant, entry: MockConfigEntry, client: AsyncMock
) -> None:
    """The blind beeps, and reports its state while connected."""
    await _press(hass, "button.kitchen_identify")
    client.identify.assert_awaited_once_with(USER_POLICY)
    assert _value(hass, "sensor.kitchen_battery") == "59"


@pytest.mark.parametrize("button", ["identify", "refresh"])
async def test_failed_button(
    hass: HomeAssistant, entry: MockConfigEntry, client: AsyncMock, button: str
) -> None:
    """The user learns why, and can try again."""
    client.identify.side_effect = client.read.side_effect = BlindUnreachableError("no")
    with pytest.raises(HomeAssistantError, match="Could not reach Kitchen"):
        await _press(hass, f"button.kitchen_{button}")
    assert entry.runtime_data.last_error == "BlindUnreachableError"


@pytest.mark.parametrize("works", [True, False])
async def test_updating_all_entities_connects_once(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    works: bool,
) -> None:
    """Otherwise, a missing blind would be tried for many minutes."""
    assert await async_setup_component(hass, "homeassistant", {})

    async def read(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(0)
        if works:
            return state()
        raise BlindUnreachableError("asleep")

    client.read.side_effect = read
    await hass.services.async_call(
        "homeassistant",
        "update_entity",
        {"entity_id": [entity[0] for entity in ENTITIES]},
        blocking=True,
    )
    client.read.assert_awaited_once()
    assert caplog.text.count("Could not reach Kitchen") == (not works)


async def test_stopped_script_does_not_stop_the_check(
    hass: HomeAssistant, entry: MockConfigEntry, client: AsyncMock
) -> None:
    """Others may be waiting for the same check."""
    proceed = asyncio.Event()

    async def read(*_: Any, **__: Any) -> Any:
        await proceed.wait()
        return state(20)

    client.read.side_effect = read
    first = hass.async_create_task(entry.runtime_data.async_check())
    second = hass.async_create_task(entry.runtime_data.async_check())
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    proceed.set()
    await second
    assert first.cancelled()
    client.read.assert_awaited_once()
    assert entry.runtime_data.data.angle == 20


# Texts


async def test_every_entity_has_a_name_and_an_icon(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Both come from a device class, or from our own files."""
    folder = Path(integration.__file__).parent
    names = json.loads((folder / "translations/en.json").read_text())["entity"]
    icons = json.loads((folder / "icons.json").read_text())["entity"]
    used: dict[str, set[str]] = {}
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        state = hass.states.get(entity.entity_id)
        assert state is not None
        if entity.domain == "cover":
            continue
        has_class = ATTR_DEVICE_CLASS in state.attributes
        key = entity.translation_key
        assert has_class or key in icons[entity.domain], entity.entity_id
        if key is None:
            assert has_class
        else:
            used.setdefault(entity.domain, set()).add(key)
    assert used == {domain: set(texts) for domain, texts in names.items()}
