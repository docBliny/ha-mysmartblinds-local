"""Tests for the codecs, using the vectors of docs/PROTOCOL.md."""

from dataclasses import replace
from datetime import UTC, datetime, time
import json
from pathlib import Path

import pytest

from custom_components.mysmartblinds.blind import codecs
from custom_components.mysmartblinds.blind.const import StatusFlag
from custom_components.mysmartblinds.blind.exceptions import (
    BlindDataError,
    BlindValueError,
)
from custom_components.mysmartblinds.blind.models import (
    EnergySettings,
    ScheduleEvent,
    Weekday,
)
from custom_components.mysmartblinds.blind.schedule import (
    decode_schedule,
    encode_schedule,
    has_enabled_events,
    trim_schedule,
)

SAVED = datetime(2026, 12, 23, 12, tzinfo=UTC)
WEEKDAYS = frozenset(
    {
        Weekday.MONDAY,
        Weekday.TUESDAY,
        Weekday.WEDNESDAY,
        Weekday.THURSDAY,
        Weekday.FRIDAY,
    }
)
WEEKDAY_MORNING = ScheduleEvent(at=time(7, 30), days=WEEKDAYS, angle=100)
SETTINGS = EnergySettings(
    saved_at=SAVED,
    open_angle=100,
    close_angle=200,
    threshold=32.0,
    energy_angle=200,
    enabled=True,
    resume=True,
)


def test_manifest_version_matches_project() -> None:
    """Both files carry the version."""
    root = Path(__file__).parents[2]
    manifest = json.loads(
        (root / "custom_components/mysmartblinds/manifest.json").read_text()
    )
    assert f'version = "{manifest["version"]}"' in (root / "pyproject.toml").read_text()


@pytest.mark.parametrize(
    ("data", "paired", "pulled", "angle"),
    [
        ("66554433221180C7", True, False, 199),
        ("6655443322110164", False, True, 100),
        ("66554433221180FF", True, False, None),
    ],
)
def test_advertisement(
    data: str, paired: bool, pulled: bool, angle: int | None
) -> None:
    """The address is stored in reverse, and has to be that of the blind."""
    advertisement = codecs.decode_advertisement(
        bytes.fromhex(data), "11:22:33:44:55:66"
    )
    assert advertisement is not None
    assert advertisement.paired is paired
    assert advertisement.cord_pulled is pulled
    assert advertisement.angle == angle
    assert codecs.decode_advertisement(bytes.fromhex(data), "11:22:33:44:55:67") is None


@pytest.mark.parametrize("length", [0, 7, 9])
def test_advertisement_of_something_else(length: int) -> None:
    """Other lengths are not a blind's."""
    assert codecs.decode_advertisement(bytes(length), "00:00:00:00:00:00") is None


@pytest.mark.parametrize("angle", [0, 1, 100, 200])
def test_angle(angle: int) -> None:
    """Valid angles are a single byte."""
    assert codecs.encode_angle(angle) == bytes([angle])
    assert codecs.decode_angle(bytes([angle])) == angle


@pytest.mark.parametrize("angle", [-1, 201, *range(0xF0, 0xF5), 255, 256, True, 50.0])
def test_dangerous_angles_are_never_encoded(angle: int) -> None:
    """0xF0-0xF4 move the motor in steps or overwrite its calibration."""
    with pytest.raises(BlindValueError):
        codecs.encode_angle(angle)


def test_unusable_angles() -> None:
    """The blind reports 0xFF for unknown."""
    assert codecs.decode_angle(b"\xff") is None
    for data in (b"", b"\xf0"):
        with pytest.raises(BlindDataError):
            codecs.decode_angle(data)


def test_key() -> None:
    """The key is followed by a request for a snapshot, and never in an error."""
    assert codecs.encode_key(b"abcdef") == b"abcdef\x01"
    with pytest.raises(BlindValueError) as err:
        codecs.encode_key(b"abcdefg")
    assert "abc" not in str(err.value)


def test_status_and_identify() -> None:
    """Identify keeps the direction bit and sends nothing else."""
    status = codecs.decode_status(bytes.fromhex("0100158000000000"))
    assert status == (
        StatusFlag.REVERSED
        | StatusFlag.CALIBRATED
        | StatusFlag.CHARGING_SOLAR
        | StatusFlag.CLOCK_VALID
        | StatusFlag.KEY_VALID
    )
    assert codecs.encode_identify(status) == bytes.fromhex("09000000")
    assert codecs.encode_identify(StatusFlag(0)) == bytes.fromhex("08000000")
    with pytest.raises(BlindDataError):
        codecs.decode_status(b"\x01\x00")


