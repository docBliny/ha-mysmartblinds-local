"""Conversion of events that follow the sun.

A blind stores such an event as a time on the 80th day of the year, close to the
March equinox, and works out the time for every other day itself. This
module does the same in whole minutes, with these formulas:

- Equation of time: 8 minutes from the orbit's eccentricity, once a year, and 10
  minutes from the tilt of the Earth's axis, twice a year.
- Declination of the sun: sin(declination) = sin(23.44 degrees) * sin(season).
- Half a day's length: cos(hour angle) = -tan(latitude) * tan(declination).

Minutes count from midnight in standard time and can lie outside the day. Days of
the week count from Sunday, which is 0.
"""

from collections.abc import Collection, Iterator
from datetime import date, time, timedelta
from functools import cache
import math
from typing import NamedTuple

_DAY = 24 * 60
_NOON = _DAY // 2
_DST = 60
_REFERENCE_DAY = 80
# An event this close to sunrise or sunset keeps its distance to it.
_TWILIGHT = 60
# The day counts as this much longer on either side, in minutes.
_REFRACTION = 5
_MAX_LATITUDE = 66

# Both tangents are scaled to whole numbers, because times are rounded to minutes.
_LATITUDE_SCALE = 40
_DECLINATION_SCALE = 293
_PRODUCT_SHIFT = 6
_PRODUCT_SCALE = _LATITUDE_SCALE * _DECLINATION_SCALE / (1 << _PRODUCT_SHIFT)

_AXIAL_TILT = math.radians(23.44)
_YEAR = 365.2422
_DAYS_SINCE_SOLSTICE = 11.3

# Rounding moves the best reference minute by no more than this.
_SEARCH = 5


class SolarDay(NamedTuple):
    """The sun on one day, in minutes."""

    noon: int
    # From noon to sunset.
    half: int


def _round(value: float) -> int:
    """Round halves up, unlike round()."""
    return math.floor(value + 0.5)


@cache
def _noon_shift(day: int) -> int:
    """Return by how many minutes solar noon is late on a day of the year."""
    angle = 2 * math.pi / _YEAR
    return _round(
        8 * math.sin(angle * day)
        + 10 * math.sin(2 * angle * (day + _DAYS_SINCE_SOLSTICE))
    )


@cache
def _declination_factor(day: int) -> int:
    """Return the scaled tangent of the declination on a day of the year."""
    since = (day - _REFERENCE_DAY) % 366
    # One quarter of a year is mirrored, and the last one is longer.
    if since <= 183:
        sign, quarter = 1, min(since, 183 - since)
    else:
        sign, quarter = -1, since - 183 if since <= 274 else 366 - since
    declination = math.asin(
        math.sin(_AXIAL_TILT) * math.sin(2 * math.pi * quarter / 365)
    )
    return sign * _round(_DECLINATION_SCALE * math.tan(declination))


def _latitude_factor(latitude: int) -> int:
    """Return the scaled tangent of the latitude."""
    clamped = min(abs(latitude), _MAX_LATITUDE)
    factor = _round(_LATITUDE_SCALE * math.tan(math.radians(clamped)))
    return factor if latitude >= 0 else -factor


@cache
def _half_day(product: int) -> int:
    """Return the minutes from noon to sunset, in steps of four."""
    minutes = 4 * _round(math.degrees(math.acos(abs(product) / _PRODUCT_SCALE)))
    return (minutes if product >= 0 else _NOON - minutes) + _REFRACTION


def solar_day(day: int, latitude: int, longitude: int, quarters: int) -> SolarDay:
    """Return the sun's times on a day of the year, as the blind sees them."""
    factor = _declination_factor(day) * _latitude_factor(latitude)
    return SolarDay(
        noon=_NOON + _noon_shift(day) + quarters * 15 - longitude * 4,
        half=_half_day(-factor >> _PRODUCT_SHIFT),
    )


def _scale(value: int, low: int, high: int, to_low: int, to_high: int) -> int:
    """Map a value from one range to another, dividing towards zero."""
    span = high - low
    scaled = (value - low) * (to_high - to_low) + (span >> 1)
    quotient = abs(scaled) // abs(span)
    return to_low + (quotient if (scaled < 0) == (span < 0) else -quotient)


