"""Tests for the rules about what should be stored on a blind."""

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from custom_components.mysmartblinds.blind.codecs import (
    decode_energy,
    decode_timestamp,
    without_energy_savings,
)
from custom_components.mysmartblinds.blind.models import EnergyChange
from custom_components.mysmartblinds.blind.schedule import encode_schedule
from custom_components.mysmartblinds.blind.settings import (
    ENERGY,
    KINDS,
    SCHEDULE,
    OldSettings,
    RecordType,
    Review,
    Settings,
    SettingsRecord,
    changed_energy,
    review,
)

from .simulator import (
    ENERGY as ENERGY_ON,
    KEPT_SCHEDULE,
    LOCAL_TIME,
    SCHEDULE as OLD_SCHEDULE,
    UNUSED_ENERGY,
)

OLD_SCHEDULE = SCHEDULE.trim(OLD_SCHEDULE)
UNUSED_SCHEDULE = b"\xff" * 4
DISABLED_SCHEDULE = bytes.fromhex("40EFDB30C2013E64")
# At minute 1986, and with an angle that does not exist.
BROKEN_SCHEDULE = bytes.fromhex("41EFDB30C207BEFF")
ENERGY_OFF = without_energy_savings(ENERGY_ON, LOCAL_TIME)
OTHER_ENERGY = bytes.fromhex("41EFDB3064C84A01C8031E00")
ACTIVE = {SCHEDULE: OLD_SCHEDULE, ENERGY: ENERGY_ON}
OURS = {SCHEDULE: KEPT_SCHEDULE, ENERGY: OTHER_ENERGY}
UNUSED = {SCHEDULE: UNUSED_SCHEDULE, ENERGY: UNUSED_ENERGY}


def look(
    kind: RecordType,
    data: bytes,
    record: SettingsRecord | None = None,
    *,
    clock_runs: bool = False,
    acted: bool = False,
    known: bool = False,
) -> Review:
    """Review one record."""
    return review(
        Settings(clock_known=known).put(kind, record or SettingsRecord()),
        {kind: data},
        clock_runs=clock_runs,
        energy_acted=acted,
        now=LOCAL_TIME,
    )


def write(record: SettingsRecord, data: bytes) -> SettingsRecord:
    """Write a record successfully."""
    return record.sending(data, record.latest).confirmed(data)


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
@pytest.mark.parametrize("clock_runs", [False, True])
def test_blind_without_settings(kind: RecordType, clock_runs: bool) -> None:
    """After a reset, only the motor controller may still have old ones."""
    result = look(kind, UNUSED[kind], clock_runs=clock_runs)
    assert not result.blocked
    ((_, written),) = result.writes
    assert not kind.is_active(written)
    assert decode_timestamp(written) == LOCAL_TIME
    assert result.settings.get(kind).ours is None
    assert result.settings.clock_known is clock_runs
    # Once is enough.
    record = write(result.settings.get(kind), written)
    assert not record.replaced
    assert not look(kind, written, record, clock_runs=clock_runs).writes


def test_values_without_sense_are_not_passed_on() -> None:
    """Defaults take their place."""
    ((_, written),) = look(ENERGY, UNUSED_ENERGY).writes
    assert written[4:] == bytes.fromhex("64C84001C8021E00")


@pytest.mark.parametrize(
    ("kind", "data"), [(SCHEDULE, DISABLED_SCHEDULE), (ENERGY, ENERGY_OFF)]
)
def test_harmless_settings_are_kept(kind: RecordType, data: bytes) -> None:
    """They would not move the blind."""
    result = look(kind, data)
    assert not result.writes
    assert not result.blocked
    assert result.settings.get(kind).ours == data


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
def test_old_settings_raise_a_question(kind: RecordType) -> None:
    """The clock may have never run, so nobody knows how old they are."""
    result = look(kind, ACTIVE[kind])
    assert result.blocked
    assert result.settings.question
    assert result.settings.get(kind).asked == ACTIVE[kind]
    assert result.settings.get(kind).ours is None


@pytest.mark.parametrize("clock_runs", [False, True])
def test_known_schedule_is_in_use(clock_runs: bool) -> None:
    """If the clock ran before, so did the schedule."""
    result = look(SCHEDULE, OLD_SCHEDULE, clock_runs=clock_runs, known=True)
    assert not result.blocked
    assert not result.writes
    assert result.settings.schedule.ours == OLD_SCHEDULE


