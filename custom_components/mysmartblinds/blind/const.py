"""Identifiers and limits of the MySmartBlinds protocol. See docs/PROTOCOL.md."""

from enum import IntFlag
from typing import Final


def _uuid(short: str) -> str:
    return f"0000{short}-1212-efde-1600-785feabcd123"


LOCAL_NAME: Final = "SmartBlind_DFU"
SERVICE_UUID: Final = _uuid("1400")
SERVICE_DATA_UUID: Final = "00000add-0000-1000-8000-00805f9b34fb"

CHAR_NAME: Final = _uuid("1401")
CHAR_STATUS: Final = _uuid("1402")
CHAR_ANGLE: Final = _uuid("1403")
CHAR_VERSION: Final = _uuid("1404")
CHAR_CLOCK: Final = _uuid("1405")
CHAR_CALIBRATION: Final = _uuid("1407")
CHAR_PASSKEY: Final = _uuid("1409")
CHAR_SCHEDULE: Final = _uuid("1501")
CHAR_LOCATION: Final = _uuid("1502")
CHAR_ACK: Final = _uuid("1503")
CHAR_ENERGY: Final = _uuid("1603")
CHAR_SENSORS: Final = _uuid("1651")

KEY_LENGTH: Final = 6
ADDRESS_LENGTH: Final = 6

# 0 is closed with the room-side edges down, 100 is open, 200 is closed with them up.
ANGLE_CLOSED_DOWN: Final = 0
ANGLE_OPEN: Final = 100
ANGLE_CLOSED_UP: Final = 200

# A 16th event is stored and reads back, but never runs.
MAX_SCHEDULE_EVENTS: Final = 15
# The motor controller expands events into one entry per day, plus DST changes.
MAX_WEEKLY_OCCURRENCES: Final = 64

# Seconds between the Unix epoch and 2001-01-01, which the blind counts from.
EPOCH_OFFSET: Final = 978_307_200


class StatusFlag(IntFlag):
    """Bits of the status value."""

    REVERSED = 1 << 0
    BONDING = 1 << 1
    IDENTIFY = 1 << 3  # Command only.
    CALIBRATED = 1 << 16
    HAS_SOLAR = 1 << 17  # Unreliable: can be clear while charging from the sun.
    CHARGING_SOLAR = 1 << 18
    CHARGING_USB = 1 << 19
    CLOCK_VALID = 1 << 20
    LOW_VOLTAGE_LOCKOUT = 1 << 21
    ENERGY_SAVINGS_ACTIVE = 1 << 22
    ENERGY_SAVINGS_MOVED = 1 << 23
    PAIRED = 1 << 29
    KEY_INVALID = 1 << 30
    KEY_VALID = 1 << 31


# Blinds with an older protocol do not have energy savings.
ENERGY_PROTOCOL = 2
# Blinds with an older protocol cannot be calibrated.
CALIBRATION_PROTOCOL = 3
