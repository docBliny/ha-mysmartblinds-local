"""Values exchanged with a blind."""

from dataclasses import dataclass, replace
from datetime import datetime, time
from enum import Enum, IntEnum

from .const import StatusFlag


class Weekday(IntEnum):
    """Days in the order the blind stores them."""

    SUNDAY = 0
    MONDAY = 1
    TUESDAY = 2
    WEDNESDAY = 3
    THURSDAY = 4
    FRIDAY = 5
    SATURDAY = 6


@dataclass(frozen=True, slots=True)
class Advertisement:
    """State a blind broadcasts without a connection.

    The angle is the requested one from the moment a move is written until the
    motor reports, so it never proves that a commanded move happened.
    """

    address: str
    paired: bool
    cord_pulled: bool
    angle: int | None


@dataclass(frozen=True, slots=True)
class Sensors:
    """Measurements. None means the blind has no value."""

    battery_percent: int | None
    battery_millivolts: int | None
    solar_millivolts: int | None
    window_temperature: float | None
    battery_temperature: float | None
    light: int | None

    def without_zeros(self) -> Sensors:
        """Return only what was measured, if a zero means that nothing was."""
        return replace(
            self,
            battery_millivolts=self.battery_millivolts or None,
            solar_millivolts=self.solar_millivolts or None,
            window_temperature=self.window_temperature or None,
            battery_temperature=self.battery_temperature or None,
            light=self.light or None,
        )


@dataclass(frozen=True, slots=True)
class Version:
    """Hardware and firmware versions."""

    hardware: int
    protocol: int
    motor_firmware: str
    bluetooth_firmware: str


@dataclass(frozen=True, slots=True)
class ScheduleEvent:
    """One move the blind makes by itself."""

    at: time
    days: frozenset[Weekday]
    angle: int
    enabled: bool = True
    gradual: bool = False
    # The stored time is then a reference time that the blind shifts daily.
    follow_sun: bool = False


@dataclass(frozen=True, slots=True)
class Schedule:
    """The complete schedule of a blind."""

    saved_at: datetime | None
    events: tuple[ScheduleEvent, ...]


@dataclass(frozen=True, slots=True)
class EnergySettings:
    """Energy savings, plus the two preset angles stored in the same record."""

    # None if nothing was ever saved.
    saved_at: datetime | None
    open_angle: int
    close_angle: int
    threshold: float
    energy_angle: int
    enabled: bool
    resume: bool


@dataclass(frozen=True, slots=True)
class EnergyChange:
    """What to change about energy savings. None keeps the current value."""

    enabled: bool | None = None
    resume: bool | None = None
    threshold: float | None = None
    energy_angle: int | None = None


@dataclass(frozen=True, slots=True)
class DstChange:
    """A daylight saving change, as a fixed date in local standard time."""

    month: int
    day: int
    hour: int


@dataclass(frozen=True, slots=True)
class Location:
    """Where the blind is, for sun-following events and DST."""

    latitude: int
    longitude: int
    utc_offset_minutes: int
    dst_start: DstChange | None = None
    dst_end: DstChange | None = None


class ClockResult(Enum):
    """What became of an attempt to set the clock."""

    UNCHANGED = "unchanged"
    WRITTEN = "written"
    # Old settings would start running, so the user has to decide first.
    BLOCKED = "blocked"
    # An event is due any minute, and writing would make the blind skip it.
    POSTPONED = "postponed"
    FAILED = "failed"
    # The connection was lost before the settings could be read.
    UNREAD = "unread"


@dataclass(frozen=True, slots=True)
class BlindState:
    """Everything read over one connection. None means it could not be read."""

    status: StatusFlag
    angle: int | None
    sensors: Sensors | None
    version: Version | None
    clock: ClockResult | None = None
