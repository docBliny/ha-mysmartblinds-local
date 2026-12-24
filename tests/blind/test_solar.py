"""Tests for the conversion of events that follow the sun."""

from dataclasses import replace
from datetime import date, time, timedelta
import random

import pytest

from custom_components.mysmartblinds.blind import solar
from custom_components.mysmartblinds.blind.models import ScheduleEvent, Weekday
from custom_components.mysmartblinds.blind.schedule import shown_event, stored_events
from custom_components.mysmartblinds.blind.solar import Place

NEW_YORK = Place(40, -74, -20)
EVERY_DAY = frozenset(range(7))
WEDNESDAY = frozenset({3})
# A Wednesday.
WINTER = date(2026, 12, 23)


def _minutes(at: time) -> int:
    return at.hour * 60 + at.minute


def _apart(first: time, second: time) -> int:
    difference = abs(_minutes(first) - _minutes(second))
    return min(difference, 24 * 60 - difference)


def _random_place(rng: random.Random, most: int = 66) -> Place:
    quarters = rng.randint(-48, 56)
    return Place(
        rng.randint(-most, most),
        round(quarters * 3.75) + rng.randint(-45, 45),
        quarters,
    )


# Noon, and noon to sunset, in minutes.
@pytest.mark.parametrize(
    ("day", "place", "expected"),
    [
        (80, NEW_YORK, (724, 365)),
        (357, NEW_YORK, (716, 281)),
        # A half-hour zone, and an offset of 45 minutes.
        (174, (28, 77, 22), (744, 417)),
        (355, (28, 84, 23), (728, 313)),
        # The longest and shortest days, and latitudes beyond the limit.
        (172, (66, 25, 8), (742, 677)),
        (355, (66, 25, 8), (739, 61)),
        (172, (90, 25, 8), (742, 677)),
        (172, (-90, 25, 8), (742, 61)),
        # The last day of a leap year.
        (366, (0, 0, 0), (724, 365)),
    ],
)
def test_solar_day(
    day: int, place: tuple[int, int, int], expected: tuple[int, int]
) -> None:
    """Known days and places, including the limits."""
    assert solar.solar_day(day, *place) == expected


def test_known_event() -> None:
    """Seven minutes before sunset stays seven minutes before sunset."""
    stored = solar.to_reference(time(16, 30), EVERY_DAY, WINTER, NEW_YORK, False)
    assert stored == (1082, EVERY_DAY)
    assert solar.from_reference(*stored, date(2026, 3, 21), NEW_YORK, False) == (
        time(18, 2),
        EVERY_DAY,
    )


def test_daylight_saving_time() -> None:
    """The stored minute is in standard time."""
    summer = date(2026, 7, 1)
    assert solar.to_reference(
        time(20, 0), WEDNESDAY, summer, NEW_YORK, True
    ) == solar.to_reference(time(19, 0), WEDNESDAY, summer, NEW_YORK, False)