def test_running_clock_proves_nothing_about_energy_savings() -> None:
    """The app may have set the clock after a reset that switched them off."""
    result = look(ENERGY, ENERGY_ON, clock_runs=True)
    assert result.settings.energy.ours is None
    assert not result.settings.question
    # Until then, believe the blind.
    assert result.settings.energy_is_in_use(clock_runs=True)
    # After a reset, they are certainly off. The schedule need not wait for that.
    result = look(ENERGY, ENERGY_ON, result.settings.energy, known=True)
    assert not result.blocked
    assert not result.writes
    assert result.settings.question
    assert not result.settings.energy_is_in_use(clock_runs=False)
    # The next check changes nothing, now that the clock runs.
    again = look(ENERGY, ENERGY_ON, result.settings.energy, clock_runs=True)
    assert again.settings.question
    assert not again.settings.energy_is_in_use(clock_runs=True)


@pytest.mark.parametrize("asked", [None, ENERGY_ON])
def test_proof_that_energy_savings_are_in_use(asked: bytes | None) -> None:
    """Either they moved the blind, or someone has just changed them."""
    before = SettingsRecord(latest=ENERGY_ON, asked=asked)
    acted = look(ENERGY, ENERGY_ON, before, clock_runs=True, acted=True)
    assert acted.settings.energy.ours == ENERGY_ON
    changed = look(ENERGY, OTHER_ENERGY, before, clock_runs=True)
    assert changed.settings.energy.ours == OTHER_ENERGY
    assert not acted.settings.question
    assert not changed.settings.question
    # Without a clock, that would mean nothing.
    assert look(ENERGY, OTHER_ENERGY, before, known=True).settings.question


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
@pytest.mark.parametrize("clock_runs", [False, True])
@pytest.mark.parametrize("case", ["unused", "replaced", "damaged", "broken"])
def test_our_settings_come_back(kind: RecordType, clock_runs: bool, case: str) -> None:
    """The blind has something that nobody chose after ours."""
    ours = OURS[kind]
    data = {
        "unused": UNUSED[kind],
        "replaced": ACTIVE[kind],
        "damaged": ours[:4] + ACTIVE[kind][4:],
        "broken": BROKEN_SCHEDULE if kind is SCHEDULE else UNUSED_ENERGY,
    }[case]
    before = SettingsRecord(latest=ours, ours=ours, replaced=(ACTIVE[kind][:4],))
    result = look(kind, data, before, clock_runs=clock_runs)
    assert result.writes == ((kind, ours),)
    assert not result.settings.question
    after = write(result.settings.get(kind), ours)
    assert after.ours == after.latest == ours
    # Writing it again and again would drain the battery.
    assert not look(kind, ours, after, clock_runs=clock_runs).writes


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
def test_changes_in_the_app_are_kept(kind: RecordType) -> None:
    """Any other timestamp is a new change, even if it seems to be older."""
    ours = OURS[kind]
    earlier = b"\x01\x00\x00\x00" + ACTIVE[kind][4:]
    result = look(kind, earlier, SettingsRecord(ours, ours), clock_runs=True)
    assert not result.writes
    assert result.settings.get(kind).ours == earlier


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
@pytest.mark.parametrize("clock_runs", [False, True])
def test_answers(kind: RecordType, clock_runs: bool) -> None:
    """They are carried out even if the app has set the clock meanwhile."""
    data = ACTIVE[kind]
    asked = SettingsRecord(latest=data, asked=data)
    keep = look(
        kind, data, replace(asked, answer=OldSettings.KEEP), clock_runs=clock_runs
    )
    assert not keep.blocked
    if kind is SCHEDULE:
        assert not keep.writes
        assert keep.settings.schedule.ours == data
        assert not keep.settings.has_answer
    else:
        # The motor controller does not know them.
        assert keep.writes == ((ENERGY, data),)
        # Not done yet.
        assert keep.settings.energy.answer is OldSettings.KEEP
    clear = look(
        kind, data, replace(asked, answer=OldSettings.CLEAR), clock_runs=clock_runs
    )
    assert not clear.blocked
    ((_, written),) = clear.writes
    assert not kind.is_active(written)
    assert written[:4] != data[:4]
    assert clear.settings.get(kind).answer is OldSettings.CLEAR


@pytest.mark.parametrize("answer", list(OldSettings))
@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
def test_answer_counts_only_for_what_was_asked(
    kind: RecordType, answer: OldSettings
) -> None:
    """Otherwise, it could delete what the app has saved since."""
    before = SettingsRecord(latest=ACTIVE[kind], asked=ACTIVE[kind], answer=answer)
    result = look(kind, OURS[kind], before)
    assert result.blocked
    assert not result.writes
    assert result.settings.question
    assert result.settings.get(kind).asked == OURS[kind]


