"""What Home Assistant knows about a blind, and how it is stored."""

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
import logging
from typing import Any, Self

from homeassistant.util import dt as dt_util

from .blind.codecs import decode_energy
from .blind.const import ANGLE_CLOSED_DOWN, ANGLE_CLOSED_UP, StatusFlag
from .blind.exceptions import BlindDataError
from .blind.models import (
    BlindState,
    ClockResult,
    EnergySettings,
    Schedule,
    Sensors,
    Version,
)
from .blind.schedule import decode_schedule
from .blind.settings import KINDS, OldSettings, RecordType, Settings, SettingsRecord

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClockRecord:
    """What was sent last, to notice changes. The location is private."""

    set_at: datetime | None = None
    location: str | None = None


@dataclass(frozen=True, slots=True)
class BlindData:
    """The last known values. None means unknown."""

    angle: int | None = None
    status: int | None = None
    sensors: Sensors | None = None
    version: Version | None = None
    # When these values were last confirmed over a connection.
    last_contact: datetime | None = None
    # When a check failed after that, so that restarting does not repeat it at once.
    failed_at: datetime | None = None
    clock: ClockRecord = ClockRecord()
    settings: Settings = field(default_factory=Settings)
    # Stored, because Home Assistant forgets its request for a new key.
    key_rejected: bool = False
    # The blind has probably just restarted, so what it reported is not final.
    restarted: bool = False

    def merge(self, state: BlindState) -> Self:
        """Add the result of a connection, keeping what it did not contain."""
        status = state.status
        if state.clock is ClockResult.WRITTEN:
            # The status is from before that.
            status |= StatusFlag.CLOCK_VALID
        settings = self.settings
        if status & StatusFlag.CLOCK_VALID:
            settings = replace(settings, clock_known=True)
        return replace(
            self,
            settings=settings,
            angle=self.angle if state.angle is None else state.angle,
            status=int(status),
            sensors=state.sensors or self.sensors,
            version=state.version or self.version,
            last_contact=dt_util.utcnow(),
            failed_at=None,
            key_rejected=False,
            restarted=False,
        )

    @property
    def is_calibrated(self) -> bool:
        """Return whether the blind knows its positions, as far as anyone knows.

        Without them, it reports and broadcasts angles that mean nothing.
        """
        return self.status is None or bool(self.status & StatusFlag.CALIBRATED)

    @property
    def clock_runs(self) -> bool:
        """Return whether the blind knew the time at the last contact."""
        return bool((self.status or 0) & StatusFlag.CLOCK_VALID)

    @property
    def energy(self) -> EnergySettings | None:
        """The energy savings, which are off unless the blind really runs them."""
        if (latest := self.settings.energy.latest) is None:
            return None
        energy = decode_energy(latest)
        in_use = self.settings.energy_is_in_use(self.clock_runs)
        return replace(energy, enabled=energy.enabled and in_use)

    @property
    def schedule(self) -> Schedule | None:
        """The schedule. Raises BlindDataError if it makes no sense."""
        latest = self.settings.schedule.latest
        return None if latest is None else decode_schedule(latest)

    def with_angle(self, angle: int) -> Self:
        """Return the same data with another angle."""
        return replace(self, angle=angle)

    def as_dict(self) -> dict[str, Any]:
        """Return a representation for storage."""
        data = asdict(self)
        for values, key in (
            (data, "last_contact"),
            (data, "failed_at"),
            (data["clock"], "set_at"),
        ):
            if values[key] is not None:
                values[key] = values[key].isoformat()
        data["settings"] = _settings_as_dict(self.settings)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """Restore from storage. Raises if the data is damaged."""
        angle, status = data["angle"], data["status"]
        if angle is not None and not ANGLE_CLOSED_DOWN <= angle <= ANGLE_CLOSED_UP:
            raise ValueError("The stored angle is out of range")
        for value in (data["sensors"] or {}).values():
            if value is not None and not isinstance(value, int | float):
                raise TypeError("A stored measurement is not a number")
        clock = data["clock"]
        if (location := clock["location"]) is not None:
            bytes.fromhex(location)
        return cls(
            angle=None if angle is None else int(angle),
            status=None if status is None else int(status),
            sensors=Sensors(**data["sensors"]) if data["sensors"] else None,
            version=Version(**data["version"]) if data["version"] else None,
            last_contact=_parse_time(data["last_contact"]),
            failed_at=_parse_time(data["failed_at"]),
            clock=ClockRecord(set_at=_parse_time(clock["set_at"]), location=location),
            settings=_parse_settings(data["settings"]),
            key_rejected=bool(data["key_rejected"]),
            restarted=bool(data["restarted"]),
        )


def _parse_time(text: str | None) -> datetime | None:
    if text is None:
        return None
    moment = dt_util.parse_datetime(text, raise_on_error=True)
    if moment.tzinfo is None:
        raise ValueError("A stored time has no time zone")
    return moment


def _settings_as_dict(settings: Settings) -> dict[str, Any]:
    def as_dict(record: SettingsRecord) -> dict[str, Any]:
        values = {
            key: None if value is None else value.hex()
            for key in ("latest", "ours", "pending", "overwriting", "asked")
            for value in (getattr(record, key),)
        }
        values["answer"] = record.answer
        return {**values, "replaced": [token.hex() for token in record.replaced]}

    return {
        "clock_known": settings.clock_known,
        **{kind.name: as_dict(settings.get(kind)) for kind in KINDS},
    }


def _parse_settings(data: dict[str, Any]) -> Settings:
    """Restore the settings. Losing one record must not lose anything else."""
    result = Settings(clock_known=bool(data["clock_known"]))
    for kind in KINDS:
        if stored := data.get(kind.name):
            try:
                result = result.put(kind, _parse_record(kind, stored))
            except (BlindDataError, KeyError, TypeError, ValueError) as err:
                _LOGGER.warning("Ignoring a damaged %s record: %s", kind.name, err)
    return result


def _parse_record(kind: RecordType, data: dict[str, Any]) -> SettingsRecord:
    def parse(key: str) -> bytes | None:
        return None if data[key] is None else kind.trim(bytes.fromhex(data[key]))

    return SettingsRecord(
        latest=parse("latest"),
        ours=parse("ours"),
        pending=parse("pending"),
        overwriting=parse("overwriting"),
        asked=parse("asked"),
        answer=None if data["answer"] is None else OldSettings(data["answer"]),
        replaced=tuple(bytes.fromhex(token) for token in data["replaced"]),
    )
