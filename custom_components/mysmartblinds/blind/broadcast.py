"""Tells fresh broadcasts from old ones.

Only scan responses carry the angle and whether the cord was pulled, but Bluetooth
stacks merge the last one into every later packet, so old ones can look new for hours.
"""

from dataclasses import dataclass

from bluetooth_data_tools import parse_advertisement_data_bytes

from .codecs import decode_advertisement
from .const import SERVICE_DATA_UUID
from .models import Advertisement

# How long a scanner must have been active before its merged data counts as
# fresh. Blinds broadcast every 40 ms, and scan windows last 10 seconds or more.
SETTLE_TIME = 5.0
# The same if it contradicts what is known, as scan responses from a weak blind are rare.
DOUBT_TIME = 25.0


@dataclass(slots=True)
class _Source:
    """What one scanner reported."""

    latest: Advertisement | None = None
    active_since: float | None = None
    last_heard: float = 0.0


class BroadcastFilter:
    """Extracts what is certainly current from the packets of one blind."""

    def __init__(self, address: str) -> None:
        """Start without any history."""
        self._address = address
        self._sources: dict[str, _Source] = {}

    def interrupt(self) -> None:
        """Start over, because a connection may change the angle.

        What is merged into the next packets may be from before the connection.
        """
        self._sources.clear()

    def fresh(
        self,
        source_id: str,
        time: float,
        service_data: bytes | None,
        raw: bytes | None,
        active: bool,
        known: int | None = None,
    ) -> Advertisement | None:
        """Return what the blind broadcasts if this packet proves that it is current.

        The known angle is the one from the last connection or broadcast.
        """
        if raw is not None:
            # The packet itself, before merging.
            service_data = parse_advertisement_data_bytes(raw)[2].get(SERVICE_DATA_UUID)
            return decode_advertisement(service_data or b"", self._address)

        source = self._sources.setdefault(source_id, _Source())
        if not active:
            source.active_since = None
        elif source.active_since is None or time - source.last_heard > SETTLE_TIME:
            # After a gap, this may be another scan than before.
            source.active_since = time
        source.last_heard = time
        advertisement = decode_advertisement(service_data or b"", self._address)
        if advertisement is None:
            return None
        previous, source.latest = source.latest, advertisement
        changed = previous is not None and previous != advertisement
        doubtful = known is not None and known != advertisement.angle
        settled = source.active_since is not None and time - source.active_since >= (
            DOUBT_TIME if doubtful else SETTLE_TIME
        )
        return advertisement if changed or settled else None
