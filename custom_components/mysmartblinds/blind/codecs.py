"""Conversion between raw bytes and models.

Decoders return None when the blind has no value (all bytes 0xFF) and raise
BlindDataError when the data is malformed. Encoders raise BlindValueError.
"""

from dataclasses import replace
from datetime import UTC, datetime
import struct

from .const import (
    ADDRESS_LENGTH,
    ANGLE_CLOSED_DOWN,
    ANGLE_CLOSED_UP,
    ANGLE_OPEN,
    EPOCH_OFFSET,
    KEY_LENGTH,
    StatusFlag,
)
from .exceptions import BlindDataError, BlindValueError
from .models import Advertisement, EnergySettings, Sensors, Version

_ADVERT_PAIRED = 0x80
_ADVERT_PULLED = 0x01
_KEY_BYTE_MAX = 253
_ENERGY_ENABLED = 0x01
_ENERGY_FLAGS = 9
_ENERGY_RESUME = 0x02
_ENERGY_HYSTERESIS = 30
ENERGY_THRESHOLD_MIN = 24.0
ENERGY_THRESHOLD_MAX = 40.0
_PLAUSIBLE_TEMPERATURES = range(-600, 1001)
ENERGY_LENGTH = 12
# For a blind that was never set up.
_ENERGY_DEFAULTS = EnergySettings(
    saved_at=None,
    open_angle=ANGLE_OPEN,
    close_angle=ANGLE_CLOSED_UP,
    threshold=32.0,
    energy_angle=ANGLE_CLOSED_UP,
    enabled=False,
    resume=True,
)


def is_blank(data: bytes) -> bool:
    """Return whether the blind reported that it has no value."""
    return all(byte == 0xFF for byte in data)


def require_length(data: bytes, length: int, what: str) -> None:
    """Reject data that is too short to decode."""
    if len(data) < length:
        raise BlindDataError(f"{what} has {len(data)} bytes instead of {length}")


def decode_advertisement(service_data: bytes, address: str) -> Advertisement | None:
    """Decode broadcast service data, or return None if it is not from this blind.

    Scanners sometimes attribute the scan response of a blind to another device.
    """
    if len(service_data) != ADDRESS_LENGTH + 2:
        return None
    if service_data[:ADDRESS_LENGTH][::-1].hex(":").upper() != address:
        return None
    flags, angle = service_data[ADDRESS_LENGTH:]
    return Advertisement(
        paired=bool(flags & _ADVERT_PAIRED),
        cord_pulled=bool(flags & _ADVERT_PULLED),
        angle=angle if angle <= ANGLE_CLOSED_UP else None,
    )


def encode_angle(angle: int) -> bytes:
    """Encode an angle.

    Values above 200 must never be sent: 0xF0-0xF4 are step and calibration
    commands on the same characteristic, and some overwrite the calibration.
    """
    if type(angle) is not int or not ANGLE_CLOSED_DOWN <= angle <= ANGLE_CLOSED_UP:
        raise BlindValueError(f"Angle must be a whole number from 0 to 200: {angle!r}")
    return bytes([angle])


def decode_angle(data: bytes) -> int | None:
    """Decode an angle."""
    require_length(data, 1, "Angle")
    if is_blank(data):
        return None
    if data[0] > ANGLE_CLOSED_UP:
        raise BlindDataError(f"Angle is out of range: {data[0]}")
    return data[0]


def decode_offered_key(data: bytes) -> bytes | None:
    """Decode what a locked blind returns as its key.

    An unpaired one reveals it, and None means that the blind is paired. Anything
    else is damaged. Saving that as a key would cost the user a physical reset.
    """
    if len(data) == KEY_LENGTH + 1:
        if is_blank(data):
            return None
        key = data[:KEY_LENGTH]
        if data[KEY_LENGTH] == 0 and all(1 <= byte <= _KEY_BYTE_MAX for byte in key):
            return key
    raise BlindDataError("The blind sent a damaged key")


def encode_key(key: bytes) -> bytes:
    """Encode the unlock request. The final 1 asks for a snapshot of all values."""
    if len(key) != KEY_LENGTH:
        raise BlindValueError(f"A key has {KEY_LENGTH} bytes, not {len(key)}")
    return key + b"\x01"


def decode_status(data: bytes) -> StatusFlag:
    """Decode the status flags."""
    require_length(data, 4, "Status")
    return StatusFlag(int.from_bytes(data[:4], "little"))


def encode_identify(status: StatusFlag) -> bytes:
    """Encode the identify command, keeping the direction bit as it is."""
    command = StatusFlag.IDENTIFY | (status & StatusFlag.REVERSED)
    return int(command).to_bytes(4, "little")


def decode_ack(data: bytes) -> tuple[int, int]:
    """Decode an acknowledgement into the short characteristic ID and status."""
    require_length(data, 3, "Acknowledgement")
    return int.from_bytes(data[:2], "little"), data[2]


