"""Brings the clock and the settings of a blind in order while it is connected."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from .clock import ClockUpdate, encode_clock
from .codecs import is_blank
from .const import CHAR_CLOCK, CHAR_LOCATION, StatusFlag
from .models import ClockResult
from .schedule import is_near_event
from .session import Session
from .settings import ENERGY, KINDS, SCHEDULE, RecordType, Settings, review

# How long to stay away from an event. The blind's clock drifts between two updates.
EVENT_MARGIN = timedelta(minutes=3)


@dataclass(frozen=True, slots=True)
class SettingsAccess:
    """Where the settings are kept.

    They are loaded only once connected, and saved after every single step. A plan
    made earlier could undo what another command has done meanwhile.
    """

    load: Callable[[], Settings]
    save: Callable[[Settings], None]
    # What to set the clock to, or None if we do not know the right time.
    clock: Callable[[], ClockUpdate | None]
    clock_written: Callable[[ClockUpdate], None]
    # Old blinds do not have energy savings.
    has_energy: Callable[[], bool]


async def write_record(
    session: Session,
    access: SettingsAccess,
    kind: RecordType,
    data: bytes,
    current: bytes | None,
) -> None:
    """Replace what is on the blind now. Remembers that even if the link is lost."""
    settings = access.load()
    access.save(settings.put(kind, settings.get(kind).sending(data, current)))
    await session.write_setting(kind.char, data)
    settings = access.load()
    access.save(settings.put(kind, settings.get(kind).confirmed(data)))


async def read_records(
    session: Session, access: SettingsAccess, just_written: RecordType | None = None
) -> dict[RecordType, bytes]:
    """Read the settings, except for one that has just been written."""
    return {
        kind: kind.trim(await session.read(kind.char))
        for kind in KINDS
        if kind is not just_written and (kind is not ENERGY or access.has_energy())
    }


async def synchronize(
    session: Session,
    access: SettingsAccess,
    read: Mapping[RecordType, bytes],
    may_write: Callable[[bool], bool],
) -> ClockResult:
    """Repair the settings and set the clock, as far as necessary."""
    # Later than the reading, because a blind that just started reports old flags.
    status = session.status
    clock_runs = StatusFlag.CLOCK_VALID in status
    clock = access.clock()
    before = access.load()
    plan = review(
        before,
        read,
        clock_runs=clock_runs,
        energy_acted=bool(
            status
            & (StatusFlag.ENERGY_SAVINGS_ACTIVE | StatusFlag.ENERGY_SAVINGS_MOVED)
        ),
        now=datetime.now(UTC) if clock is None else clock.now(),
    )
    if clock is None:
        # An answer could not be carried out, so do not ask.
        access.save(_without_new_questions(plan.settings, before))
    else:
        access.save(plan.settings)
    if plan.blocked:
        return ClockResult.UNCHANGED if clock is None else ClockResult.BLOCKED
    writes = list(plan.writes)
    sets_clock = clock is not None and (not clock_runs or clock.due)
    if not (writes or sets_clock) or not may_write(clock_runs):
        return ClockResult.UNCHANGED
    schedule = read.get(SCHEDULE) or plan.settings.schedule.latest
    if (
        clock is not None
        and clock_runs
        and schedule is not None
        and SCHEDULE.is_valid(schedule)
        and is_near_event(schedule, clock, EVENT_MARGIN)
    ):
        return ClockResult.POSTPONED
    energy = plan.settings.energy
    if (
        sets_clock
        # If it was written just now, the blind may have restarted right after that.
        and (ENERGY in read or not clock_runs)
        and energy.ours is not None
        and energy.latest == energy.ours
        and ENERGY.is_active(energy.ours)
    ):
        # The motor controller forgets it in a reset, which nothing reveals if the
        # app has set the clock since. Sending it again does not move the blind.
        writes.append((ENERGY, energy.ours))
    for kind, data in writes:
        await write_record(session, access, kind, data, read.get(kind))
    if clock is None or not sets_clock:
        return ClockResult.UNCHANGED
    await _write_clock(session, clock)
    access.save(replace(access.load(), clock_known=True))
    access.clock_written(clock)
    return ClockResult.WRITTEN


def _without_new_questions(settings: Settings, before: Settings) -> Settings:
    for kind in KINDS:
        record = settings.get(kind)
        if record.asked != before.get(kind).asked:
            settings = settings.put(kind, record.ask(None))
    return settings


async def _write_clock(session: Session, clock: ClockUpdate) -> None:
    """Write the clock last, because only that starts the blind's settings."""
    location = clock.location
    if not clock.has_coordinates:
        known = await session.read(CHAR_LOCATION)
        if len(known) == len(location) and not is_blank(known):
            location = location[:8] + known[8:11] + location[11:]
    await session.write_setting(CHAR_LOCATION, location)
    await session.write_setting(
        CHAR_CLOCK, encode_clock(clock.now(), clock.standard_offset)
    )