def test_ack() -> None:
    """An acknowledgement names the characteristic."""
    assert codecs.decode_ack(bytes.fromhex("031400023064")) == (0x1403, 0)
    with pytest.raises(BlindDataError):
        codecs.decode_ack(b"\x03\x14")


def test_sensors() -> None:
    """Temperatures are signed."""
    sensors = codecs.decode_sensors(bytes.fromhex("3B00D80C00004C13CDFF1101FFFF"))
    assert sensors is not None
    assert sensors.battery_percent == 59
    assert sensors.battery_millivolts == 3288
    assert sensors.solar_millivolts == 4940
    assert sensors.window_temperature == -5.1
    assert sensors.battery_temperature == 27.3
    assert sensors.light is None


def test_implausible_sensors() -> None:
    """Values that cannot be true count as missing."""
    sensors = codecs.decode_sensors(bytes.fromhex("C8000000000000000080FF7F0000"))
    assert sensors is not None
    assert sensors.battery_percent is None
    assert sensors.window_temperature is None
    assert sensors.battery_temperature is None
    assert codecs.decode_sensors(b"\xff" * 14) is None
    with pytest.raises(BlindDataError):
        codecs.decode_sensors(bytes(13))


def test_version() -> None:
    """Version numbers have two decimals."""
    version = codecs.decode_version(
        bytes.fromhex("0000000000000D030000020300000200") + bytes(8)
    )
    assert version is not None
    assert (version.hardware, version.protocol) == (13, 3)
    assert version.motor_firmware == "2.03"
    assert version.bluetooth_firmware == "2.00"
    assert codecs.decode_version(bytes(24)) is None
    assert codecs.decode_version(b"\xff" * 24) is None


@pytest.mark.parametrize(
    ("flags", "enabled", "resume"),
    [
        ("00", False, False),
        ("01", True, False),
        ("02", False, True),
        ("03", True, True),
    ],
)
def test_energy(flags: str, enabled: bool, resume: bool) -> None:
    """The vector of PROTOCOL.md section 12, and its other flags."""
    data = bytes.fromhex(f"40EFDB3064C84001C8{flags}1E00")
    settings = replace(SETTINGS, enabled=enabled, resume=resume)
    assert codecs.encode_energy(settings, SAVED) == data
    assert codecs.decode_energy(data) == settings


@pytest.mark.parametrize(
    "change",
    [
        {"threshold": 23.9},
        {"threshold": 40.1},
        {"energy_angle": 201},
        {"open_angle": 0xF2},
        {"close_angle": -1},
    ],
)
def test_invalid_energy(change: dict[str, object]) -> None:
    """Nothing out of range is ever sent."""
    with pytest.raises(BlindValueError):
        codecs.encode_energy(
            replace(SETTINGS, **change),  # type: ignore[arg-type]
            SAVED,
        )


@pytest.mark.parametrize(
    "saved_at", [SAVED.replace(tzinfo=None), SAVED.replace(year=1999)]
)
def test_invalid_timestamp(saved_at: datetime) -> None:
    """A blind counts seconds since 2001."""
    with pytest.raises(BlindValueError):
        codecs.encode_energy(SETTINGS, saved_at)


def test_strange_energy() -> None:
    """Values without sense are replaced, so that it can always be changed."""
    energy = codecs.decode_energy(bytes.fromhex("40EFDB30F0C9FF7FFF031E00"))
    assert energy == SETTINGS
    # A blind can hold temperatures that Home Assistant does not offer.
    data = bytes.fromhex("40EFDB3064C89600C8031E00")
    assert codecs.decode_energy(data).threshold == 15


@pytest.mark.parametrize(
    "data", ["FFFFFFFF64C89600FFFC00FF", "FFFFFFFF64C8000000000000"]
)
def test_energy_that_was_never_saved(data: str) -> None:
    """Both forms count as the defaults."""
    record = codecs.trim_energy(bytes.fromhex(data))
    assert codecs.is_never_saved(record)
    energy = codecs.decode_energy(record)
    assert energy == replace(SETTINGS, saved_at=None, enabled=False)


@pytest.mark.parametrize("data", [b"\xff" * 12, b"", bytes(11)])
def test_energy_that_was_not_read(data: bytes) -> None:
    """Blank or incomplete values say nothing about what is stored."""
    with pytest.raises(BlindDataError):
        codecs.trim_energy(data)


def test_schedule() -> None:
    """The vector of PROTOCOL.md section 11, which has the gradual bits set to 0."""
    data = bytes.fromhex("40EFDB30C201BE64")
    assert encode_schedule([WEEKDAY_MORNING], SAVED) == data
    for received in (data, data + b"\xff" * 64):
        schedule = decode_schedule(received)
        assert schedule.saved_at == SAVED
        assert schedule.events == (WEEKDAY_MORNING,)


