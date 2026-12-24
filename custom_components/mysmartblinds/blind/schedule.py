"""Encoding and decoding of the schedule stored on a blind."""

from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import date, datetime, time, timedelta

from .clock import ClockUpdate
from .codecs import (
    decode_timestamp,
    encode_angle,
    encode_timestamp,
    is_blank,
    require_length,
)
from .const import ANGLE_CLOSED_UP, MAX_SCHEDULE_EVENTS, MAX_WEEKLY_OCCURRENCES
from .exceptions import BlindDataError, BlindValueError
from .models import Schedule, ScheduleEvent, Weekday
from .solar import Place, days_for_reference, from_reference, to_reference

_WORD = 4
_MINUTE_MASK = 0x7FF
_END = 0xFFFFFFFF
_ENABLED = 1 << 23
_MINUTES_PER_DAY = 24 * 60
_GRADUAL_SHIFT = 11
_GRADUAL_MASK = 0xF
_FOLLOW_SUN = 1 << 15
_DAYS_SHIFT = 16
_ANGLE_SHIFT = 24
# The clock changes themselves take up two of the weekly entries.
_DST_OCCURRENCES = 2


def weekly_entries(events: Iterable[ScheduleEvent]) -> int:
    """Return how many of the weekly entries of the motor controller are used."""
    return _DST_OCCURRENCES + sum(len(event.days) for event in events if event.enabled)


def encode_schedule(events: Iterable[ScheduleEvent], saved_at: datetime) -> bytes:
    """Encode a complete schedule. No events clears the schedule."""
    events = tuple(events)
    if len(events) > MAX_SCHEDULE_EVENTS:
        raise BlindValueError(
            f"A blind runs at most {MAX_SCHEDULE_EVENTS} events, not {len(events)}"
        )
    weekly = weekly_entries(events)
    if weekly > MAX_WEEKLY_OCCURRENCES:
        raise BlindValueError(
            f"The enabled events need {weekly} weekly entries, "
            f"but a blind holds {MAX_WEEKLY_OCCURRENCES}"
        )
    return encode_timestamp(saved_at) + b"".join(map(_encode_event, events))


def _encode_event(event: ScheduleEvent) -> bytes:
    if not event.days:
        raise BlindValueError("An event needs at least one day")
    if event.at.second or event.at.microsecond:
        raise BlindValueError("An event time cannot have seconds")
    word = event.at.hour * 60 + event.at.minute
    word |= event.gradual << _GRADUAL_SHIFT
    if event.follow_sun:
        word |= _FOLLOW_SUN
    for day in event.days:
        word |= 1 << (_DAYS_SHIFT + day)
    if event.enabled:
        word |= _ENABLED
    word |= encode_angle(event.angle)[0] << _ANGLE_SHIFT
    return word.to_bytes(_WORD, "little")


def _words(data: bytes) -> Iterator[int]:
    """Yield the events that count, still encoded."""
    last = min(len(data) - _WORD, MAX_SCHEDULE_EVENTS * _WORD)
    for offset in range(_WORD, last + 1, _WORD):
        word = int.from_bytes(data[offset : offset + _WORD], "little")
        if word == _END:
            return
        yield word


def trim_schedule(data: bytes) -> bytes:
    """Return the record without anything behind its last event."""
    if len(data) < _WORD or len(data) % _WORD:
        raise BlindDataError(f"Schedule has {len(data)} bytes, so a part is missing")
    return data[: _WORD * (1 + sum(1 for _ in _words(data)))]


def has_enabled_events(data: bytes) -> bool:
    """Return whether the blind would move by itself, even at an invalid time."""
    return any(word & _ENABLED for word in _words(data))


def decode_schedule(data: bytes) -> Schedule:
    """Decode the events that the blind will run."""
    require_length(data, _WORD, "Schedule")
    events = [_decode_event(word) for word in _words(data)]
    return Schedule(
        saved_at=None if is_blank(data[:_WORD]) else decode_timestamp(data),
        events=tuple(events),
    )


