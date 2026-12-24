"""Tests for the actions that read and replace the schedule of a blind."""

import asyncio
from datetime import datetime, time, timedelta
from pathlib import Path
import re
from typing import Any
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
)
from homeassistant.helpers.script import Script
from homeassistant.util.yaml import parse_yaml
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.mysmartblinds.blind.const import CHAR_SCHEDULE, StatusFlag
from custom_components.mysmartblinds.blind.exceptions import BlindUnreachableError
from custom_components.mysmartblinds.blind.models import ScheduleEvent, Weekday
from custom_components.mysmartblinds.blind.schedule import (
    decode_schedule,
    encode_schedule,
)
from custom_components.mysmartblinds.const import CONF_KEY, DOMAIN

from .blind.simulator import (
    KEPT_SCHEDULE,
    LOCAL_TIME,
    SCHEDULE,
    UNUSED_ENERGY,
    Fault,
    SimulatedBlind,
)
from .helpers import (
    ENTITY,
    KEY,
    OTHER_ADDRESS,
    bluetooth_device,
    broadcast,
    make_entry,
    make_mock_client,
    setup,
    state,
    value,
)

WORKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday"]
WEEK = [*WORKDAYS, "saturday", "sunday"]
SIMPLE = {"time": "17:00", "tilt_position": 0}


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    return entry


async def _set(
    hass: HomeAssistant,
    events: list[dict[str, Any]],
    target: dict[str, Any] | None = None,
    **kwargs: Any,
) -> None:
    await hass.services.async_call(
        DOMAIN,
        "set_schedule",
        {"events": events, **(target or {"entity_id": ENTITY})},
        blocking=True,
        **kwargs,
    )