def test_schedule_flags() -> None:
    """Gradual is bit 11 of a 4-bit field, following the sun is bit 15."""
    event = replace(WEEKDAY_MORNING, gradual=True, follow_sun=True)
    data = SAVED_BYTES + bytes.fromhex("C289BE64")
    assert encode_schedule([event], SAVED) == data
    assert decode_schedule(data).events == (event,)
    # Any value in the field means gradual.
    (event,) = decode_schedule(SAVED_BYTES + bytes.fromhex("C211BE64")).events
    assert event.gradual
    assert not event.follow_sun


@pytest.mark.parametrize("day", list(Weekday))
@pytest.mark.parametrize(
    ("enabled", "gradual", "follow_sun"),
    [(True, False, False), (False, True, False), (True, True, True)],
)
def test_schedule_round_trip(
    day: Weekday, enabled: bool, gradual: bool, follow_sun: bool
) -> None:
    """Every field survives."""
    event = ScheduleEvent(
        time(23, 59), frozenset({day}), 200, enabled, gradual, follow_sun
    )
    assert decode_schedule(encode_schedule([event], SAVED)).events == (event,)


def test_empty_schedule() -> None:
    """A timestamp alone clears the schedule."""
    assert encode_schedule([], SAVED) == bytes.fromhex("40EFDB30")
    assert decode_schedule(b"\xff" * 72).saved_at is None
    assert decode_schedule(b"\xff" * 72).events == ()


def test_schedule_limits() -> None:
    """The blind drops what exceeds its limits without telling."""
    one_day = replace(WEEKDAY_MORNING, days=frozenset({Weekday.SUNDAY}))
    every_day = replace(WEEKDAY_MORNING, days=frozenset(Weekday))
    assert len(encode_schedule([one_day] * 15, SAVED)) == 64
    with pytest.raises(BlindValueError, match="at most 15"):
        encode_schedule([one_day] * 16, SAVED)
    encode_schedule([every_day] * 8, SAVED)
    with pytest.raises(BlindValueError, match="weekly entries"):
        encode_schedule([every_day] * 9, SAVED)
    disabled = replace(every_day, enabled=False)
    encode_schedule([every_day] * 8 + [disabled] * 7, SAVED)
    received = SAVED_BYTES + encode_schedule([one_day], SAVED)[4:] * 16
    assert len(decode_schedule(received).events) == 15


SAVED_BYTES = bytes.fromhex("40EFDB30")


@pytest.mark.parametrize(
    "change",
    [
        {"days": frozenset()},
        {"at": time(7, 30, 1)},
        {"angle": 0xF3},
    ],
)
def test_invalid_event(change: dict[str, object]) -> None:
    """Events the blind cannot represent are refused."""
    with pytest.raises(BlindValueError):
        encode_schedule([replace(WEEKDAY_MORNING, **change)], SAVED)  # type: ignore[arg-type]


@pytest.mark.parametrize("word", ["A005BE64", "C201BEF0"])
def test_corrupt_schedule(word: str) -> None:
    """A time of 24:00 and an angle of 240 are impossible."""
    with pytest.raises(BlindDataError):
        decode_schedule(SAVED_BYTES + bytes.fromhex(word))


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("40EFDB30", "40EFDB30"),
        ("40EFDB30 C201BE64 FFFFFFFF C201BE64", "40EFDB30 C201BE64"),
        ("FFFFFFFF FFFFFFFF C201BE64", "FFFFFFFF"),
        ("40EFDB30" + "C201BE64" * 17, "40EFDB30" + "C201BE64" * 15),
    ],
)
def test_trimming_a_schedule(data: str, expected: str) -> None:
    """Whatever the blind would not run is left out."""
    assert trim_schedule(bytes.fromhex(data)) == bytes.fromhex(expected)


@pytest.mark.parametrize("data", ["", "40EFDB", "40EFDB30 C201BE"])
def test_incomplete_schedule(data: str) -> None:
    """The missing part could contain more events."""
    with pytest.raises(BlindDataError):
        trim_schedule(bytes.fromhex(data))


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ("", False),
        ("C2013E64", False),
        ("C2013E64 C201BE64", True),
        # An invalid time still counts, because nobody knows what the blind does.
        ("FF07BEFF", True),
        ("FFFFFFFF C201BE64", False),
    ],
)
def test_enabled_events(events: str, expected: bool) -> None:
    """Only these make a blind move."""
    assert has_enabled_events(SAVED_BYTES + bytes.fromhex(events)) is expected