def test_another_question_does_not_undo_an_answer() -> None:
    """Only one of them has changed since the user was asked."""
    settings = Settings(
        schedule=SettingsRecord(asked=OLD_SCHEDULE),
        energy=SettingsRecord(asked=ENERGY_ON),
    ).answered(OldSettings.CLEAR)
    assert not settings.question
    result = review(
        settings,
        {SCHEDULE: OLD_SCHEDULE, ENERGY: OTHER_ENERGY},
        clock_runs=False,
        energy_acted=False,
        now=LOCAL_TIME,
    ).settings
    assert result.question
    result = result.answered(OldSettings.KEEP)
    assert result.schedule.answer is OldSettings.CLEAR
    assert result.energy.answer is OldSettings.KEEP


def test_both_records_are_judged_before_writing() -> None:
    """If one of them has to wait, the other one must not be changed either."""
    settings = Settings(
        schedule=SettingsRecord(ours=KEPT_SCHEDULE, replaced=(OLD_SCHEDULE[:4],))
    )
    result = review(
        settings, ACTIVE, clock_runs=False, energy_acted=False, now=LOCAL_TIME
    )
    assert result.blocked
    assert not result.writes


@pytest.mark.parametrize("arrived", [KEPT_SCHEDULE, KEPT_SCHEDULE[:4]])
def test_unconfirmed_write_is_repeated(arrived: bytes) -> None:
    """The Bluetooth chip may have it, but nobody knows about the other one."""
    before = SettingsRecord(latest=OLD_SCHEDULE, ours=OLD_SCHEDULE)
    result = look(
        SCHEDULE, arrived, before.sending(KEPT_SCHEDULE, OLD_SCHEDULE), clock_runs=True
    )
    assert result.writes == ((SCHEDULE, KEPT_SCHEDULE),)
    after = write(result.settings.schedule, KEPT_SCHEDULE)
    assert after.replaced == (OLD_SCHEDULE[:4],)


def test_write_that_never_arrived_is_forgotten() -> None:
    """The user has been told that it failed."""
    before = SettingsRecord(latest=OLD_SCHEDULE, ours=KEPT_SCHEDULE)
    sending = before.sending(BROKEN_SCHEDULE, OLD_SCHEDULE)
    result = look(SCHEDULE, OLD_SCHEDULE, sending, clock_runs=True)
    assert not result.writes
    record = result.settings.schedule
    assert (record.ours, record.pending) == (OLD_SCHEDULE, None)
    assert record.replaced == ()


@pytest.mark.parametrize("arrives", [False, True])
def test_two_unconfirmed_writes(arrives: bool) -> None:
    """The app may still bring back what the first one has overwritten."""
    record = SettingsRecord(latest=OLD_SCHEDULE, ours=OLD_SCHEDULE)
    first = DISABLED_SCHEDULE[:3] + b"\x31"
    record = record.sending(first, OLD_SCHEDULE)
    assert record.sending(first, OLD_SCHEDULE) == record
    if arrives:
        record = replace(record, latest=first)
    record = write(record, KEPT_SCHEDULE)
    assert (OLD_SCHEDULE[:4] in record.replaced) is True
    assert (b"\x40\xef\xdb\x31" in record.replaced) is arrives


def test_what_the_blind_had_is_remembered() -> None:
    """Any phone that has read it may bring it back after our changes."""
    first = DISABLED_SCHEDULE[:3] + b"\x31" + DISABLED_SCHEDULE[4:]
    record = SettingsRecord(latest=OLD_SCHEDULE).sending(first, OLD_SCHEDULE)
    # This one has arrived, but nobody knew.
    record = write(replace(record, latest=first), KEPT_SCHEDULE)
    assert OLD_SCHEDULE[:4] in record.replaced
    # Here, another phone has undone our last change already.
    third = KEPT_SCHEDULE[:3] + b"\x31" + KEPT_SCHEDULE[4:]
    record = write(SettingsRecord(latest=OLD_SCHEDULE, ours=KEPT_SCHEDULE), third)
    assert {OLD_SCHEDULE[:4], KEPT_SCHEDULE[:4]} <= set(record.replaced)


def test_interrupted_repair_does_not_hide_an_old_copy() -> None:
    """The app has brought it back, so it must not count as a new change."""
    before = SettingsRecord(
        latest=OLD_SCHEDULE, ours=KEPT_SCHEDULE, replaced=(OLD_SCHEDULE[:4],)
    )
    sending = before.sending(KEPT_SCHEDULE, OLD_SCHEDULE)
    result = look(SCHEDULE, OLD_SCHEDULE, sending, clock_runs=True)
    assert result.writes == ((SCHEDULE, KEPT_SCHEDULE),)
    assert result.settings.schedule.ours == KEPT_SCHEDULE


def _number(number: int) -> bytes:
    return number.to_bytes(4, "little")


def test_replaced_timestamps_are_limited() -> None:
    """The latest ones matter most."""
    record = SettingsRecord()
    for number in range(600):
        record = write(record, _number(number))
    assert record.replaced == tuple(map(_number, range(99, 599)))
    assert _number(300) not in write(record, _number(300)).replaced