def _decode_event(word: int) -> ScheduleEvent:
    minute = word & _MINUTE_MASK
    angle = word >> _ANGLE_SHIFT
    if minute >= _MINUTES_PER_DAY or angle > ANGLE_CLOSED_UP:
        raise BlindDataError(f"Schedule contains an invalid event: 0x{word:08X}")
    return ScheduleEvent(
        at=time(minute // 60, minute % 60),
        days=frozenset(day for day in Weekday if word >> (_DAYS_SHIFT + day) & 1),
        angle=angle,
        enabled=bool(word & _ENABLED),
        gradual=bool(word >> _GRADUAL_SHIFT & _GRADUAL_MASK),
        follow_sun=bool(word & _FOLLOW_SUN),
    )


# Events that follow the sun are stored with their time in March.


def shown_event(
    event: ScheduleEvent, on: date, place: Place, dst_active: bool
) -> ScheduleEvent:
    """Return an event with the time at which it runs on a date."""
    if not event.follow_sun:
        return event
    at, days = from_reference(_minute(event.at), event.days, on, place, dst_active)
    return replace(event, at=at, days=frozenset(map(Weekday, days)))


def stored_events(
    events: Iterable[ScheduleEvent],
    on: date,
    place: Place,
    dst_active: bool,
    current: Iterable[ScheduleEvent] = (),
) -> list[ScheduleEvent]:
    """Return events as the blind stores them, given their times on a date.

    Several stored times can look the same today. So that reading and writing a
    schedule changes nothing, each event takes over the stored time of the current
    one that is most like it, and no two take over the same.
    """
    result = list(events)
    wanted = {index for index, event in enumerate(result) if event.follow_sun}
    stored = [event for event in current if event.follow_sun]
    unused = list(stored)

    def take(index: int, candidates: list[ScheduleEvent], likeness: int) -> bool:
        event = result[index]
        for candidate in candidates:
            minute = _minute(candidate.at)
            days = days_for_reference(
                minute, event.at, event.days, on, place, dst_active
            )
            if days is None:
                continue
            if (days == candidate.days) * 2 + _acts_alike(event, candidate) >= likeness:
                result[index] = _at_reference(event, minute, days)
                candidates.remove(candidate)
                return True
        return False

    for likeness in (3, 2, 1, 0):
        wanted = {index for index in wanted if not take(index, unused, likeness)}
    for index in wanted:
        # A copy of an event should run together with the original.
        if not take(index, list(stored), 0):
            event = result[index]
            result[index] = _at_reference(
                event, *to_reference(event.at, event.days, on, place, dst_active)
            )
    return result


def _acts_alike(one: ScheduleEvent, other: ScheduleEvent) -> bool:
    """Return whether two events do the same, as far as users can tell."""

    def action(event: ScheduleEvent) -> tuple[int, bool, bool]:
        # Users see whole percents.
        return (event.angle + 1) // 2, event.enabled, event.gradual

    return action(one) == action(other)


def _at_reference(
    event: ScheduleEvent, minute: int, days: Iterable[int]
) -> ScheduleEvent:
    return replace(
        event, at=time(*divmod(minute, 60)), days=frozenset(map(Weekday, days))
    )


def is_near_event(data: bytes, clock: ClockUpdate, margin: timedelta) -> bool:
    """Return whether an event runs about now.

    The blind skips an event if its clock or schedule is written in that minute. The
    days do not matter here, as waiting a little is harmless.
    """
    now = clock.now()
    minute = _minute(now.time())
    for event in decode_schedule(data).events:
        if not event.enabled:
            continue
        if event.follow_sun:
            if clock.place is None:
                continue
            event = shown_event(event, now.date(), clock.place, clock.is_dst(now))
        distance = abs(_minute(event.at) - minute)
        if min(distance, _MINUTES_PER_DAY - distance) * 60 <= margin.total_seconds():
            return True
    return False


def _minute(at: time) -> int:
    return at.hour * 60 + at.minute
