"""Data and actions shared by the Home Assistant tests."""

from base64 import b64encode
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.bluetooth import (
    generate_advertisement_data,
    generate_ble_device,
    inject_advertisement_with_time_and_source_connectable,
)

from custom_components import mysmartblinds
from custom_components.mysmartblinds.blind.client import BlindClient, RetryPolicy
from custom_components.mysmartblinds.blind.const import (
    LOCAL_NAME,
    SERVICE_DATA_UUID,
    SERVICE_UUID,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.models import (
    BlindState,
    ClockResult,
    Sensors,
    Version,
)
from custom_components.mysmartblinds.blind.sync import SettingsAccess
from custom_components.mysmartblinds.const import (
    CLOSE_DOWN,
    CONF_CLOSE_DIRECTION,
    CONF_KEY,
    CONF_OPEN_POSITION,
    DOMAIN,
)

_TEXTS = json.loads(
    (Path(mysmartblinds.__file__).parent / "translations/en.json").read_text("utf-8")
)
ADDRESS = "11:22:33:44:55:66"
SCANNER_ADDRESS = "AA:BB:CC:DD:EE:FF"
OTHER_ADDRESS = "11:22:33:44:55:77"
KEY = "0102030405ab"
ENTITY = "cover.kitchen"
READY = StatusFlag.CALIBRATED | StatusFlag.PAIRED | StatusFlag.KEY_VALID
VERSION = Version(
    motor_firmware="2.03", bluetooth_firmware="2.00", hardware=13, protocol=3
)


def state(
    angle: int | None = 100,
    battery: int | None = 59,
    status: StatusFlag = READY,
    version: Version | None = None,
    clock: ClockResult | None = None,
) -> BlindState:
    """Return what a connection reports."""
    return BlindState(
        status=status,
        angle=angle,
        sensors=Sensors(
            battery_percent=battery,
            battery_millivolts=3288,
            solar_millivolts=4988,
            window_temperature=21.6,
            battery_temperature=27.3,
            light=16,
        ),
        version=version,
        clock=clock,
    )


def make_mock_client() -> AsyncMock:
    """Return a client that works, and records what it was asked to do."""
    client: AsyncMock = create_autospec(BlindClient, instance=True)
    client.has_unconfirmed_move = False
    client.held = False
    client.key = bytes.fromhex(KEY)

    def replace_key(key: bytes) -> None:
        client.key = key

    client.replace_key.side_effect = replace_key
    client.identify.side_effect = lambda _policy: state()
    client.move.side_effect = lambda angle, _policy: state(
        angle, status=READY | StatusFlag.CLOCK_VALID
    )
    client.read.side_effect = _read
    return client


def _read(
    _: RetryPolicy, *, details: bool = False, settings: SettingsAccess | None = None
) -> BlindState:
    result = None
    if settings is not None:
        result = ClockResult.UNCHANGED
        if (clock := settings.clock()) and clock.due:
            settings.clock_written(clock)
            result = ClockResult.WRITTEN
    return state(
        status=READY | StatusFlag.CLOCK_VALID,
        version=VERSION if details else None,
        clock=result,
    )


def make_entry(
    open_position: int = 50, close_direction: str = CLOSE_DOWN, key: str = KEY
) -> MockConfigEntry:
    """Return the entry of a blind."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_KEY: key},
        options={
            CONF_OPEN_POSITION: open_position,
            CONF_CLOSE_DIRECTION: close_direction,
        },
    )


def cover_state(hass: HomeAssistant) -> str:
    """Return the state of the cover."""
    state = hass.states.get(ENTITY)
    assert state is not None
    return state.state


def value(hass: HomeAssistant, entity_id: str) -> str:
    """Return the state of any entity."""
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


def tilt(hass: HomeAssistant) -> int | None:
    """Return the tilt of the cover."""
    state = hass.states.get(ENTITY)
    assert state is not None
    return state.attributes.get("current_tilt_position")


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up an entry."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def service_data(
    angle: int, address: str = ADDRESS, *, paired: bool = True, pulled: bool = False
) -> bytes:
    """Return what a blind broadcasts."""
    return bytes.fromhex(address.replace(":", ""))[::-1] + bytes(
        [0x80 * paired + pulled, angle]
    )


def raw_packet(
    angle: int | None,
    address: str = ADDRESS,
    *,
    paired: bool = True,
    pulled: bool = False,
) -> bytes:
    """Return a packet as a proxy passes it on. Only some contain an angle."""
    name = LOCAL_NAME.encode()
    packet = b"\x02\x01\x06" + bytes([len(name) + 1, 9]) + name
    if angle is not None:
        packet += b"\x0b\x16\xdd\x0a" + service_data(
            angle, address, paired=paired, pulled=pulled
        )
    return packet


def broadcast(
    hass: HomeAssistant,
    angle: int | None,
    *,
    raw: bytes | None = None,
    at: float | None = None,
    address: str = ADDRESS,
    paired: bool = True,
    name: str | None = LOCAL_NAME,
    data_of: str | None = None,
) -> None:
    """Receive a packet, with service data that may be older than the packet.

    A scanner may also have mixed in the data of another blind.
    """
    data = {}
    if angle is not None:
        data[SERVICE_DATA_UUID] = service_data(angle, data_of or address, paired=paired)
    inject_advertisement_with_time_and_source_connectable(
        hass,
        generate_ble_device(address, name, {}),
        generate_advertisement_data(
            local_name=name, service_data=data, service_uuids=[SERVICE_UUID]
        ),
        monotonic_time_coarse() if at is None else at,
        "local",
        connectable=True,
        raw=raw,
    )


def scanner_device(
    mode: BluetoothScanningMode | None, adapter: str = "hall-proxy"
) -> MagicMock:
    """Return a blind as one scanner hears it."""
    device = MagicMock()
    device.scanner.connectable = True
    device.scanner.requested_mode = mode
    # Automatic scanners are also passive between their active scans.
    device.scanner.current_mode = BluetoothScanningMode.PASSIVE
    device.scanner.adapter = adapter
    device.scanner.source = SCANNER_ADDRESS
    device.scanner.name = f"hall-proxy ({SCANNER_ADDRESS})"
    device.advertisement.rssi = -60
    return device


def bluetooth_device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    """Return the device of a blind."""
    device = dr.async_get(hass).async_get_device_by_connection(
        (dr.CONNECTION_BLUETOOTH, ADDRESS), entry.entry_id
    )
    assert device is not None
    return device


def now() -> float:
    """Return the time on the clock that packets use."""
    return time.monotonic()


def encode_address(address: str) -> str:
    """Return an address as the app writes it."""
    return b64encode(bytes.fromhex(address.replace(":", ""))[::-1]).decode()


def make_backup(
    rooms: dict[str, dict[str, tuple[str, str]]],
    unassigned: dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Return a backup of the app, with an address and a key for each name."""

    def blinds(items: dict[str, tuple[str, str]]) -> list[dict[str, Any]]:
        return [
            {
                "encodedMacAddress": encode_address(address),
                "encodedPasskey": b64encode(bytes.fromhex(key)).decode(),
                "id": f"00000000-0000-4000-8000-{number:012}",
                "name": name,
                "passkeyNeedsChanging": False,
                "reverseRotation": False,
            }
            for number, (name, (address, key)) in enumerate(items.items())
        ]

    return {
        "exportedAt": "2027-01-02T03:04:05-06:00",
        "format": "mysmartblinds-offline-backup",
        "schemaVersion": 1,
        "sourcePlatform": "ios",
        "user": {
            "globalSmartClosePosition": 200,
            "globalSmartOpenPosition": 100,
            "id": "00000000-0000-4000-8000-00000000000A",
            "latitude": 12.5,
            "locationDescription": "Secret Street",
            "longitude": 0,
            "rooms": [
                {
                    "blinds": blinds(items),
                    "defaultClosePosition": 200,
                    "defaultOpenPosition": 100,
                    "energySavingsEnabled": False,
                    "energySavingsPosition": 200,
                    "energySavingsResumeEnabled": False,
                    "energySavingsTemperatureSetPoint": 0,
                    "id": f"00000000-0000-4000-9000-{number:012}",
                    "name": room,
                    "schedule": {"events": [], "scheduleData": "AAECAw=="},
                }
                for number, (room, items) in enumerate(rooms.items())
            ],
            "smartSwitches": [],
            "unassignedBlinds": blinds(unassigned or {}),
        },
    }


def missing_texts(kind: str, result: Any) -> set[str]:
    """Return what a dialog shows without having a text for it."""
    texts = _TEXTS[kind]
    match result["type"]:
        case FlowResultType.ABORT:
            return {result["reason"]} - set(texts["abort"])
        case FlowResultType.SHOW_PROGRESS:
            return {result["progress_action"]} - set(texts["progress"])
        case FlowResultType.MENU | FlowResultType.FORM as shown:
            step = texts["step"].get(result["step_id"])
            if step is None or not step.get("title"):
                return {result["step_id"]}
            if shown is FlowResultType.MENU:
                return set(result["menu_options"]) - set(step["menu_options"])
            schema = result["data_schema"]
            fields = {str(field) for field in schema.schema} if schema else set()
            errors = set((result["errors"] or {}).values())
            return (fields - set(step.get("data", {}))) | (
                errors - set(texts.get("error", {}))
            )
    return set()
