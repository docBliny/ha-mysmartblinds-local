"""Actions to read and replace the schedule that a blind runs by itself.

They look up the blinds themselves. Home Assistant would silently leave out those
that are unavailable, and report only the first of several errors.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import time
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.cover import DOMAIN as COVER_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ENTITY_MATCH_ALL
from homeassistant.core import (
    EntityServiceResponse,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_excluded_entity_ids,
    async_extract_referenced_entity_ids,
)
from homeassistant.util import dt as dt_util
import probatio

from .blind.const import MAX_SCHEDULE_EVENTS, MAX_WEEKLY_OCCURRENCES
from .blind.exceptions import BlindDataError
from .blind.models import ClockResult, Schedule, ScheduleEvent, Weekday
from .blind.schedule import shown_event, stored_events, weekly_entries
from .const import DOMAIN, angle_to_percent, percent_to_angle
from .coordinator import BlindConfigEntry, BlindCoordinator

ATTR_EVENTS = "events"
ATTR_REFRESH = "refresh"
ATTR_TIME = "time"
ATTR_DAYS = "days"
ATTR_TILT_POSITION = "tilt_position"
ATTR_ENABLED = "enabled"
ATTR_GRADUAL = "gradual"
ATTR_FOLLOW_SUN = "follow_sun"

_DAYS = {day.name.lower(): day for day in Weekday}
# The order in which people list them.
_WEEK = sorted(Weekday, key=lambda day: (day - Weekday.MONDAY) % 7)

_EVENT = probatio.Schema(
    {
        probatio.Required(ATTR_TIME): cv.time,
        probatio.Optional(ATTR_DAYS, default=list(_DAYS)): probatio.All(
            cv.ensure_list,
            [probatio.In(list(_DAYS))],
            # The form leaves an empty list behind if all days are removed again.
            lambda days: days or list(_DAYS),
        ),
        probatio.Required(ATTR_TILT_POSITION): probatio.All(
            probatio.Coerce(int), probatio.Range(min=0, max=100)
        ),
        probatio.Optional(ATTR_ENABLED, default=True): cv.boolean,
        probatio.Optional(ATTR_GRADUAL, default=False): cv.boolean,
        probatio.Optional(ATTR_FOLLOW_SUN, default=False): cv.boolean,
    }
)

type Action = Callable[[BlindCoordinator], Awaitable[dict[str, Any] | None]]


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""

    async def get_schedule(call: ServiceCall) -> EntityServiceResponse:
        return await _async_for_each(
            await _async_targets(hass, call),
            lambda blind: _async_get_schedule(blind, call.data[ATTR_REFRESH]),
        )

    async def set_schedule(call: ServiceCall) -> None:
        targets = await _async_targets(hass, call)
        # A mistake must be found before the first blind is changed.
        events = {
            blind: _parse_events(blind, call.data[ATTR_EVENTS])
            for blind in targets.values()
        }
        await _async_for_each(
            targets, lambda blind: blind.async_set_schedule(events[blind])
        )

    async def clear_schedule(call: ServiceCall) -> None:
        await _async_for_each(
            await _async_targets(hass, call), lambda blind: blind.async_set_schedule(())
        )

    hass.services.async_register(
        DOMAIN,
        "get_schedule",
        get_schedule,
        schema=cv.make_entity_service_schema(
            {probatio.Optional(ATTR_REFRESH, default=False): cv.boolean}
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "set_schedule",
        set_schedule,
        schema=cv.make_entity_service_schema(
            {
                # An empty list is more likely a mistake than a wish.
                probatio.Required(ATTR_EVENTS): probatio.All(
                    [_EVENT], probatio.Length(min=1)
                )
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "clear_schedule",
        clear_schedule,
        schema=cv.make_entity_service_schema({}),
    )


def _error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


async def _async_targets(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, BlindCoordinator]:
    """Return the blinds that an action is meant for, by the ID of their cover."""
    registry = er.async_get(hass)
    covers = {
        entity.entity_id: entity
        for entity in registry.entities.values()
        if entity.platform == DOMAIN and entity.domain == COVER_DOMAIN
    }
    if call.data.get(ATTR_ENTITY_ID) == ENTITY_MATCH_ALL:
        wanted = {
            entity_id for entity_id, cover in covers.items() if not cover.disabled
        } - async_extract_excluded_entity_ids(hass, TargetSelection(call.data))
    else:
        selected = async_extract_referenced_entity_ids(hass, TargetSelection(call.data))
        if others := selected.referenced - set(covers):
            raise _error("not_a_blind", entities=", ".join(sorted(others)))
        wanted = selected.referenced | selected.indirectly_referenced & set(covers)
    if not wanted:
        raise _error("no_blinds")
    await _async_check_permissions(hass, call, wanted)
    result: dict[str, BlindCoordinator] = {}
    for entity_id in sorted(wanted):
        entry: BlindConfigEntry | None = hass.config_entries.async_get_entry(
            covers[entity_id].config_entry_id or ""
        )
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            raise _error("not_loaded", entity=entity_id)
        result[entity_id] = entry.runtime_data
    return result


async def _async_check_permissions(
    hass: HomeAssistant, call: ServiceCall, entity_ids: set[str]
) -> None:
    if call.context.user_id is None:
        return
    if (user := await hass.auth.async_get_user(call.context.user_id)) is None:
        raise UnknownUser(context=call.context)
    for entity_id in entity_ids:
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            raise Unauthorized(
                context=call.context, entity_id=entity_id, permission=POLICY_CONTROL
            )


async def _async_for_each(
    targets: dict[str, BlindCoordinator], action: Action
) -> EntityServiceResponse:
    """Do something with every blind, and report every failure."""
    results = await asyncio.gather(
        *(action(blind) for blind in targets.values()), return_exceptions=True
    )
    response: EntityServiceResponse = {}
    errors: list[HomeAssistantError] = []
    for entity_id, result in zip(targets, results, strict=True):
        if isinstance(result, HomeAssistantError):
            errors.append(result)
        elif isinstance(result, BaseException):
            raise result
        elif result is not None:
            response[entity_id] = result
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="several_errors",
            translation_placeholders={
                # Home Assistant removes the period at the end of a message.
                "errors": " ".join(f"{error}." for error in errors)
            },
        )
    return response


async def _async_get_schedule(blind: BlindCoordinator, refresh: bool) -> dict[str, Any]:
    if refresh or blind.data.settings.schedule.latest is None:
        result = await blind.async_check()
        if refresh and result is ClockResult.UNREAD:
            # A script may change the old one and write it back.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_not_read",
                translation_placeholders={"name": blind.name},
            )
    schedule = _current_schedule(blind)
    if schedule is None:
        # Never pretend that there are no events. A script may write this back.
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="unknown_state",
            translation_placeholders={"name": blind.name},
        )
    return {
        "running": blind.data.clock_runs,
        # Those without days never run, and cannot be written.
        ATTR_EVENTS: [
            _describe_event(blind, event) for event in schedule.events if event.days
        ],
    }


def _current_schedule(blind: BlindCoordinator) -> Schedule | None:
    try:
        return blind.data.schedule
    except BlindDataError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="unreadable_schedule",
            translation_placeholders={"name": blind.name, "error": str(err)},
        ) from err


def _describe_event(blind: BlindCoordinator, event: ScheduleEvent) -> dict[str, Any]:
    if event.follow_sun:
        clock = blind.clock_update()
        if clock is None or clock.place is None:
            raise _error("no_location")
        now = clock.now()
        event = shown_event(event, now.date(), clock.place, clock.is_dst(now))
    return {
        ATTR_TIME: event.at.isoformat("minutes"),
        ATTR_DAYS: [day.name.lower() for day in _WEEK if day in event.days],
        ATTR_TILT_POSITION: angle_to_percent(event.angle),
        ATTR_ENABLED: event.enabled,
        ATTR_GRADUAL: event.gradual,
        ATTR_FOLLOW_SUN: event.follow_sun,
    }


def _parse_events(
    blind: BlindCoordinator, items: list[dict[str, Any]]
) -> list[ScheduleEvent]:
    """Convert events to what the blind stores. Raises if that is impossible."""
    events = [_parse_event(item) for item in items]
    if any(event.follow_sun for event in events):
        events = _follow_sun(blind, events)
    if len(events) > MAX_SCHEDULE_EVENTS:
        raise _error("too_many_events", limit=str(MAX_SCHEDULE_EVENTS))
    if (used := weekly_entries(events)) > MAX_WEEKLY_OCCURRENCES:
        # Two of them are for daylight saving time.
        reserved = weekly_entries(())
        raise _error(
            "too_many_runs",
            count=str(used - reserved),
            limit=str(MAX_WEEKLY_OCCURRENCES - reserved),
        )
    return events


def _parse_event(item: dict[str, Any]) -> ScheduleEvent:
    at: time = item[ATTR_TIME]
    if at.second or at.microsecond:
        raise _error("time_with_seconds", time=at.isoformat())
    return ScheduleEvent(
        at=at,
        days=frozenset(_DAYS[name] for name in item[ATTR_DAYS]),
        angle=percent_to_angle(item[ATTR_TILT_POSITION]),
        enabled=item[ATTR_ENABLED],
        gradual=item[ATTR_GRADUAL],
        follow_sun=item[ATTR_FOLLOW_SUN],
    )


def _follow_sun(
    blind: BlindCoordinator, events: list[ScheduleEvent]
) -> list[ScheduleEvent]:
    """Convert today's times to the reference times that the blind stores."""
    clock = blind.clock_update()
    if clock is None or clock.place is None:
        raise _error("no_location")
    try:
        schedule = blind.data.schedule
    except BlindDataError:
        schedule = None
    now = dt_util.now()
    return stored_events(
        events,
        now.date(),
        clock.place,
        clock.is_dst(now),
        () if schedule is None else schedule.events,
    )
