"""Tests for the clock and daylight saving time."""

from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

import pytest

from custom_components.mysmartblinds.blind.clock import (
    encode_clock,
    encode_location,
    is_due,
    is_trusted,
    make_location,
    zone_rules,
)
from custom_components.mysmartblinds.blind.exceptions import BlindValueError
from custom_components.mysmartblinds.blind.models import DstChange, Location

NEW_YORK = ZoneInfo("America/New_York")
WINTER = datetime(2026, 12, 23, 17, tzinfo=UTC)
SUMMER = datetime(2026, 7, 1, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        (datetime(2026, 12, 23, 14, 5, 30), "2D141A0C171E"),
        (datetime(2026, 7, 5, 1, 30, 15), "1E001A07058F"),
        # Midnight in summer is still the day before in standard time.
        (datetime(2026, 7, 5, 0, 30, 15), "42271A07048F"),
    ],
)
def test_clock(local: datetime, expected: str) -> None:
    """The vectors of PROTOCOL.md section 9."""
    now = local.replace(tzinfo=NEW_YORK)
    offset = zone_rules(NEW_YORK, now).standard_offset
    assert encode_clock(now, offset).hex().upper() == expected


@pytest.mark.parametrize("now", [WINTER, SUMMER])
@pytest.mark.parametrize(
    ("zone", "hours", "start", "end"),
    [
        # The hour is the local time right after the change.
        ("America/New_York", -5, (3, 3), (11, 1)),
        ("Europe/Helsinki", 2, (3, 4), (10, 3)),
        ("Australia/Sydney", 10, (10, 3), (4, 2)),
        ("Australia/Lord_Howe", 10.5, (10, 2), (4, 1)),
        # Winter time is the exception by law, but not for the blind.
        ("Europe/Dublin", 0, (3, 2), (10, 1)),
        ("America/Phoenix", -7, None, None),
        ("Asia/Kolkata", 5.5, None, None),
        ("Asia/Kathmandu", 5.75, None, None),
        ("UTC", 0, None, None),
    ],
)
def test_zone_rules(
    zone: str,
    hours: float,
    start: tuple[int, int] | None,
    end: tuple[int, int] | None,
    now: datetime,
) -> None:
    """The result does not depend on the time of year."""
    rules = zone_rules(ZoneInfo(zone), now)
    assert rules.standard_offset == timedelta(hours=hours)
    for change, expected in ((rules.dst_start, start), (rules.dst_end, end)):
        assert (change and (change.month, change.hour)) == expected


def test_every_day_of_a_year_has_consistent_rules() -> None:
    """No day, including those of the changes, confuses the search."""
    for day in range(366):
        now = datetime(2026, 1, 1, 6, 59, 59, tzinfo=UTC) + timedelta(days=day)
        rules = zone_rules(NEW_YORK, now)
        assert rules.standard_offset == timedelta(hours=-5), now
        assert rules.dst_start is not None
        assert rules.dst_end is not None
        assert rules.dst_start.month == 3
        assert rules.dst_end.month == 11


class _Unusable(tzinfo):
    def utcoffset(self, _: datetime | None) -> None:
        return None

    dst = tzname = utcoffset

    def fromutc(self, moment: datetime) -> datetime:
        return moment


def test_missing_time_zones() -> None:
    """A naive time is a bug in the caller."""
    naive = datetime(2026, 1, 1)
    with pytest.raises(BlindValueError):
        zone_rules(NEW_YORK, naive)
    with pytest.raises(BlindValueError):
        encode_clock(naive, timedelta())
    with pytest.raises(BlindValueError):
        zone_rules(_Unusable(), WINTER)
    with pytest.raises(BlindValueError, match="year"):
        encode_clock(datetime(1999, 1, 1, tzinfo=UTC), timedelta())


@pytest.mark.parametrize(
    ("zone", "latitude", "longitude", "expected"),
    [
        ("America/New_York", 40.4, -74.2, "03000E030B00070128B6FFEC"),
        ("America/Phoenix", 33.4, -112.1, "00000000000000002190FFE4"),
        # Beyond the date line, or the blind would be wrong about noon.
        ("Pacific/Apia", -13.8, -171.8, "0000000000000000F2BC0034"),
    ],
)
def test_location(zone: str, latitude: float, longitude: float, expected: str) -> None:
    """The vectors of PROTOCOL.md section 10."""
    rules = zone_rules(ZoneInfo(zone), WINTER)
    location = make_location(latitude, longitude, rules)
    assert encode_location(location).hex().upper() == expected


@pytest.mark.parametrize(
    "location",
    [
        Location(91, 0, 0),
        Location(0, -361, 0),
        Location(0, 0, 7),
        Location(0, 0, 0, dst_start=DstChange(3, 8, 3)),
    ],
)
def test_invalid_location(location: Location) -> None:
    """Values the blind cannot represent are refused."""
    with pytest.raises(BlindValueError):
        encode_location(location)


@pytest.mark.parametrize(
    ("now", "contact", "expected"),
    [
        (datetime(2025, 12, 31, tzinfo=UTC), None, False),
        (WINTER, None, True),
        (WINTER, WINTER - timedelta(days=900), True),
        (WINTER, WINTER + timedelta(minutes=59), True),
        (WINTER, WINTER + timedelta(minutes=61), False),
    ],
)
def test_untrusted_time(
    now: datetime, contact: datetime | None, expected: bool
) -> None:
    """A computer that starts in the past must not pass that on."""
    assert is_trusted(now, contact) is expected


LOCATION_SENT = b"location"


@pytest.mark.parametrize(
    ("now", "set_at", "sent", "expected"),
    [
        (WINTER, None, LOCATION_SENT, True),
        (WINTER, WINTER, None, True),
        (WINTER, WINTER, b"another", True),
        (WINTER, WINTER, LOCATION_SENT, False),
        (WINTER, WINTER - timedelta(days=6, hours=23), LOCATION_SENT, False),
        (WINTER, WINTER - timedelta(days=7), LOCATION_SENT, True),
        (WINTER, WINTER + timedelta(minutes=1), LOCATION_SENT, True),
        # Daylight saving time ended on November 1 at 6:00 UTC.
        (
            datetime(2026, 11, 1, 7, tzinfo=UTC),
            datetime(2026, 11, 1, 5, tzinfo=UTC),
            LOCATION_SENT,
            True,
        ),
        (
            datetime(2026, 11, 1, 9, tzinfo=UTC),
            datetime(2026, 11, 1, 7, tzinfo=UTC),
            LOCATION_SENT,
            False,
        ),
    ],
)
def test_when_the_clock_is_due(
    now: datetime, set_at: datetime | None, sent: bytes | None, expected: bool
) -> None:
    """Once a week, and whenever something changed."""
    assert is_due(now.astimezone(NEW_YORK), set_at, LOCATION_SENT, sent) is expected