def decode_sensors(data: bytes) -> Sensors | None:
    """Decode the measurements."""
    require_length(data, 14, "Sensors")
    if is_blank(data[:14]):
        return None
    percent, _, battery, _, solar, window, internal, light = struct.unpack(
        "<BBHHHhhH", data[:14]
    )

    def unsigned(value: int) -> int | None:
        return None if value == 0xFFFF else value

    def temperature(tenths: int) -> float | None:
        return tenths / 10 if tenths in _PLAUSIBLE_TEMPERATURES else None

    return Sensors(
        battery_percent=percent if percent <= 100 else None,
        battery_millivolts=unsigned(battery),
        solar_millivolts=unsigned(solar),
        window_temperature=temperature(window),
        battery_temperature=temperature(internal),
        light=unsigned(light),
    )


def decode_version(data: bytes) -> Version | None:
    """Decode the versions, or return None while the blind has not loaded them."""
    require_length(data, 16, "Version")
    motor, bluetooth = data[10:12], data[14:16]
    if is_blank(data[:16]) or not (data[6] and any(motor) and any(bluetooth)):
        return None
    return Version(
        hardware=data[6],
        protocol=data[7],
        motor_firmware=f"{motor[0]}.{motor[1]:02}",
        bluetooth_firmware=f"{bluetooth[0]}.{bluetooth[1]:02}",
    )


def encode_timestamp(moment: datetime) -> bytes:
    """Encode a moment as seconds since 2001."""
    if moment.tzinfo is None:
        raise BlindValueError("Timestamps need a time zone")
    try:
        return struct.pack("<I", int(moment.timestamp()) - EPOCH_OFFSET)
    except struct.error as err:
        raise BlindValueError(f"Timestamp is out of range: {moment}") from err


def decode_timestamp(data: bytes) -> datetime:
    """Decode seconds since 2001."""
    return datetime.fromtimestamp(
        int.from_bytes(data[:4], "little") + EPOCH_OFFSET, tz=UTC
    )


def is_never_saved(record: bytes) -> bool:
    """Return whether a schedule or energy savings were never saved.

    What follows makes no sense then, and is not the same on every blind.
    """
    return is_blank(record[:4])


def encode_energy(settings: EnergySettings, saved_at: datetime) -> bytes:
    """Encode energy savings. A write always replaces the whole record."""
    if not ENERGY_THRESHOLD_MIN <= settings.threshold <= ENERGY_THRESHOLD_MAX:
        raise BlindValueError(f"Temperature is out of range: {settings.threshold}")
    flags = (_ENERGY_ENABLED if settings.enabled else 0) | (
        _ENERGY_RESUME if settings.resume else 0
    )
    return b"".join(
        (
            encode_timestamp(saved_at),
            encode_angle(settings.open_angle),
            encode_angle(settings.close_angle),
            struct.pack("<H", round(settings.threshold * 10)),
            encode_angle(settings.energy_angle),
            bytes([flags, _ENERGY_HYSTERESIS, 0]),
        )
    )


def is_energy_enabled(energy: bytes) -> bool:
    """Return whether energy savings are switched on, whatever else is stored."""
    return bool(energy[_ENERGY_FLAGS] & _ENERGY_ENABLED)


def without_energy_savings(energy: bytes, saved_at: datetime) -> bytes:
    """Switch energy savings off and keep everything else, even if it is unusual."""
    require_length(energy, ENERGY_LENGTH, "Energy settings")
    flags = energy[_ENERGY_FLAGS] & ~_ENERGY_ENABLED
    return b"".join(
        (
            encode_timestamp(saved_at),
            energy[4:_ENERGY_FLAGS],
            bytes([flags]),
            energy[_ENERGY_FLAGS + 1 : ENERGY_LENGTH],
        )
    )


def trim_energy(data: bytes) -> bytes:
    """Return the record without anything behind it."""
    require_length(data, ENERGY_LENGTH, "Energy settings")
    record = data[:ENERGY_LENGTH]
    if is_blank(record):
        # Even a blind that was never set up has some values here.
        raise BlindDataError("The blind has not loaded its energy settings")
    return record


def decode_energy(data: bytes) -> EnergySettings:
    """Decode energy savings, with defaults for values without sense."""
    require_length(data, ENERGY_LENGTH, "Energy settings")
    enabled = is_energy_enabled(data)
    if is_never_saved(data):
        return replace(_ENERGY_DEFAULTS, enabled=enabled)
    opened, closed, tenths, angle, flags = struct.unpack("<BBhBB", data[4:10])

    def valid(angle: int, default: int) -> int:
        return angle if angle <= ANGLE_CLOSED_UP else default

    return EnergySettings(
        saved_at=decode_timestamp(data),
        open_angle=valid(opened, _ENERGY_DEFAULTS.open_angle),
        close_angle=valid(closed, _ENERGY_DEFAULTS.close_angle),
        threshold=tenths / 10
        if tenths in _PLAUSIBLE_TEMPERATURES
        else _ENERGY_DEFAULTS.threshold,
        energy_angle=valid(angle, _ENERGY_DEFAULTS.energy_angle),
        enabled=enabled,
        resume=bool(flags & _ENERGY_RESUME),
    )