def test_old_copy_of_the_app_is_not_forgotten() -> None:
    """A phone can bring it back again and again, however much has changed since."""
    record = SettingsRecord(latest=OLD_SCHEDULE, ours=OLD_SCHEDULE)
    for number in range(1500):
        ours = _number(number)
        record = write(record, ours)
        if number % 400 == 0:
            result = look(SCHEDULE, OLD_SCHEDULE, record, clock_runs=True)
            assert result.writes == ((SCHEDULE, ours),)
            record = write(result.settings.schedule, ours)
    assert look(SCHEDULE, OLD_SCHEDULE, record, clock_runs=True).writes


def test_new_timestamps_are_unique() -> None:
    """They are what identifies a record."""
    record = SettingsRecord()
    seen = set()
    for _ in range(5):
        moment = record.new_timestamp(LOCAL_TIME, UNUSED_SCHEDULE)
        assert timedelta() <= moment - LOCAL_TIME < timedelta(seconds=9)
        data = encode_schedule((), moment)
        assert decode_timestamp(data) == moment
        seen.add(data)
        record = write(record, data)
    assert len(seen) == 5


def _energy(
    change: EnergyChange,
    data: bytes,
    record: SettingsRecord | None = None,
    *,
    clock_runs: bool = True,
    answer: OldSettings | None = None,
    now: datetime = LOCAL_TIME,
) -> bytes:
    settings = Settings(energy=replace(record or SettingsRecord(), answer=answer))
    return changed_energy(change, settings, data, clock_runs=clock_runs, now=now)


@pytest.mark.parametrize("data", [ENERGY_ON, UNUSED_ENERGY])
@pytest.mark.parametrize(
    ("change", "field", "value"),
    [
        (EnergyChange(enabled=False), "enabled", False),
        (EnergyChange(enabled=True), "enabled", True),
        (EnergyChange(resume=False), "resume", False),
        (EnergyChange(threshold=24.0), "threshold", 24.0),
        (EnergyChange(energy_angle=0), "energy_angle", 0),
    ],
)
def test_changing_energy_savings(
    data: bytes, change: EnergyChange, field: str, value: Any
) -> None:
    """Everything else stays the same."""
    result = decode_energy(_energy(change, data))
    assert result.saved_at == LOCAL_TIME
    assert replace(result, saved_at=None) == replace(
        decode_energy(data), saved_at=None, **{field: value}
    )


@pytest.mark.parametrize(
    ("asked", "clock_runs"),
    # In the last case, the app has set the clock before the user has answered.
    [(None, False), (ENERGY_ON, False), (ENERGY_ON, True)],
)
def test_old_energy_savings_do_not_start(asked: bytes | None, clock_runs: bool) -> None:
    """Changing only the temperature is no reason to switch them on."""
    record = SettingsRecord(latest=ENERGY_ON, asked=asked)
    change = EnergyChange(threshold=30.0)
    result = decode_energy(_energy(change, ENERGY_ON, record, clock_runs=clock_runs))
    assert (result.enabled, result.threshold) == (False, 30)
    # Unless someone wants that.
    change = EnergyChange(enabled=True)
    result = decode_energy(_energy(change, ENERGY_ON, record, clock_runs=clock_runs))
    assert result.enabled
    if asked:
        change = EnergyChange(threshold=30.0)
        kept = _energy(change, ENERGY_ON, record, answer=OldSettings.KEEP)
        assert decode_energy(kept).enabled
        cleared = _energy(change, ENERGY_ON, record, answer=OldSettings.CLEAR)
        assert not decode_energy(cleared).enabled


@pytest.mark.parametrize("data", [OTHER_ENERGY, ENERGY_ON, UNUSED_ENERGY])
def test_changes_start_from_our_energy_savings(data: bytes) -> None:
    """What the blind has at the moment may be something that has to go."""
    record = SettingsRecord(
        latest=OTHER_ENERGY, ours=OTHER_ENERGY, replaced=(ENERGY_ON[:4],)
    )
    result = _energy(EnergyChange(resume=False), data, record, clock_runs=False)
    energy = decode_energy(result)
    assert (energy.enabled, energy.resume, energy.threshold) == (True, False, 33)
    assert result[:4] not in (OTHER_ENERGY[:4], ENERGY_ON[:4])


@pytest.mark.parametrize(("tenths", "expected"), [("9600", 24), ("F401", 40)])
def test_unusual_temperature_does_not_get_in_the_way(
    tenths: str, expected: float
) -> None:
    """Home Assistant would refuse to write it."""
    data = ENERGY_ON[:6] + bytes.fromhex(tenths) + ENERGY_ON[8:]
    result = decode_energy(_energy(EnergyChange(enabled=False), data))
    assert (result.enabled, result.threshold) == (False, expected)
