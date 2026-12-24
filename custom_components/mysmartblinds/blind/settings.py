"""Decides what should happen to the settings that are stored on a blind.

A blind has two records: its schedule and its energy savings. Both can also be
changed by the app, and a blind that loses power forgets some of them. These rules
keep three promises:

- What the user set last is what runs, even after the blind was reset.
- Old settings never start running unasked.
- A change made in the app is kept.

The timestamp of a record only serves to recognize it. Which of two is newer says
nothing, because the clocks of phones and of Home Assistant can be wrong.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self

from .codecs import (
    ENERGY_THRESHOLD_MAX,
    ENERGY_THRESHOLD_MIN,
    decode_energy,
    encode_energy,
    encode_timestamp,
    is_energy_enabled,
    is_never_saved,
    trim_energy,
    without_energy_savings,
)
from .const import CHAR_ENERGY, CHAR_SCHEDULE
from .exceptions import BlindDataError
from .models import EnergyChange
from .schedule import (
    decode_schedule,
    encode_schedule,
    has_enabled_events,
    trim_schedule,
)

# Generous, because the copy that a phone still has may be the oldest of them.
_MAX_REPLACED = 500


class OldSettings(StrEnum):
    """What the user wants to do with settings from before Home Assistant."""

    KEEP = "keep"
    CLEAR = "clear"


@dataclass(frozen=True, slots=True)
class RecordType:
    """How to handle the bytes of one kind of record."""

    name: str
    char: str
    # Removes what does not belong to it. Raises if a part is missing.
    trim: Callable[[bytes], bytes]
    # Whether it would move the blind.
    is_active: Callable[[bytes], bool]
    is_valid: Callable[[bytes], bool]
    # Returns the same record without anything that moves the blind.
    clear: Callable[[bytes, datetime], bytes]


def _clear_energy(data: bytes, saved_at: datetime) -> bytes:
    if is_never_saved(data):
        # What it contains makes no sense, so do not pass that on.
        return encode_energy(replace(decode_energy(data), enabled=False), saved_at)
    return without_energy_savings(data, saved_at)


def _is_valid_schedule(data: bytes) -> bool:
    try:
        decode_schedule(data)
    except BlindDataError:
        return False
    return True


SCHEDULE = RecordType(
    name="schedule",
    char=CHAR_SCHEDULE,
    trim=trim_schedule,
    is_active=has_enabled_events,
    is_valid=_is_valid_schedule,
    clear=lambda _, saved_at: encode_schedule((), saved_at),
)
ENERGY = RecordType(
    name="energy",
    char=CHAR_ENERGY,
    trim=trim_energy,
    is_active=is_energy_enabled,
    is_valid=lambda _: True,
    clear=_clear_energy,
)


def _token(data: bytes) -> bytes:
    return data[:4]


def _add_tokens(tokens: tuple[bytes, ...], *records: bytes | None) -> tuple[bytes, ...]:
    """Remember the timestamps of more records, but not of too many."""
    new = [
        _token(data)
        for data in records
        if data is not None and not is_never_saved(data)
    ]
    # One that shows up again counts as recent.
    old = (token for token in tokens if token not in new)
    return tuple(dict.fromkeys((*old, *new)))[-_MAX_REPLACED:]


@dataclass(frozen=True, slots=True)
class SettingsRecord:
    """What is known about one record."""

    # What the blind had when it was last read or written.
    latest: bytes | None = None
    # What it should have: written by Home Assistant, or known to be in use.
    ours: bytes | None = None
    # What was sent without learning whether it arrived.
    pending: bytes | None = None
    # What the blind had right before that.
    overwriting: bytes | None = None
    # The timestamps of what Home Assistant overwrote. The app brings its old copy
    # back when it opens a room, and so does a blind that lost power too early.
    replaced: tuple[bytes, ...] = ()
    # What the user has to decide about. The answer counts for nothing else.
    asked: bytes | None = None
    answer: OldSettings | None = None

    def sending(self, data: bytes, current: bytes | None) -> Self:
        """Return the record right before this data replaces the current data."""
        if self.pending is None:
            return replace(self, pending=data, overwriting=current)
        if data == self.pending:
            # Trying again. What it overwrites may be gone from the blind already.
            return self
        replaced = self.replaced
        if current is not None and _token(current) == _token(self.pending):
            # The previous one did arrive after all.
            replaced = _add_tokens(replaced, self.overwriting)
        return replace(self, pending=data, overwriting=current, replaced=replaced)

    def confirmed(self, data: bytes) -> SettingsRecord:
        """Return the record after the blind has acknowledged this data."""
        replaced = _add_tokens(self.replaced, self.overwriting, self.ours)
        return SettingsRecord(
            latest=data,
            ours=data,
            replaced=tuple(token for token in replaced if token != _token(data)),
        )

    @property
    def is_open(self) -> bool:
        """Return whether the user still has to decide about this."""
        return self.asked is not None and self.answer is None

    def ask(self, data: bytes | None) -> Self:
        """Return the record with another question, or with none."""
        if data is not None and data == self.asked:
            return self
        return replace(self, asked=data, answer=None)

    def is_ours(self, data: bytes) -> bool:
        """Return whether data that was read is our own.

        On the connection that wrote a shorter schedule, the old events follow it.
        """
        return (
            self.ours is not None
            and _token(data) == _token(self.ours)
            and data.startswith(self.ours)
        )

    def new_timestamp(self, now: datetime, current: bytes) -> datetime:
        """Return a time for a new record that no other one has."""
        known = {current, self.ours, self.pending} - {None}
        taken = {*self.replaced, *(_token(data) for data in known if data)}
        while encode_timestamp(now) in taken:
            now += timedelta(seconds=1)
        return now


@dataclass(frozen=True, slots=True)
class Settings:
    """What is known about the settings of a blind."""

    schedule: SettingsRecord = SettingsRecord()
    energy: SettingsRecord = SettingsRecord()
    # Whether the clock has run before, so that only a reset can have stopped it.
    clock_known: bool = False

    @property
    def question(self) -> bool:
        """Return whether the user has to decide about old settings."""
        return any(self.get(kind).is_open for kind in KINDS)

    @property
    def has_answer(self) -> bool:
        """Return whether a decision still has to be carried out."""
        return any(self.get(kind).answer is not None for kind in KINDS)

    def answered(self, answer: OldSettings) -> Self:
        """Return the settings with the decision of the user."""
        result = self
        for kind in KINDS:
            if (record := self.get(kind)).is_open:
                result = result.put(kind, replace(record, answer=answer))
        return result

    def get(self, kind: RecordType) -> SettingsRecord:
        """Return one record."""
        return self.schedule if kind is SCHEDULE else self.energy

    def put(self, kind: RecordType, record: SettingsRecord) -> Self:
        """Replace one record."""
        if kind is SCHEDULE:
            return replace(self, schedule=record)
        return replace(self, energy=record)

    def energy_is_in_use(self, clock_runs: bool) -> bool:
        """Return whether energy savings do what the blind has stored.

        After a reset it still shows the old record, but no longer follows it.
        """
        latest, asked = self.energy.latest, self.energy.asked
        return latest is not None and (
            latest == self.energy.ours or (clock_runs and latest != asked)
        )


KINDS = (SCHEDULE, ENERGY)


@dataclass(frozen=True, slots=True)
class _Verdict:
    record: SettingsRecord
    # What to write, if the blind has something else than it should.
    write: bytes | None = None


@dataclass(frozen=True, slots=True)
class Review:
    """What follows from reading a blind."""

    settings: Settings
    writes: tuple[tuple[RecordType, bytes], ...]
    # Whether setting the clock would start something the user has to decide about.
    blocked: bool


def review(
    settings: Settings,
    read: Mapping[RecordType, bytes],
    *,
    clock_runs: bool,
    energy_acted: bool,
    now: datetime,
) -> Review:
    """Compare what is on the blind with what should be there.

    Energy savings that have reacted to the temperature are certainly in use.
    """
    result = replace(settings, clock_known=settings.clock_known or clock_runs)
    writes: list[tuple[RecordType, bytes]] = []
    blocked = False
    for kind, data in read.items():
        verdict = _judge(kind, settings, data, clock_runs, energy_acted, now)
        result = result.put(kind, verdict.record)
        if verdict.write is not None:
            writes.append((kind, verdict.write))
        elif verdict.record.is_open and not result.clock_known:
            blocked = True
    return Review(
        settings=result,
        writes=() if blocked else tuple(writes),
        blocked=blocked,
    )


def _judge(
    kind: RecordType,
    settings: Settings,
    data: bytes,
    clock_runs: bool,
    energy_acted: bool,
    now: datetime,
) -> _Verdict:
    """Decide about one record. The first rule that applies counts."""
    record = settings.get(kind)
    seen = replace(record, latest=data)
    if (pending := record.pending) is not None:
        if _token(data) == _token(pending):
            # It arrived, but perhaps only in part, or not at the motor controller.
            return _Verdict(seen, write=pending)
        seen = replace(seen, pending=None, overwriting=None)
    unused = is_never_saved(data)
    if (ours := record.ours) is not None:
        if record.is_ours(data):
            return _Verdict(replace(seen, latest=ours).ask(None))
        if (
            unused
            or _token(data) in (_token(ours), *record.replaced)
            or not kind.is_valid(data)
        ):
            return _Verdict(seen.ask(None), write=ours)
    if unused:
        # A physical reset deletes the settings only after the motor controller got a
        # copy of them, which would run as soon as the clock is set.
        return _Verdict(
            seen.ask(None), write=kind.clear(data, record.new_timestamp(now, data))
        )
    adopted = _Verdict(
        replace(seen, ours=data if kind.is_valid(data) else None).ask(None)
    )
    if not kind.is_active(data):
        return adopted
    if data == record.asked and record.answer is OldSettings.KEEP:
        # After a reset, the Bluetooth chip passes on only the schedule by itself.
        return adopted if kind is SCHEDULE else _Verdict(seen, write=data)
    if data == record.asked and record.answer is OldSettings.CLEAR:
        return _Verdict(seen, write=kind.clear(data, record.new_timestamp(now, data)))
    if kind is SCHEDULE:
        is_used = clock_runs or settings.clock_known
    else:
        # The clock may have been set after a reset without energy savings.
        is_used = clock_runs and (
            energy_acted or (record.latest is not None and record.latest != data)
        )
    if is_used:
        return adopted
    if clock_runs and data != record.asked:
        # It probably runs, so there is nothing to decide.
        return _Verdict(seen.ask(None))
    return _Verdict(seen.ask(data))


def changed_energy(
    change: EnergyChange,
    settings: Settings,
    data: bytes,
    *,
    clock_runs: bool,
    now: datetime,
) -> bytes:
    """Apply a change to what the blind should have.

    Old energy savings that are not in use stay off, unless this switches them on.
    """
    record = settings.energy
    write = _judge(ENERGY, settings, data, clock_runs, False, now).write
    base = data if write is None else write
    in_use = (
        write is not None
        or record.is_ours(data)
        or (clock_runs and data != record.asked)
    )
    current = decode_energy(base)
    enabled = current.enabled and in_use if change.enabled is None else change.enabled
    threshold = current.threshold if change.threshold is None else change.threshold
    result = replace(
        current,
        enabled=enabled,
        resume=current.resume if change.resume is None else change.resume,
        threshold=min(max(threshold, ENERGY_THRESHOLD_MIN), ENERGY_THRESHOLD_MAX),
        energy_angle=current.energy_angle
        if change.energy_angle is None
        else change.energy_angle,
    )
    return encode_energy(result, record.new_timestamp(now, data))
