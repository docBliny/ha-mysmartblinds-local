"""Tests for telling fresh angles from old ones."""

import pytest

from custom_components.mysmartblinds.blind.broadcast import BroadcastFilter
from tests.helpers import ADDRESS, OTHER_ADDRESS, raw_packet, service_data


def _fresh_angle(
    broadcasts: BroadcastFilter,
    source: str,
    time: float,
    data: bytes | None,
    raw: bytes | None,
    active: bool,
) -> int | None:
    advertisement = broadcasts.fresh(source, time, data, raw, active)
    return None if advertisement is None else advertisement.angle


def test_raw_packets_are_judged_by_their_own_content() -> None:
    """Merged data does not count if the packet itself has no angle."""
    broadcasts = BroadcastFilter(ADDRESS)
    old = service_data(0)
    assert _fresh_angle(broadcasts, "proxy", 0, old, raw_packet(None), False) is None
    assert _fresh_angle(broadcasts, "proxy", 1, old, raw_packet(99), False) == 99
    # An unchanged angle still counts, because it proves that nothing moved.
    assert _fresh_angle(broadcasts, "proxy", 2, old, raw_packet(99), False) == 99


def test_merged_data_counts_after_an_active_scan() -> None:
    """The first packets of a scan window may still carry the previous angle."""
    broadcasts = BroadcastFilter(ADDRESS)
    data = service_data(0)
    ages = [
        _fresh_angle(broadcasts, "hci0", time, data, None, True) for time in range(8)
    ]
    assert ages == [None] * 5 + [0] * 3


def test_passive_scans_prove_nothing() -> None:
    """Without scan responses, the merged angle can be hours old."""
    broadcasts = BroadcastFilter(ADDRESS)
    for time in range(60):
        assert (
            _fresh_angle(broadcasts, "hci0", time, service_data(0), None, False) is None
        )


def test_changed_data_is_always_fresh() -> None:
    """Merged data only changes when a packet contained the new value."""
    broadcasts = BroadcastFilter(ADDRESS)
    assert _fresh_angle(broadcasts, "hci0", 0, service_data(0), None, False) is None
    assert _fresh_angle(broadcasts, "hci0", 1, service_data(99), None, False) == 99


def test_sources_are_independent() -> None:
    """An old angle from another scanner is not a change."""
    broadcasts = BroadcastFilter(ADDRESS)
    _fresh_angle(broadcasts, "hci0", 0, service_data(0), None, False)
    _fresh_angle(broadcasts, "hci0", 1, service_data(99), None, False)
    assert _fresh_angle(broadcasts, "hci1", 2, service_data(0), None, True) is None


@pytest.mark.parametrize("gap", ["connection", "silence", "passive"])
def test_the_scan_has_to_start_again(gap: str) -> None:
    """Whatever may have separated two scans resets the waiting time."""
    broadcasts = BroadcastFilter(ADDRESS)
    data = service_data(0)
    for time in range(6):
        _fresh_angle(broadcasts, "hci0", time, data, None, True)
    resumed = 7.0
    if gap == "connection":
        broadcasts.interrupt()
    elif gap == "silence":
        resumed = 100.0
    else:
        _fresh_angle(broadcasts, "hci0", 6, data, None, False)
    assert _fresh_angle(broadcasts, "hci0", resumed, data, None, True) is None
    assert _fresh_angle(broadcasts, "hci0", resumed + 4, data, None, True) is None
    assert _fresh_angle(broadcasts, "hci0", resumed + 5, data, None, True) == 0


def test_other_data_is_ignored() -> None:
    """Missing, damaged and unknown angles say nothing."""
    broadcasts = BroadcastFilter(ADDRESS)
    for data in (None, b"", b"\x00" * 7, service_data(255)):
        for time in range(10):
            assert _fresh_angle(broadcasts, "hci0", time, data, None, True) is None
    assert _fresh_angle(broadcasts, "proxy", 0, None, b"\xff\xff\xff", False) is None


def test_merged_data_that_contradicts_a_connection() -> None:
    """A weak blind may not have answered the scan yet, so it takes longer."""
    broadcasts = BroadcastFilter(ADDRESS)

    def angle(time: float, packet: int, known: int) -> int | None:
        fresh = broadcasts.fresh("hci0", time, service_data(packet), None, True, known)
        return None if fresh is None else fresh.angle

    assert [angle(time, 100, 0) for time in range(27)] == [None] * 25 + [100] * 2
    broadcasts.interrupt()
    assert [angle(time, 100, 0) for time in range(9)] == [None] * 9
    # A change proves that the blind has answered.
    assert angle(9, 60, 0) == 60


@pytest.mark.parametrize("has_raw", [True, False])
def test_data_of_another_blind_is_ignored(has_raw: bool) -> None:
    """A scanner may attribute the scan response of one blind to another."""
    broadcasts = BroadcastFilter(ADDRESS)

    def angle(time: float, angle: int, address: str = ADDRESS) -> int | None:
        raw = raw_packet(angle, address) if has_raw else None
        data = service_data(angle, address)
        return _fresh_angle(broadcasts, "proxy", time, data, raw, True)

    for time in range(10):
        assert angle(time, 0, OTHER_ADDRESS) is None
    assert angle(10, 99) == 99
    assert angle(11, 0, OTHER_ADDRESS) is None
    assert angle(12, 99) == 99