async def _get(hass: HomeAssistant, **data: Any) -> Any:
    response = await hass.services.async_call(
        DOMAIN,
        "get_schedule",
        {"entity_id": ENTITY, **data},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    return response[ENTITY]


def _events(blind: SimulatedBlind) -> tuple[ScheduleEvent, ...]:
    """Return what the motor controller goes by."""
    return decode_schedule(blind.controller[CHAR_SCHEDULE]).events


async def test_get_schedule(hass: HomeAssistant, used_blind: SimulatedBlind) -> None:
    """It connects only if it has to."""
    await _setup(hass)
    expected = {
        "running": True,
        "events": [
            {
                "time": "07:30",
                "days": WORKDAYS,
                "tilt_position": 50,
                "enabled": True,
                "gradual": False,
                "follow_sun": False,
            }
        ],
    }
    assert await _get(hass) == expected
    assert await _get(hass) == expected
    assert used_blind.connections == 1
    used_blind.set_up(KEPT_SCHEDULE[:4], UNUSED_ENERGY)
    assert await _get(hass, refresh=True) == {"running": True, "events": []}
    assert used_blind.connections == 2


@pytest.mark.parametrize("step", ["read", "connect"])
async def test_refresh_fails(
    hass: HomeAssistant, used_blind: SimulatedBlind, step: str
) -> None:
    """A script would write the old schedule back over the one from the app."""
    await _setup(hass)
    before = await _get(hass)
    used_blind.set_up(KEPT_SCHEDULE, UNUSED_ENERGY)
    lost = Fault(step, drop=True, error=BleakError("x"), times=99)
    used_blind.faults.append(lost)
    with pytest.raises(HomeAssistantError, match="Kitchen"):
        await _get(hass, refresh=True)
    # Without that, the last known one is good enough.
    assert await _get(hass) == before
    used_blind.faults.clear()
    assert (await _get(hass, refresh=True))["events"][0]["time"] == "17:00"


async def test_no_days_means_every_day(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """The form leaves an empty list behind, and says so."""
    await _setup(hass)
    await _set(hass, [{**SIMPLE, "days": []}])
    assert _events(used_blind)[0].days == frozenset(Weekday)


async def test_get_old_schedule(hass: HomeAssistant, old_blind: SimulatedBlind) -> None:
    """The user may want to see it before deciding what to do with it."""
    await _setup(hass)
    schedule = await _get(hass)
    assert not schedule["running"]
    assert len(schedule["events"]) == 1


async def test_get_unreadable_schedule(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """It must not look like an empty one, which a script would write back."""
    entry = await _setup(hass)
    used_blind.set_up(SCHEDULE[:4] + bytes.fromhex("A005BE64"), UNUSED_ENERGY)
    with pytest.raises(HomeAssistantError, match="makes no sense"):
        await _get(hass)
    used_blind.in_range = False
    with pytest.raises(HomeAssistantError, match="Could not reach Kitchen"):
        await _get(hass, refresh=True)
    used_blind.in_range = True
    # The user can still replace it, also with an event that follows the sun.
    await _set(hass, [{**SIMPLE, "follow_sun": True}])
    assert len(_events(used_blind)) == 1
    assert entry.runtime_data.last_error is None


async def test_set_schedule(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The blind runs it at once, and it comes back as it was set."""
    await _setup(hass)
    events = [
        {
            "time": "06:45",
            "days": ["saturday", "sunday"],
            "tilt_position": 50,
            "enabled": False,
            "gradual": True,
            "follow_sun": False,
        },
        SIMPLE,
        {"time": "22:10:00", "tilt_position": 100, "days": "monday"},
    ]
    await _set(hass, events)
    assert blind.runs_schedule
    assert blind.connections == 1
    assert _events(blind) == (
        ScheduleEvent(
            at=time(6, 45),
            days=frozenset({Weekday.SATURDAY, Weekday.SUNDAY}),
            angle=100,
            enabled=False,
            gradual=True,
        ),
        ScheduleEvent(at=time(17), days=frozenset(Weekday), angle=0),
        ScheduleEvent(at=time(22, 10), days=frozenset({Weekday.MONDAY}), angle=200),
    )
    result = await _get(hass)
    assert result["running"]
    assert result["events"][0] == events[0]
    assert result["events"][1]["days"] == WEEK
    before = _events(blind)
    await _set(hass, result["events"])
    assert _events(blind) == before
    assert value(hass, "binary_sensor.kitchen_schedule_running") == "on"


async def test_clear_schedule(hass: HomeAssistant, used_blind: SimulatedBlind) -> None:
    """The blind stops moving by itself, and that survives a reset."""
    entry = await _setup(hass)
    await hass.services.async_call(
        DOMAIN, "clear_schedule", {"entity_id": ENTITY}, blocking=True
    )
    assert not _events(used_blind)
    assert (await _get(hass))["events"] == []
    # The app brings back its copy as soon as it opens the room.
    used_blind.set_up(SCHEDULE, UNUSED_ENERGY)
    await entry.runtime_data.async_check()
    assert not _events(used_blind)


async def test_examples_in_the_readme(
    hass: HomeAssistant, used_blind: SimulatedBlind
) -> None:
    """They do what the text says, when copied as they are."""
    text = (Path(__file__).parents[1] / "README.md").read_text("utf-8")
    section = text.split("\n## Schedules\n")[1].split("\n## ")[0]
    # There is only one blind here.
    section = re.sub(r"cover\.(bedroom|office)", ENTITY, section)
    blocks: list[Any] = [
        parse_yaml(block)
        for block in re.findall(r"```yaml\n(.*?)```", section, re.DOTALL)
    ]
    see, response, replace, copy, clear = blocks
    await _setup(hass)

    async def run(example: Any) -> None:
        sequence = example.get("sequence", [example])
        script = Script(hass, cv.SCRIPT_SCHEMA(sequence), "Example", DOMAIN)
        await script.async_run(context=Context())

    assert see["action"] == f"{DOMAIN}.get_schedule"
    assert await _get(hass, **see["data"]) == response[ENTITY]
    await run(replace)
    events = _events(used_blind)
    assert [(event.angle, len(event.days)) for event in events] == [
        (100, 5),
        (100, 2),
        (0, 7),
    ]
    assert [event.follow_sun for event in events] == [False, False, True]
    written = used_blind.connections
    await run(copy)
    assert used_blind.connections > written
    assert _events(used_blind) == events
    await run(clear)
    assert not _events(used_blind)
    with pytest.raises(probatio.Invalid):
        await run(copy)


async def test_schedule_replaces_old_settings(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Then there is nothing left to decide about."""
    blind.set_up(SCHEDULE, UNUSED_ENERGY)
    entry = await _setup(hass)
    await entry.runtime_data.async_check()
    assert entry.runtime_data.data.settings.question
    await _set(hass, [SIMPLE])
    assert not entry.runtime_data.data.settings.question
    assert blind.runs_schedule
    assert [event.at for event in _events(blind)] == [time(17)]


# Events that follow the sun


@pytest.mark.parametrize("month", range(1, 13))
async def test_sun_events_come_back_unchanged(
    hass: HomeAssistant,
    blind: SimulatedBlind,
    freezer: FrozenDateTimeFactory,
    month: int,
) -> None:
    """Scripts read a schedule, change one event, and write it back."""
    freezer.move_to(f"2027-{month:02}-15 20:00:00")
    await _setup(hass)
    events = [
        {
            "time": f"{hour:02}:{minute:02}",
            "days": days,
            "tilt_position": 0,
            "enabled": True,
            "gradual": False,
            "follow_sun": True,
        }
        for hour, minute, days in (
            (7, 1, WORKDAYS),
            (12, 30, ["sunday"]),
            (18, 59, WEEK),
        )
    ]
    await _set(hass, events)
    assert all(event.follow_sun for event in _events(blind))
    first = await _get(hass)
    for wanted, shown in zip(events, first["events"], strict=True):
        assert shown["days"] == wanted["days"]
        assert _minutes_apart(shown["time"], str(wanted["time"])) <= 1
    stored = _events(blind)
    for _ in range(3):
        await _set(hass, (await _get(hass))["events"])
        assert _events(blind) == stored


def _minutes_apart(one: str, other: str) -> float:
    difference = datetime.strptime(one, "%H:%M") - datetime.strptime(other, "%H:%M")
    return abs(difference) / timedelta(minutes=1)


async def test_sun_events_follow_the_sun(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """An event at sunset in winter is hours later in summer."""
    freezer.move_to("2027-01-15 20:00:00")
    await _setup(hass)
    await _set(hass, [{**SIMPLE, "time": "17:05", "follow_sun": True}])
    freezer.move_to("2027-07-01 20:00:00")
    (event,) = (await _get(hass))["events"]
    # Sunset in San Diego was at 17:05, and is now at 20:00.
    assert _minutes_apart(event["time"], "20:00") <= 5


async def test_sun_events_need_a_location(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Without one, their time means nothing."""
    entry = await _setup(hass)
    sunset = ScheduleEvent(
        at=time(17), days=frozenset(Weekday), angle=0, follow_sun=True
    )
    blind.set_up(encode_schedule([sunset], LOCAL_TIME), UNUSED_ENERGY)
    blind.flags |= StatusFlag.CLOCK_VALID
    await entry.runtime_data.async_check()
    await hass.config.async_update(latitude=0, longitude=0)
    with pytest.raises(ServiceValidationError, match="need the location"):
        await _get(hass)
    with pytest.raises(ServiceValidationError, match="need the location"):
        await _set(hass, [{**SIMPLE, "follow_sun": True}])
    # Other ones do not.
    await _set(hass, [SIMPLE])
    assert len((await _get(hass))["events"]) == 1


async def test_sun_events_of_the_app_stay_the_same(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """Reading and writing back must not shift them, not even by a minute."""
    freezer.move_to("2027-01-15 20:00:00")
    await _setup(hass)
    blind.flags |= StatusFlag.CLOCK_VALID
    for start in range(480, 495, 3):
        events = [
            ScheduleEvent(
                at=time(*divmod(minute, 60)),
                days=frozenset({Weekday.MONDAY}),
                angle=0,
                follow_sun=True,
            )
            for minute in range(start, 1200, 53)
        ]
        saved_at = LOCAL_TIME + timedelta(days=start)
        blind.set_up(encode_schedule(events, saved_at), UNUSED_ENERGY)
        await _set(hass, (await _get(hass, refresh=True))["events"])
        assert set(_events(blind)) == set(events)


async def test_events_that_never_run(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Without days, one would come back as an event for every day."""
    await _setup(hass)
    never = bytes.fromhex("1C028000")
    blind.set_up(KEPT_SCHEDULE + never, UNUSED_ENERGY)
    events = (await _get(hass, refresh=True))["events"]
    assert [event["time"] for event in events] == ["17:00"]


async def test_busiest_schedule(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The motor controller has room for 62 moves a week."""
    await _setup(hass)
    await _set(hass, [*[SIMPLE] * 8, {**SIMPLE, "days": WEEK[:6]}])
    assert len(_events(blind)) == 9


# Mistakes


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([{**SIMPLE, "time": "17:00:30"}], "cannot move at 17:00:30"),
        ([{**SIMPLE, "days": "monday"}] * 16, "at most 15 events"),
        ([SIMPLE] * 9, "at most 62 times a week .* need 63"),
        ([{**SIMPLE, "time": "17:00:30", "follow_sun": True}], "17:00:30"),
    ],
)
async def test_impossible_schedule(
    hass: HomeAssistant,
    blind: SimulatedBlind,
    events: list[dict[str, Any]],
    message: str,
) -> None:
    """The user learns why, without connecting."""
    await _setup(hass)
    with pytest.raises(ServiceValidationError, match=message):
        await _set(hass, events)
    assert not blind.connections


@pytest.mark.parametrize(
    "event",
    [
        {"tilt_position": 0},
        {"time": "17:00"},
        {**SIMPLE, "tilt_position": 101},
        {**SIMPLE, "tilt_position": -1},
        {**SIMPLE, "time": "25:00"},
        {**SIMPLE, "days": ["mon"]},
        {**SIMPLE, "angle": 100},
        None,
    ],
)
async def test_invalid_event(
    hass: HomeAssistant, blind: SimulatedBlind, event: dict[str, Any] | None
) -> None:
    """An empty list would delete everything, for which there is another action."""
    await _setup(hass)
    with pytest.raises(probatio.Invalid):
        await _set(hass, [] if event is None else [event])
    assert not blind.connections


async def test_maximum_schedule(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """All that fits is possible."""
    await _setup(hass)
    daily = [{**SIMPLE, "time": f"{hour}:00"} for hour in range(7)]
    rare = [
        {**SIMPLE, "time": f"{hour}:00", "days": ["monday"]} for hour in range(7, 15)
    ]
    await _set(hass, daily + rare)
    assert len(_events(blind)) == 15
    assert len((await _get(hass, refresh=True))["events"]) == 15


# Targets


@pytest.fixture
async def two_blinds(hass: HomeAssistant, bluetooth: None) -> dict[str, AsyncMock]:
    """Set up the blinds Kitchen and Hall, and return their clients."""
    clients = {"Kitchen": make_mock_client(), "Hall": make_mock_client()}
    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient",
        side_effect=lambda name, *_: clients[name],
    ):
        await setup(hass, make_entry())
        other = MockConfigEntry(
            domain=DOMAIN,
            title="Hall",
            unique_id=OTHER_ADDRESS,
            data={CONF_ADDRESS: OTHER_ADDRESS, CONF_KEY: KEY},
            options=make_entry().options,
        )
        await setup(hass, other)
    for mock in clients.values():
        mock.write_schedule.side_effect = lambda *_: state()
    return clients


async def test_every_failure_is_reported(
    hass: HomeAssistant, two_blinds: dict[str, AsyncMock]
) -> None:
    """One blind must not keep the others from getting their schedule."""
    target = {"entity_id": "all"}
    await _set(hass, [SIMPLE], target)
    for mock in two_blinds.values():
        mock.write_schedule.assert_awaited_once()
    two_blinds["Hall"].write_schedule.side_effect = BlindUnreachableError("asleep")
    with pytest.raises(HomeAssistantError, match="^Could not reach Hall: asleep$"):
        await _set(hass, [SIMPLE], target)
    assert two_blinds["Kitchen"].write_schedule.await_count == 2
    two_blinds["Kitchen"].write_schedule.side_effect = BlindUnreachableError("lost")
    with pytest.raises(
        HomeAssistantError, match="Hall: asleep\\. Could not reach Kitchen: lost"
    ):
        await _set(hass, [SIMPLE], target)


async def test_unexpected_error_is_not_hidden(
    hass: HomeAssistant, two_blinds: dict[str, AsyncMock]
) -> None:
    """It is a bug, whose traceback belongs in the log. The next call works."""
    write = two_blinds["Hall"].write_schedule
    write.side_effect = RuntimeError("bug")
    with pytest.raises(RuntimeError, match="bug"):
        await _set(hass, [SIMPLE], {"entity_id": "all"})
    two_blinds["Kitchen"].write_schedule.assert_awaited_once()
    write.side_effect = lambda *_: state()
    await _set(hass, [SIMPLE], {"entity_id": "all"})


async def test_unavailable_blind_is_tried(
    hass: HomeAssistant, two_blinds: dict[str, AsyncMock]
) -> None:
    """Home Assistant would skip it and claim that all went well."""
    # Neither of them has been heard.
    assert value(hass, "cover.hall") == "unavailable"
    await _set(hass, [SIMPLE], {"entity_id": "cover.hall"})
    two_blinds["Hall"].write_schedule.assert_awaited_once()
    two_blinds["Kitchen"].write_schedule.assert_not_called()


async def test_all_blinds_with_exceptions(
    hass: HomeAssistant, two_blinds: dict[str, AsyncMock]
) -> None:
    """Those that are excluded or disabled keep their schedule."""
    every = {"entity_id": "all"}
    exclude = {**every, "exclude": {"entity_id": "cover.hall"}}
    await _set(hass, [SIMPLE], exclude)
    await hass.services.async_call(DOMAIN, "clear_schedule", exclude, blocking=True)
    two_blinds["Hall"].write_schedule.assert_not_called()
    (_, hall) = hass.config_entries.async_entries(DOMAIN)
    await hass.config_entries.async_unload(hall.entry_id)
    await _set(hass, [SIMPLE], exclude)
    await hass.config_entries.async_set_disabled_by(
        hall.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    await _set(hass, [SIMPLE], every)
    assert two_blinds["Kitchen"].write_schedule.await_count == 4
    with pytest.raises(ServiceValidationError, match="cover.hall is not loaded"):
        await _set(hass, [SIMPLE], {"entity_id": "cover.hall"})
    exclude = {**every, "exclude": {"entity_id": "cover.kitchen"}}
    with pytest.raises(ServiceValidationError, match="None of the targets"):
        await _set(hass, [SIMPLE], exclude)


async def test_areas_and_devices(
    hass: HomeAssistant, two_blinds: dict[str, AsyncMock]
) -> None:
    """They may contain other things, which do not matter."""
    (entry, _) = hass.config_entries.async_entries(DOMAIN)
    device = bluetooth_device(hass, entry)
    await _set(hass, [SIMPLE], {"device_id": device.id})
    two_blinds["Kitchen"].write_schedule.assert_awaited_once()
    area = ar.async_get(hass).async_create("Kitchen")
    with pytest.raises(ServiceValidationError, match="None of the targets"):
        await _set(hass, [SIMPLE], {"area_id": area.id})
    dr.async_get(hass).async_update_device(device.id, area_id=area.id)
    await _set(hass, [SIMPLE], {"area_id": area.id})
    assert two_blinds["Kitchen"].write_schedule.await_count == 2
    two_blinds["Hall"].write_schedule.assert_not_called()


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ({"entity_id": ["cover.garage", ENTITY]}, "not a blind .*: cover.garage"),
        ({"entity_id": "sensor.kitchen_battery"}, "sensor.kitchen_battery"),
        ({"entity_id": "none"}, "None of the targets"),
    ],
)
async def test_wrong_target(
    hass: HomeAssistant,
    two_blinds: dict[str, AsyncMock],
    target: dict[str, Any],
    message: str,
) -> None:
    """Nothing is changed, not even the right ones."""
    with pytest.raises(ServiceValidationError, match=message):
        await _set(hass, [SIMPLE], target)
    two_blinds["Kitchen"].write_schedule.assert_not_called()


async def test_blind_that_is_not_loaded(
    hass: HomeAssistant, two_blinds: dict[str, AsyncMock]
) -> None:
    """The actions exist all the same, so that automations stay valid."""
    entries = hass.config_entries.async_entries(DOMAIN)
    await hass.config_entries.async_unload(entries[0].entry_id)
    with pytest.raises(ServiceValidationError, match="cover.kitchen is not loaded"):
        await _set(hass, [SIMPLE], {"entity_id": "all"})
    two_blinds["Hall"].write_schedule.assert_not_called()
    await hass.config_entries.async_unload(entries[1].entry_id)
    assert hass.services.has_service(DOMAIN, "set_schedule")


async def test_permissions(
    hass: HomeAssistant,
    two_blinds: dict[str, AsyncMock],
    hass_admin_user: MockUser,
    hass_read_only_user: MockUser,
) -> None:
    """Users who may not move a blind may not make it move later either."""
    with pytest.raises(Unauthorized):
        await _set(hass, [SIMPLE], context=Context(user_id=hass_read_only_user.id))
    with pytest.raises(UnknownUser):
        await _set(hass, [SIMPLE], context=Context(user_id="nobody"))
    two_blinds["Kitchen"].write_schedule.assert_not_called()
    await _set(hass, [SIMPLE], context=Context(user_id=hass_admin_user.id))
    two_blinds["Kitchen"].write_schedule.assert_awaited_once()


async def test_stopped_script_does_not_stop_writing(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """A schedule that was written only in part would be worse than none."""
    await _setup(hass)
    script = hass.async_create_task(_set(hass, [SIMPLE]))
    while not blind.connections:
        await asyncio.sleep(0)
    script.cancel()
    await hass.async_block_till_done()
    assert blind.runs_schedule