def convert(minute: int, source: SolarDay, target: SolarDay) -> int:
    """Move a time to where the sun is in the same place on another day."""
    offset = minute - source.noon
    distance = abs(offset)
    beyond = distance - source.half
    if abs(beyond) <= _TWILIGHT:
        result = target.half + beyond
    elif beyond > 0:
        result = _scale(
            distance,
            source.half + _TWILIGHT,
            _NOON,
            target.half + _TWILIGHT,
            _NOON,
        )
    else:
        result = _scale(
            distance, 0, source.half - _TWILIGHT, 0, target.half - _TWILIGHT
        )
    return target.noon + (result if offset >= 0 else -result)


def nearest_longitude(longitude: int, quarters: int) -> int:
    """Return the longitude to give to the blind.

    A zone on the other side of the date line puts solar noon a day off, which the
    blind does not correct. A full turn, such as 188 instead of -172, does.
    """
    return longitude - 360 * _round((longitude * 4 - quarters * 15) / _DAY)


def _shift_days(days: Collection[int], shift: int) -> frozenset[int]:
    return frozenset((day + shift) % 7 for day in days)


class Place(NamedTuple):
    """A location as the blind knows it, with the offset in quarters of an hour."""

    latitude: int
    longitude: int
    quarters: int

    @property
    def reference(self) -> SolarDay:
        """The sun on the day that stored times refer to."""
        return solar_day(_REFERENCE_DAY, *self)

    def sun(self, on: date) -> SolarDay:
        """Return the sun on a date."""
        return solar_day(on.timetuple().tm_yday, *self)


def from_reference(
    minute: int,
    days: Collection[int],
    on: date,
    place: Place,
    dst_active: bool,
) -> tuple[time, frozenset[int]]:
    """Return when the blind runs an event on a date, and on which days."""
    shown = _shown(minute, days, on, place, _DST if dst_active else 0)
    shift, at = divmod(shown, _DAY)
    return time(at // 60, at % 60), _shift_days(days, shift)


def _shown(minute: int, days: Collection[int], on: date, place: Place, dst: int) -> int:
    """Return the minute on the date, plus a day for each day it runs late.

    An event can run on the day before or after the one it is stored for, so the
    one that runs on the date may belong to its neighbor.
    """
    results = {}
    for offset in (0, -1, 1):
        sun = place.sun(on + timedelta(days=offset))
        results[offset] = convert(minute, place.reference, sun) + dst
    # Close to midnight, two can run on the same date. Prefer one that is due.
    for offset in sorted(
        results, key=lambda offset: (on.isoweekday() + offset) % 7 not in days
    ):
        if 0 <= results[offset] + offset * _DAY < _DAY:
            return results[offset]
    # It moves across midnight right now, and skips the date.
    return results[0]


def to_reference(
    at: time,
    days: Collection[int],
    on: date,
    place: Place,
    dst_active: bool,
) -> tuple[int, frozenset[int]]:
    """Return the minute and days to store for an event at a time on a date.

    The exact inverse is only an estimate, because of the rounding. The
    minutes around it are tried to find the one that is converted best.
    """
    dst = _DST if dst_active else 0
    wanted = at.hour * 60 + at.minute - dst
    _, _, _, minute, offset = min(_candidates(wanted, on, place))
    return minute, _shift_days(days, offset)


def days_for_reference(
    minute: int,
    at: time,
    days: Collection[int],
    on: date,
    place: Place,
    dst_active: bool,
) -> frozenset[int] | None:
    """Return the days to store if a stored minute gives this time, or None.

    Several minutes can give the same time today, but not all year. So a minute that
    is stored already is worth keeping.
    """
    for shift in (0, 1, -1):
        stored = _shift_days(days, shift)
        if from_reference(minute, stored, on, place, dst_active) == (
            at,
            frozenset(days),
        ):
            return stored
    return None


def _candidates(
    wanted: int, on: date, place: Place
) -> Iterator[tuple[int, int, int, int, int]]:
    """Yield error, day distance, distance to the estimate, minute and day offset."""
    reference = place.reference
    for offset in (0, 1, -1):
        sun = place.sun(on + timedelta(days=offset))
        target = wanted - offset * _DAY
        estimate = convert(target, sun, reference)
        # Always offer a minute, even for an estimate outside the day.
        middle = min(max(estimate, 0), _DAY - 1)
        for minute in range(max(middle - _SEARCH, 0), min(middle + _SEARCH + 1, _DAY)):
            yield (
                abs(convert(minute, reference, sun) - target),
                abs(offset),
                abs(minute - estimate),
                minute,
                offset,
            )