@pytest.mark.parametrize("dst", [False, True])
def test_random_events(dst: bool) -> None:
    """The blind runs an event within a minute, and reading it back is stable."""
    rng = random.Random(1)
    for _ in range(5000):
        place = _random_place(rng)
        on = date(2024, 1, 1) + timedelta(days=rng.randrange(4 * 366))
        minute = rng.randrange(15, 24 * 60 - 15)
        at = time(minute // 60, minute % 60)
        days = frozenset({on.isoweekday() % 7})

        stored = solar.to_reference(at, days, on, place, dst)
        shown = solar.from_reference(*stored, on, place, dst)

        assert 0 <= stored[0] < 24 * 60
        assert _apart(shown[0], at) <= 1
        assert shown[1] == days
        again = solar.to_reference(*shown, on, place, dst)
        assert solar.from_reference(*again, on, place, dst) == shown


def test_midnight_moves_the_days() -> None:
    """An event can be stored for another day than the one it runs on."""
    place = NEW_YORK
    summer = date(2026, 7, 1)
    at = time(0, 30)
    stored = solar.to_reference(at, WEDNESDAY, summer, place, True)
    assert stored[1] == frozenset({2})
    assert solar.from_reference(*stored, summer, place, True) == (at, WEDNESDAY)


def test_skipping_a_date() -> None:
    """An event that moves across midnight still has a time on every date."""
    rng = random.Random(2)
    for _ in range(5000):
        place = _random_place(rng)
        on = date(2027, 1, 1) + timedelta(days=rng.randrange(365))
        minute = rng.choice([0, 1, 2, 1437, 1438, 1439])
        at, days = solar.from_reference(minute, EVERY_DAY, on, place, False)
        assert days == EVERY_DAY
        stored = solar.to_reference(at, days, on, place, False)
        shown = solar.from_reference(*stored, on, place, False)[0]
        assert _apart(shown, at) <= 15


def _event(
    at: time, days: frozenset[int] = EVERY_DAY, *, angle: int = 0
) -> ScheduleEvent:
    return ScheduleEvent(
        at=at, days=frozenset(map(Weekday, days)), angle=angle, follow_sun=True
    )


def test_stored_events_do_not_drift() -> None:
    """Reading and writing a schedule every day for a year changes nothing."""
    rng = random.Random(3)
    for _ in range(20):
        place = _random_place(rng)
        events = [
            _event(
                time(*divmod(rng.randrange(24 * 60), 60)),
                frozenset(rng.sample(range(7), rng.randint(1, 7))),
                angle=rng.randrange(0, 201, 50),
            )
            for _ in range(4)
        ]
        for day in range(0, 365, 3):
            on = date(2027, 1, 1) + timedelta(days=day)
            shown = [shown_event(event, on, place, False) for event in events]
            assert stored_events(shown, on, place, False, events) == events


def test_events_that_look_the_same_stay_apart() -> None:
    """In the far north, all of them run at noon in December."""
    place = solar.Place(66, 26, 8)
    autumn, winter = date(2026, 9, 20), date(2026, 12, 23)

    def store(*events: ScheduleEvent) -> list[ScheduleEvent]:
        return stored_events(events, winter, place, False, stored)

    def show(on: date, *events: ScheduleEvent) -> list[tuple[time, int]]:
        shown = [shown_event(event, on, place, False) for event in events]
        return [(event.at, event.angle) for event in shown]

    wanted = [_event(time(9), angle=100), _event(time(9, 30), angle=160)]
    stored = stored_events(wanted, autumn, place, False)
    assert show(autumn, *stored) == [(time(9), 100), (time(9, 30), 160)]
    today = [shown_event(event, winter, place, False) for event in stored]
    assert today[0].at == today[1].at
    # Deleting the first one must not give its time to the second.
    assert store(today[1]) == stored[1:]
    # Neither may changing the order, the angle or the days.
    assert store(*reversed(today)) == stored[::-1]
    changed = replace(today[1], angle=20, days=today[1].days - {Weekday.SUNDAY})
    assert show(autumn, *store(today[0], changed)) == [
        (time(9), 100),
        (time(9, 30), 20),
    ]
    # A copy runs together with the original.
    copy = replace(today[0], angle=20)
    assert show(autumn, *store(*today, copy))[2][0] in (time(9), time(9, 30))
    # An angle from the app is not always a whole percent.
    stored = [replace(event, angle=event.angle - 1) for event in stored]
    assert [event.at for event in store(today[1], today[0])] == [
        stored[1].at,
        stored[0].at,
    ]


@pytest.mark.parametrize(
    ("longitude", "quarters", "expected"),
    [
        (-74, -20, -74),
        (-172, 52, 188),
        (-177, 51, 183),
        (173, -40, -187),
        (175, 48, 175),
    ],
)
def test_nearest_longitude(longitude: int, quarters: int, expected: int) -> None:
    """A place across the date line gets its noon back at midday."""
    nearest = solar.nearest_longitude(longitude, quarters)
    assert nearest == expected
    assert 500 < solar.solar_day(80, 0, nearest, quarters).noon < 940


def test_every_day_length_can_be_converted() -> None:
    """No day length makes a range empty, which would divide by zero."""
    lengths = {
        solar.solar_day(day, latitude, 0, 0).half
        for day in range(1, 367)
        for latitude in range(-90, 91)
    }
    assert not lengths & {60, 660}
