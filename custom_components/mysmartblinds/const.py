"""Constants for the MySmartBlinds integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "mysmartblinds"
MANUFACTURER: Final = "MySmartBlinds"

CONF_KEY: Final = "key"
CONF_OPEN_POSITION: Final = "open_position"
CONF_CLOSE_DIRECTION: Final = "close_direction"
CLOSE_DOWN: Final = "down"
CLOSE_UP: Final = "up"
DEFAULT_OPEN_POSITION: Final = 50

# What to start the options flow with, to calibrate the blind right away.
CALIBRATE: Final = "calibrate"

# Every connection costs battery, so these are deliberately long.
CHECK_INTERVAL: Final = timedelta(hours=6)
LOW_BATTERY_CHECK_INTERVAL: Final = timedelta(days=1)
RETRY_DELAYS: Final = tuple(timedelta(hours=h) for h in (0.5, 1, 2, 4, 6))
# After a restart, a blind needs a few seconds to report its calibration again.
RESTART_DELAY: Final = timedelta(seconds=30)
# Shorter than that, as timers may fire a little early.
RESTART_GRACE: Final = 20.0
# An event of the blind itself is due any minute, so the clock has to wait.
POSTPONED_DELAY: Final = timedelta(minutes=10)
# How long after a change to or from daylight saving time to set the clock, in seconds.
CLOCK_CHANGE_DELAY: Final = (2 * 60, 10 * 60)
# An overdue check waits for a random time after startup, in seconds.
STARTUP_DELAY: Final = (5 * 60, 30 * 60)
LOW_BATTERY_PERCENT: Final = 15
# Above the other limit, or the warning would come and go.
CHARGED_PERCENT: Final = 25
# A rejected key does not recover by itself, except after a glitch.
KEY_REJECTED_RETRY: Final = timedelta(days=1)

# When a blind counts as badly placed, or its scanner as badly configured.
ISSUE_INTERVAL: Final = timedelta(minutes=5)
MAX_UNREACHABLE_COMMANDS: Final = 3
PASSIVE_AFTER: Final = 30 * 60
WEAK_SIGNAL_AFTER: Final = 6 * 60 * 60

# Only active scans reveal the angle. A blind with a weak signal answers only one
# or two of them in the usual 10 seconds, so those would often miss it.
SCAN_INTERVAL: Final = 5 * 60
SCAN_DURATION: Final = 30

# ESPHome proxies have three connection slots by default.
MAX_CONNECTIONS: Final = 3


def angle_to_percent(angle: int) -> int:
    """Convert 0-200 to 0-100. Blinds usually rest one step short, so 99 is 50."""
    return (angle + 1) // 2


def percent_to_angle(percent: float) -> int:
    """Convert 0-100 to 0-200."""
    return round(percent) * 2
