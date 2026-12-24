"""The blind's clock, daylight saving dates and location.

A blind keeps local standard time all year and adds daylight saving itself. It
is given the next change in each direction as a fixed date without a year.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
import struct

from .exceptions import BlindValueError
from .models import DstChange, Location
from .solar import Place, nearest_longitude

# Changes fall on a weekday, so the same one can be 53 weeks away.
_SEARCH = timedelta(days=53 * 7 + 1)
_DAY = timedelta(days=1)
_MINUTE = timedelta(minutes=1)
_DST_ACTIVE = 0x80
_EARLIEST_YEAR = 2026
CLOCK_INTERVAL = timedelta(days=7)
_QUARTER_HOUR = 15
_PLACE = "<bhb"


@dataclass(frozen=True, slots=True)
class ZoneRules:
    """How a time zone behaves during the coming year."""

    standard_offset: timedelta
    dst_start: DstChange | None
    dst_end: DstChange | None


def _offset(zone: tzinfo, moment: datetime) -> timedelta:
    offset = moment.astimezone(zone).utcoffset()
    if offset is None:
        raise BlindValueError("The time zone has no UTC offset")
    return offset


def zone_rules(zone: tzinfo, now: datetime) -> ZoneRules:
    """Find the next daylight saving changes.

    Offsets are compared instead of using dst(), which is negative in winter for
    some zones. A zone that changes only once has no yearly cycle and counts as
    having no daylight saving time.
    """
    if now.tzinfo is None:
        raise BlindValueError("The current time needs a time zone")
    start: DstChange | None = None
    end: DstChange | None = None
    moment = now.astimezone(UTC).replace(second=0, microsecond=0)
    limit = moment + _SEARCH
    offset = _offset(zone, moment)
    lowest = offset
    while moment < limit and not (start and end):
        following = moment + _DAY
        next_offset = _offset(zone, following)
        if next_offset != offset:
            change = _describe_change(zone, moment, following, offset)
            if next_offset > offset:
                start = start or change
            else:
                end = end or change
            lowest = min(lowest, next_offset)
        moment, offset = following, next_offset
    if start and end:
        return ZoneRules(lowest, start, end)
    return ZoneRules(_offset(zone, now), None, None)


def _describe_change(
    zone: tzinfo, before: datetime, after: datetime, offset: timedelta
) -> DstChange:
    """Return the local time that a change leads to."""
    local = _find_change(zone, before, after, offset).astimezone(zone)
    return DstChange(month=local.month, day=local.day, hour=local.hour)


def _find_change(
    zone: tzinfo, before: datetime, after: datetime, offset: timedelta
) -> datetime:
    """Return the first minute after a change of the offset."""
    while after - before > _MINUTE:
        middle = before + (after - before) // 2
        if _offset(zone, middle) == offset:
            before = middle
        else:
            after = middle
    return after


def next_offset_change(
    zone: tzinfo, now: datetime, within: timedelta
) -> datetime | None:
    """Return when the clocks change next, if that is soon."""
    start = now.astimezone(UTC)
    offset = _offset(zone, start)
    if _offset(zone, start + within) == offset:
        return None
    return _find_change(zone, start, start + within, offset)


@dataclass(frozen=True, slots=True)
class ClockUpdate:
    """What to do about the clock during the next read."""

    # Called right before writing, as connecting takes a while.
    now: Callable[[], datetime]
    standard_offset: timedelta
    # Encoded before connecting, so that a mistake cannot waste a connection.
    location: bytes
    # Without coordinates, the blind keeps the ones it has.
    has_coordinates: bool
    # Whether to write even though the clock is running.
    due: bool

    @property
    def place(self) -> Place | None:
        """Where the blind is, if Home Assistant knows."""
        if not self.has_coordinates:
            return None
        return Place(*struct.unpack(_PLACE, self.location[8:12]))

    def is_dst(self, now: datetime) -> bool:
        """Return whether daylight saving time applies."""
        return now.utcoffset() != self.standard_offset


def is_trusted(now: datetime, last_contact: datetime | None) -> bool:
    """Return whether our own clock can be right.

    A computer without a battery-backed clock starts in the past.
    """
    return now.year >= _EARLIEST_YEAR and (
        last_contact is None or now >= last_contact - timedelta(hours=1)
    )


def is_due(
    now: datetime, set_at: datetime | None, location: bytes, sent_location: bytes | None
) -> bool:
    """Return whether the clock should be set again.

    The blind changes to daylight saving time by itself, but shifts its schedule
    only once the clock is set again.
    """
    if set_at is None or location != sent_location:
        return True
    return (
        not timedelta() <= now - set_at < CLOCK_INTERVAL
        or set_at.astimezone(now.tzinfo).utcoffset() != now.utcoffset()
    )


def encode_clock(now: datetime, standard_offset: timedelta) -> bytes:
    """Encode the current time for a zone's standard offset."""
    offset = now.utcoffset()
    if offset is None:
        raise BlindValueError("The current time needs a time zone")
    standard = now.astimezone(UTC).replace(tzinfo=None) + standard_offset
    if not 2000 <= standard.year <= 2255:
        raise BlindValueError(f"The year is out of range: {standard.year}")
    # isoweekday() is 7 on Sunday, where the blind's week starts at 0.
    minute = (standard.isoweekday() % 7 * 24 + standard.hour) * 60 + standard.minute
    active = _DST_ACTIVE if offset > standard_offset else 0
    return struct.pack(
        "<HBBBB",
        minute,
        standard.year - 2000,
        standard.month,
        standard.day,
        standard.second | active,
    )


def make_location(latitude: float, longitude: float, rules: ZoneRules) -> Location:
    """Combine coordinates and time zone rules."""
    offset = round(rules.standard_offset / _MINUTE)
    return Location(
        latitude=round(latitude),
        longitude=nearest_longitude(round(longitude), offset // _QUARTER_HOUR),
        utc_offset_minutes=offset,
        dst_start=rules.dst_start,
        dst_end=rules.dst_end,
    )


def encode_location(location: Location) -> bytes:
    """Encode the location and daylight saving dates."""
    # Longitudes can go beyond 180 degrees next to the date line.
    if not (-90 <= location.latitude <= 90 and -360 <= location.longitude <= 360):
        raise BlindValueError("The coordinates are out of range")
    quarters, remainder = divmod(location.utc_offset_minutes, _QUARTER_HOUR)
    if remainder:
        raise BlindValueError("The UTC offset must be a multiple of 15 minutes")
    if (location.dst_start is None) != (location.dst_end is None):
        raise BlindValueError("Daylight saving time needs both a start and an end")
    changes = b"".join(
        bytes([change.month, 0, change.day, change.hour]) if change else bytes(4)
        for change in (location.dst_start, location.dst_end)
    )
    return changes + struct.pack(
        _PLACE, location.latitude, location.longitude, quarters
    )
