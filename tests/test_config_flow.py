"""Tests for the config flow."""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from datetime import time
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.components.bluetooth import BluetoothScanningMode
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_IMPORT,
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.translation import async_get_translations
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.mysmartblinds.blind.client import USER_POLICY, BlindClient
from custom_components.mysmartblinds.blind.const import CHAR_SCHEDULE, StatusFlag
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindUnexpectedError,
    BlindUnreachableError,
)
from custom_components.mysmartblinds.blind.models import (
    BlindState,
    ScheduleEvent,
    Weekday,
)
from custom_components.mysmartblinds.config_flow import Failure, Result
from custom_components.mysmartblinds.const import (
    CLOSE_DOWN,
    CLOSE_UP,
    CONF_CLOSE_DIRECTION,
    CONF_KEY,
    CONF_OPEN_POSITION,
    DOMAIN,
)
from custom_components.mysmartblinds.coordinator import DATA_FIRST_STATES
from custom_components.mysmartblinds.keys import async_remember_key

from .blind import simulator
from .blind.simulator import UNUSED_ENERGY, SimulatedBlind
from .helpers import (
    ADDRESS,
    KEY,
    OTHER_ADDRESS,
    VERSION,
    broadcast,
    make_backup,
    make_entry,
    make_mock_client,
    missing_texts,
    now,
    setup,
    state,
    tilt,
)

THIRD_ADDRESS = "11:22:33:44:55:88"
MANUAL = {
    CONF_NAME: "Kitchen",
    CONF_ADDRESS: ADDRESS.lower(),
    CONF_KEY: KEY,
    CONF_CLOSE_DIRECTION: CLOSE_UP,
}
NAMES = {"Kitchen": ADDRESS, "Office": OTHER_ADDRESS, "Dining": THIRD_ADDRESS}
NEW_KEY = "0a0b0c0d0e0f"
BACKUP = json.dumps(
    make_backup({"Home": {name: (address, KEY) for name, address in NAMES.items()}})
).encode()
# What the browser has uploaded, by the ID that Home Assistant gave it.
FILES = {
    "00000000-0000-4000-8000-000000000001": BACKUP,
    "00000000-0000-4000-8000-000000000002": b"password: secret",
    "00000000-0000-4000-8000-000000000003": json.dumps(make_backup({})).encode(),
    "00000000-0000-4000-8000-000000000004": json.dumps(
        make_backup(
            {
                "Den": {"Left": (ADDRESS, NEW_KEY)},
                "Hall": {"Left": (OTHER_ADDRESS, KEY)},
            }
        )
    ).encode(),
    "00000000-0000-4000-8000-000000000005": json.dumps(
        make_backup({"Hall": {"Left": (OTHER_ADDRESS, KEY)}})
    ).encode(),
}
UPLOAD, WRONG_FILE, EMPTY_BACKUP, NEW_BACKUP, OTHER_BACKUP = (
    {"backup": file_id} for file_id in FILES
)


@pytest.fixture
def uploads(tmp_path: Path) -> Generator[None]:
    """Provide the uploaded files."""

    @contextmanager
    def process(_: HomeAssistant, file_id: str) -> Generator[Path]:
        if file_id not in FILES:
            raise ValueError("File does not exist")
        path = tmp_path / "backup.json"
        path.write_bytes(FILES[file_id])
        yield path

    with patch(
        "custom_components.mysmartblinds.config_flow.process_uploaded_file", process
    ):
        yield


@pytest.fixture
def clients(bluetooth: None, uploads: None) -> Generator[dict[str, AsyncMock]]:
    """Provide one client for each address."""
    mocks = {
        address: make_mock_client()
        for address in (ADDRESS, OTHER_ADDRESS, THIRD_ADDRESS)
    }
    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient",
        side_effect=lambda name, *_: mocks[NAMES[name]],
    ):
        yield mocks


@pytest.fixture
def key_file_is_broken() -> Generator[None]:
    """Let Home Assistant fail to read the keys that it remembers."""
    with patch(
        "custom_components.mysmartblinds.config_flow.async_remembered_keys",
        side_effect=HomeAssistantError("disk"),
    ):
        yield


async def _start(hass: HomeAssistant, step: str) -> ConfigFlowResult:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    return await flow.async_configure(result["flow_id"], {"next_step_id": step})


async def _submit(
    hass: HomeAssistant, result: ConfigFlowResult, data: dict[str, Any] | None = None
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


async def _import(
    hass: HomeAssistant,
    blinds: list[str],
    direction: str = CLOSE_DOWN,
    upload: dict[str, str] = UPLOAD,
) -> ConfigFlowResult:
    """Upload a backup, choose blinds and wait for the result."""
    result = await _submit(hass, await _start(hass, "import_backup"), upload)
    assert result["step_id"] == "select"
    result = await _submit(
        hass, result, {"blinds": blinds, CONF_CLOSE_DIRECTION: direction}
    )
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await _submit(hass, result)
    await hass.async_block_till_done()
    return result


def _prefilled(result: ConfigFlowResult) -> dict[str, Any]:
    """Return what the fields of a form already contain."""
    schema = result["data_schema"]
    assert schema is not None
    return {
        str(field): (field.description or {}).get("suggested_value")
        for field in schema.schema
    }


def _assert_not_sent_back(result: ConfigFlowResult, secret: str) -> None:
    """Keys that were entered must not return to the browser."""
    assert not [
        value for value in _prefilled(result).values() if value and secret in str(value)
    ]


def _entries(hass: HomeAssistant) -> dict[str, Any]:
    return {
        entry.unique_id or "": entry
        for entry in hass.config_entries.async_entries(DOMAIN)
    }


async def test_no_bluetooth(hass: HomeAssistant, bluetooth: None) -> None:
    """Without an adapter, there is nothing to configure."""
    with patch(
        "custom_components.mysmartblinds.config_flow.async_scanner_count",
        return_value=0,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "no_bluetooth")


# Import


async def test_import(hass: HomeAssistant, clients: dict[str, AsyncMock]) -> None:
    """Every blind gets its own entry, after a single connection."""
    broadcast(hass, None)
    result = await _import(hass, [ADDRESS, OTHER_ADDRESS], CLOSE_UP)
    assert (result["type"], result["reason"]) == (
        FlowResultType.ABORT,
        "import_finished",
    )
    assert result["description_placeholders"] == {
        "added": "Kitchen, Office",
        "unreachable": "–",
        "rejected": "–",
        "reset": "–",
    }
    entries = _entries(hass)
    assert set(entries) == {ADDRESS, OTHER_ADDRESS}
    assert entries[ADDRESS].title == "Kitchen"
    assert entries[ADDRESS].data == {CONF_ADDRESS: ADDRESS, CONF_KEY: KEY}
    assert entries[ADDRESS].options == {
        CONF_OPEN_POSITION: 50,
        CONF_CLOSE_DIRECTION: CLOSE_UP,
    }
    # The state from checking the key is used right away.
    assert tilt(hass) == 50
    assert entries[ADDRESS].runtime_data.data.version == VERSION
    clients[ADDRESS].read.assert_awaited_once_with(USER_POLICY, details=True)
    clients[THIRD_ADDRESS].read.assert_not_called()


async def test_import_reports_problems_and_can_be_repeated(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Blinds that work are added even if others do not."""
    working = clients[ADDRESS].read.side_effect
    clients[ADDRESS].read.side_effect = BlindUnreachableError("asleep")
    clients[OTHER_ADDRESS].read.side_effect = BlindAuthError("no")
    result = await _import(hass, [ADDRESS, OTHER_ADDRESS, THIRD_ADDRESS])
    assert result["description_placeholders"] == {
        "added": "Dining",
        "unreachable": "Kitchen",
        "rejected": "Office",
        "reset": "–",
    }
    assert set(_entries(hass)) == {THIRD_ADDRESS}

    clients[ADDRESS].read.side_effect = working
    result = await _submit(hass, await _start(hass, "import_backup"), UPLOAD)
    schema = result["data_schema"]
    assert schema is not None
    options = schema.schema["blinds"].config["options"]
    assert [option["value"] for option in options] == [ADDRESS, OTHER_ADDRESS]


@pytest.mark.parametrize("error", [RuntimeError("bug"), BlindUnexpectedError("odd")])
async def test_import_survives_unexpected_errors(
    hass: HomeAssistant, clients: dict[str, AsyncMock], error: Exception
) -> None:
    """They count as a blind that did not answer."""
    clients[ADDRESS].read.side_effect = error
    result = await _import(hass, [ADDRESS, OTHER_ADDRESS])
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert (placeholders["added"], placeholders["unreachable"]) == ("Office", "Kitchen")
    clients[ADDRESS].close.assert_awaited()


async def test_import_input_errors(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """The user can correct the file and the selection."""
    result = await _start(hass, "import_backup")
    for upload, error in (
        (WRONG_FILE, "not_a_backup"),
        (EMPTY_BACKUP, "no_blinds_found"),
        # Home Assistant forgets files when it restarts.
        ({"backup": "00000000-0000-4000-8000-000000000009"}, "upload_failed"),
    ):
        result = await _submit(hass, result, upload)
        assert result["errors"] == {"backup": error}
        assert not any(_prefilled(result).values())
    result = await _submit(hass, result, UPLOAD)
    schema = result["data_schema"]
    assert schema is not None
    options = schema.schema["blinds"].config["options"]
    assert options[0]["label"] == f"Kitchen (Home, {ADDRESS})"
    result = await _submit(
        hass, result, {"blinds": [], CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    )
    assert result["errors"] == {"blinds": "none_selected"}


async def test_import_with_nothing_new(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Importing the same file again is harmless."""
    for address in (ADDRESS, OTHER_ADDRESS, THIRD_ADDRESS):
        MockConfigEntry(domain=DOMAIN, unique_id=address).add_to_hass(hass)
    result = await _submit(hass, await _start(hass, "import_backup"), UPLOAD)
    assert result["reason"] == "already_configured"


async def test_closing_the_dialog_disconnects(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Nothing goes on in the background, and nothing is added."""

    async def read(_policy: Any, *, details: bool, settings: Any = None) -> Any:
        await asyncio.sleep(1000)

    clients[ADDRESS].read.side_effect = read
    result = await _submit(hass, await _start(hass, "import_backup"), UPLOAD)
    result = await _submit(
        hass, result, {"blinds": [ADDRESS], CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await asyncio.sleep(0)
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    clients[ADDRESS].close.assert_awaited_once()
    assert not _entries(hass)


async def test_blind_added_meanwhile(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """The existing entry stays as it is."""

    async def read(_policy: Any, *, details: bool, settings: Any = None) -> Any:
        MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, title="First").add_to_hass(
            hass
        )
        return state()

    clients[ADDRESS].read.side_effect = read
    result = await _import(hass, [ADDRESS])
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["added"] == "–"
    assert _entries(hass)[ADDRESS].title == "First"
    # Its next reload must not mistake this state for a new one.
    assert ADDRESS not in hass.data.get(DATA_FIRST_STATES, {})


async def test_import_of_an_ignored_blind(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Ignoring the discovery does not prevent adding the blind on purpose."""
    MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, source=SOURCE_IGNORE).add_to_hass(
        hass
    )
    result = await _import(hass, [ADDRESS])
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["added"] == "Kitchen"
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.source == SOURCE_IMPORT
    assert entry.state is ConfigEntryState.LOADED


# One blind


async def test_manual(hass: HomeAssistant, clients: dict[str, AsyncMock]) -> None:
    """One blind can be added by hand."""
    result = await _submit(hass, await _start(hass, "manual"), MANUAL)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kitchen"
    assert result["data"] == {CONF_ADDRESS: ADDRESS, CONF_KEY: KEY}
    assert result["options"][CONF_CLOSE_DIRECTION] == CLOSE_UP
    assert result["result"].unique_id == ADDRESS


@pytest.mark.parametrize(
    ("changes", "errors"),
    [
        ({CONF_ADDRESS: "nonsense"}, {CONF_ADDRESS: "invalid_address"}),
        ({CONF_KEY: "nonsense!"}, {CONF_KEY: "invalid_key"}),
    ],
)
async def test_manual_input_errors(
    hass: HomeAssistant,
    clients: dict[str, AsyncMock],
    changes: dict[str, str],
    errors: dict[str, str],
) -> None:
    """Mistakes are found without connecting, and can be corrected."""
    result = await _submit(hass, await _start(hass, "manual"), {**MANUAL, **changes})
    assert result["errors"] == errors
    clients[ADDRESS].read.assert_not_called()
    result = await _submit(hass, result, MANUAL)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (BlindUnreachableError("asleep"), "unreachable"),
        (BlindAuthError("no"), "key_rejected"),
        (BlindUnexpectedError("odd"), "unknown"),
        (RuntimeError("bug"), "unknown"),
    ],
)
async def test_manual_connection_errors(
    hass: HomeAssistant, clients: dict[str, AsyncMock], error: Exception, key: str
) -> None:
    """The form stays open, but does not send the key back."""
    working = clients[ADDRESS].read.side_effect
    clients[ADDRESS].read.side_effect = error
    result = await _submit(hass, await _start(hass, "manual"), MANUAL)
    assert result["errors"] == {"base": key}
    assert _prefilled(result)[CONF_NAME] == "Kitchen"
    _assert_not_sent_back(result, KEY)
    clients[ADDRESS].read.side_effect = working
    result = await _submit(hass, result, MANUAL)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_manual_blind_was_reset(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """The dialog leads to pairing, as no key can work."""
    clients[ADDRESS].read.side_effect = BlindAuthError("no", was_reset=True)
    result = await _submit(hass, await _start(hass, "manual"), MANUAL)
    assert (result["step_id"], result["errors"]) == (
        "reset_help",
        {"base": "was_reset"},
    )
    result = await _submit(hass, result, {})
    assert result["progress_action"] == "wait_for_pull"
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_closing_the_form_disconnects(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Otherwise, the next attempt would compete with this one."""
    closed = asyncio.Event()

    async def read(_policy: Any, *, details: bool, settings: Any = None) -> Any:
        await closed.wait()
        raise BlindUnreachableError("closed")

    async def close() -> None:
        closed.set()

    clients[ADDRESS].read.side_effect = read
    clients[ADDRESS].close.side_effect = close
    result = await _start(hass, "manual")
    submit = hass.async_create_task(_submit(hass, result, MANUAL))
    await asyncio.sleep(0.01)
    hass.config_entries.flow.async_abort(result["flow_id"])
    with pytest.raises(UnknownFlow):
        await asyncio.wait_for(submit, 1)


async def test_manual_duplicate(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """A blind cannot be added twice."""
    make_entry().add_to_hass(hass)
    result = await _submit(hass, await _start(hass, "manual"), MANUAL)
    assert result["reason"] == "already_configured"
    clients[ADDRESS].read.assert_not_called()


# Discovery


async def _discover(
    hass: HomeAssistant, angle: int | None = 99, *, paired: bool = True
) -> list[Any]:
    broadcast(hass, angle, paired=paired)
    await hass.async_block_till_done(wait_background_tasks=True)
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def _choose(
    hass: HomeAssistant, menu: ConfigFlowResult, step: str
) -> ConfigFlowResult:
    return await _submit(hass, menu, {"next_step_id": step})


async def test_discovery(hass: HomeAssistant, clients: dict[str, AsyncMock]) -> None:
    """Hearing a blind is enough to offer it."""
    (flow,) = await _discover(hass)
    assert flow["context"]["title_placeholders"] == {CONF_NAME: "Blind 55:66"}
    clients[ADDRESS].read.assert_not_called()
    result = await _choose(hass, flow, "enter_key")
    assert _prefilled(result)[CONF_NAME] is None
    data = {CONF_NAME: "Kitchen", CONF_KEY: "bad", CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    result = await _submit(hass, flow, data)
    assert result["errors"] == {CONF_KEY: "invalid_key"}
    _assert_not_sent_back(result, "bad")
    result = await _submit(hass, flow, {**data, CONF_KEY: KEY})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ADDRESS


async def test_discovery_of_a_removed_blind(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Its key is still known, but can be replaced if it no longer works."""
    await async_remember_key(hass, ADDRESS, KEY)
    (flow,) = await _discover(hass)
    working = clients[ADDRESS].read.side_effect
    clients[ADDRESS].read.side_effect = BlindAuthError("reset meanwhile")
    data = {CONF_NAME: "Kitchen", CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    result = await _submit(hass, flow, data)
    assert (result["step_id"], result["menu_options"]) == (
        "known_key_rejected",
        ["enter_key", "reset_help"],
    )
    result = await _choose(hass, flow, "enter_key")
    assert result["data_schema"] is not None
    keys = [key for key in result["data_schema"].schema if key == CONF_KEY]
    assert isinstance(keys[0], probatio.Required)
    clients[ADDRESS].read.side_effect = working
    result = await _submit(hass, flow, {**data, CONF_KEY: "060504030201"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEY] == "060504030201"


async def test_discovery_without_a_key(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """A remembered key is used if the field stays empty."""
    await async_remember_key(hass, ADDRESS, KEY)
    (flow,) = await _discover(hass)
    result = await _submit(
        hass, flow, {CONF_NAME: "Kitchen", CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEY] == KEY


async def test_discovery_of_other_blinds(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Blinds that are set up are not offered."""
    await setup(hass, make_entry())
    assert not await _discover(hass)


@pytest.mark.parametrize(
    ("angle", "paired", "options"),
    [
        (99, True, ["enter_key", "reset_help"]),
        (99, False, ["pair", "enter_key"]),
        (None, False, ["pair", "enter_key", "reset_help"]),
    ],
)
async def test_ways_to_get_a_key(
    hass: HomeAssistant,
    clients: dict[str, AsyncMock],
    angle: int | None,
    paired: bool,
    options: list[str],
) -> None:
    """They depend on whether the blind has one, which may not be known yet."""
    (flow,) = await _discover(hass, angle, paired=paired)
    # This is what opening the dialog does. It must not start anything.
    for _ in range(2):
        result = await _submit(hass, flow)
        assert (result["type"], result["step_id"]) == (
            FlowResultType.MENU,
            "discovered",
        )
        assert result["menu_options"] == options
    await hass.async_block_till_done(wait_background_tasks=True)
    clients[ADDRESS].pair.assert_not_called()


async def test_discovered_blind_was_reset(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Then no key works, so the dialog leads to pairing."""
    (flow,) = await _discover(hass)
    await _choose(hass, flow, "enter_key")
    clients[ADDRESS].read.side_effect = BlindAuthError("no", was_reset=True)
    result = await _submit(
        hass,
        flow,
        {CONF_NAME: "Kitchen", CONF_KEY: KEY, CONF_CLOSE_DIRECTION: CLOSE_DOWN},
    )
    assert (result["step_id"], result["errors"]) == (
        "reset_help",
        {"base": "was_reset"},
    )


async def test_remembered_key_stays_optional(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Trying again must not suddenly require a key that nobody has written down."""
    await async_remember_key(hass, ADDRESS, KEY)
    (flow,) = await _discover(hass)
    working = clients[ADDRESS].read.side_effect
    clients[ADDRESS].read.side_effect = BlindUnreachableError("asleep")
    data = {CONF_NAME: "Kitchen", CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    result = await _submit(hass, flow, data)
    assert result["errors"] == {"base": "unreachable"}
    clients[ADDRESS].read.side_effect = working
    result = await _submit(hass, flow, data)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_removed_blind_is_offered_again(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Its remembered key is only used there, also for blinds that were imported."""
    broadcast(hass, 99)
    await _import(hass, [ADDRESS])
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    await hass.config_entries.async_remove(_entries(hass)[ADDRESS].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    result = await _submit(
        hass, flow, {CONF_NAME: "Kitchen", CONF_CLOSE_DIRECTION: CLOSE_DOWN}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


# A new key


def _reauth_flows(hass: HomeAssistant) -> list[Any]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def _open_key_form(
    hass: HomeAssistant, entry: MockConfigEntry, source: str
) -> ConfigFlowResult:
    if source == SOURCE_REAUTH:
        result: ConfigFlowResult = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
    else:
        result = await entry.start_reconfigure_flow(hass)
        assert result["step_id"] == "reconfigure"
    assert result["description_placeholders"] is not None
    assert result["description_placeholders"][CONF_NAME] == "Kitchen"
    assert result["menu_options"] == ["new_key_backup", "new_key", "reset_help"]
    result = await _choose(hass, result, "new_key")
    assert result["step_id"] == "new_key"
    return result


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_new_key_of_an_unloaded_blind(
    hass: HomeAssistant, blind: SimulatedBlind, source: str
) -> None:
    """The blind was reset, so its old schedule must not come back."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, 100)
    daily = ScheduleEvent(at=time(17), days=frozenset(Weekday), angle=0)
    await entry.runtime_data.async_set_schedule([daily])
    assert blind.controller[CHAR_SCHEDULE][4:8] != b"\xff" * 4
    assert await hass.config_entries.async_unload(entry.entry_id)
    blind.set_up(b"\xff" * 72, UNUSED_ENERGY)
    blind.flags &= ~StatusFlag.CLOCK_VALID
    blind.key = bytes.fromhex(NEW_KEY)
    result = await _open_key_form(hass, entry, source)
    result = await _submit(hass, result, {CONF_KEY: NEW_KEY})
    assert result["reason"] == f"{source}_successful"
    await hass.async_block_till_done()
    broadcast(hass, 100)
    await entry.runtime_data.async_check()
    assert not blind.runs_schedule
    schedule = entry.runtime_data.data.schedule
    assert schedule is None or not schedule.events


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_new_key(
    hass: HomeAssistant, clients: dict[str, AsyncMock], source: str
) -> None:
    """It is tried first, and the blind works without connecting again."""
    client = clients[ADDRESS]
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    result = await _open_key_form(hass, entry, source)
    working = client.read.side_effect
    result = await _submit(hass, result, {CONF_KEY: "secret"})
    assert result["errors"] == {CONF_KEY: "invalid_key"}
    client.read.assert_not_called()
    for error, message in (
        (BlindAuthError("x"), "key_rejected"),
        (BlindUnreachableError("x"), "unreachable"),
    ):
        client.read.side_effect = error
        result = await _submit(hass, result, {CONF_KEY: NEW_KEY})
        assert result["errors"] == {"base": message}
        _assert_not_sent_back(result, NEW_KEY)
        assert entry.data[CONF_KEY] == KEY
    client.read.side_effect = working
    client.read.reset_mock()
    client.paused.reset_mock()
    result = await _submit(hass, result, {CONF_KEY: NEW_KEY.upper()})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == f"{source}_successful"
    assert entry.data == {CONF_ADDRESS: ADDRESS, CONF_KEY: NEW_KEY}
    assert entry.state is ConfigEntryState.LOADED
    # Commands had to wait meanwhile.
    client.paused.assert_called_once()
    client.replace_key.assert_called_once_with(bytes.fromhex(NEW_KEY))
    client.read.assert_awaited_once()
    assert tilt(hass) == 50
    assert not hass.data.get(DATA_FIRST_STATES)
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_command_while_a_key_is_checked(
    hass: HomeAssistant, bluetooth: None, source: str
) -> None:
    """It waits, and is then carried out with the new key."""
    blind = SimulatedBlind()
    with (
        patch(
            "custom_components.mysmartblinds.coordinator.BlindClient",
            side_effect=lambda name, key, _, limiter: BlindClient(
                name, key, blind.get_device, limiter, blind.connect
            ),
        ),
        patch.object(simulator, "STEPS_PER_SECOND", 2000),
    ):
        entry = make_entry(key=NEW_KEY)
        await setup(hass, entry)
        broadcast(hass, None)
        form = await _open_key_form(hass, entry, source)
        checking = hass.async_create_task(_submit(hass, form, {CONF_KEY: KEY}))
        await asyncio.sleep(0.5)
        assert blind.link is not None
        await entry.runtime_data.async_move(150)
        result = await checking
    assert result["reason"] == f"{source}_successful"
    assert blind.moves == [150]
    assert tilt(hass) == 75
    blind.switch_off()


async def test_reload_while_a_key_is_checked(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """What was started meanwhile still has the old key."""
    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient", return_value=client
    ) as create:
        entry = make_entry()
        await setup(hass, entry)
        form = await _open_key_form(hass, entry, SOURCE_RECONFIGURE)

        async def read(*_: Any, **__: Any) -> BlindState:
            assert await hass.config_entries.async_reload(entry.entry_id)
            return state()

        client.read.side_effect = read
        result = await _submit(hass, form, {CONF_KEY: NEW_KEY})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert create.call_args.args[1] == bytes.fromhex(NEW_KEY)


async def test_leftovers_after_a_new_key(
    hass: HomeAssistant, client: AsyncMock
) -> None:
    """An adapter merges an old angle into packets after the key was checked."""
    entry = make_entry()
    await setup(hass, entry)
    start = now()
    with patch(
        "custom_components.mysmartblinds.coordinator.bluetooth.async_scanner_by_source"
    ) as scanner:
        scanner.return_value.current_mode = BluetoothScanningMode.ACTIVE
        for second in range(7):
            broadcast(hass, 200, at=start + second)
        await hass.async_block_till_done()
        assert tilt(hass) == 100
        client.read.side_effect = lambda _policy, *, details=False, settings=None: (
            state(0)
        )
        form = await _open_key_form(hass, entry, SOURCE_RECONFIGURE)
        await _submit(hass, form, {CONF_KEY: NEW_KEY})
        for second in (9, 10):
            broadcast(hass, 200, at=start + second)
        await hass.async_block_till_done()
    assert tilt(hass) == 0


async def test_new_key_for_a_blind_that_was_reset(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """No key can work, so the dialog explains how to pair it."""
    entry = make_entry()
    await setup(hass, entry)
    form = await _open_key_form(hass, entry, SOURCE_REAUTH)
    clients[ADDRESS].read.side_effect = BlindAuthError("x", was_reset=True)
    result = await _submit(hass, form, {CONF_KEY: NEW_KEY})
    assert (result["step_id"], result["errors"]) == (
        "reset_help",
        {"base": "was_reset"},
    )
    assert entry.data[CONF_KEY] == KEY


@pytest.mark.parametrize("works", [True, False])
async def test_blind_removed_while_a_key_is_checked(
    hass: HomeAssistant, clients: dict[str, AsyncMock], works: bool
) -> None:
    """Someone else may do that."""
    entry = make_entry()
    await setup(hass, entry)
    form = await _open_key_form(hass, entry, SOURCE_RECONFIGURE)

    async def read(*_: Any, **__: Any) -> Any:
        await hass.config_entries.async_remove(entry.entry_id)
        if works:
            return state()
        raise BlindUnreachableError("asleep")

    clients[ADDRESS].read.side_effect = read
    result = await _submit(hass, form, {CONF_KEY: NEW_KEY})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "entry_removed")
    texts = await async_get_translations(hass, "en", "config", [DOMAIN])
    assert f"component.{DOMAIN}.config.abort.entry_removed" in texts
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert not hass.data.get(DATA_FIRST_STATES)


async def test_new_key_for_a_damaged_one(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """The entry could not even be loaded."""
    entry = make_entry(key="damaged")
    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient",
        side_effect=BlindClient,
    ):
        await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = _reauth_flows(hass)
    await _choose(hass, flow, "new_key")
    result = await _submit(hass, flow, {CONF_KEY: NEW_KEY})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert hass.config_entries.async_loaded_entries(DOMAIN) == [entry]
    clients[ADDRESS].paused.assert_not_called()
    # What the check read is used.
    broadcast(hass, None)
    await hass.async_block_till_done()
    assert tilt(hass) == 50


async def test_rejected_key(hass: HomeAssistant, clients: dict[str, AsyncMock]) -> None:
    """The request survives a restart, and a success withdraws it."""
    client = clients[ADDRESS]
    entry = make_entry()
    await setup(hass, entry)
    working = client.move.side_effect
    client.move.side_effect = BlindAuthError("x")
    for _ in range(2):
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_move(0)
        await hass.async_block_till_done()
        assert len(_reauth_flows(hass)) == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(_reauth_flows(hass)) == 1
    client.move.side_effect = working
    await entry.runtime_data.async_move(0)
    await hass.async_block_till_done()
    assert not _reauth_flows(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not _reauth_flows(hass)


async def test_success_leaves_the_users_own_form_open(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """Only requests that nobody asked for go away by themselves."""
    entry = make_entry()
    await setup(hass, entry)
    await _open_key_form(hass, entry, SOURCE_RECONFIGURE)
    await entry.runtime_data.async_move(0)
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1


async def test_rejection_after_unloading(
    hass: HomeAssistant, clients: dict[str, AsyncMock]
) -> None:
    """A command that ends late asks for nothing."""
    entry = make_entry()
    await setup(hass, entry)
    coordinator = entry.runtime_data
    await hass.config_entries.async_unload(entry.entry_id)
    clients[ADDRESS].move.side_effect = BlindAuthError("x")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_move(0)
    await hass.async_block_till_done()
    assert not _reauth_flows(hass)


# Options


async def test_options(hass: HomeAssistant, clients: dict[str, AsyncMock]) -> None:
    """Changes apply at once, without a connection."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert (result["step_id"], result["menu_options"]) == (
        "init",
        ["settings", "calibrate"],
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_OPEN_POSITION: 40.0, CONF_CLOSE_DIRECTION: CLOSE_UP}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_OPEN_POSITION: 40, CONF_CLOSE_DIRECTION: CLOSE_UP}
    cover = hass.states.get("cover.kitchen")
    assert cover is not None
    assert cover.attributes["open_tilt_position"] == 40
    clients[ADDRESS].read.assert_not_called()


def test_every_problem_has_a_text() -> None:
    """Also those that no test causes."""
    problems = {str(reason.value) for reason in (*Result, *Failure)}
    form = {"type": FlowResultType.FORM, "step_id": "new_blind", "data_schema": None}
    assert missing_texts("config", form | {"errors": {"base": "x"}}) == {"x"}
    errors = {problem: problem for problem in problems}
    assert not missing_texts("config", form | {"errors": errors})


async def test_import_of_blinds_with_the_same_name(
    hass: HomeAssistant, blind: SimulatedBlind, uploads: None
) -> None:
    """The result says which one did not answer."""
    blind.key = bytes.fromhex(NEW_KEY)
    result = await _import(hass, [ADDRESS, OTHER_ADDRESS], upload=NEW_BACKUP)
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["added"] == f"Left (Den, {ADDRESS})"
    assert placeholders["unreachable"] == f"Left (Hall, {OTHER_ADDRESS})"
    assert _entries(hass)[ADDRESS].title == "Left"


async def test_import_without_the_remembered_keys(
    hass: HomeAssistant, clients: dict[str, AsyncMock], key_file_is_broken: None
) -> None:
    """The keys in the backup are enough for the other blinds."""
    clients[OTHER_ADDRESS].read.side_effect = BlindAuthError("x")
    result = await _import(hass, [ADDRESS, OTHER_ADDRESS])
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["added"] == "Kitchen"
    # The log says why, and another try may work.
    assert placeholders["unreachable"] != "–"


async def test_import_of_an_older_key(
    hass: HomeAssistant, blind: SimulatedBlind, uploads: None
) -> None:
    """Home Assistant may have paired the blind after the backup was made."""
    await async_remember_key(hass, ADDRESS, "060504030201")
    await async_remember_key(hass, ADDRESS, NEW_KEY)
    await async_remember_key(hass, ADDRESS, KEY)
    blind.key = bytes.fromhex(NEW_KEY)
    result = await _import(hass, [ADDRESS])
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["added"] == "Kitchen"
    assert _entries(hass)[ADDRESS].data[CONF_KEY] == NEW_KEY


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_new_key_from_a_backup(
    hass: HomeAssistant, clients: dict[str, AsyncMock], source: str
) -> None:
    """The app does not show keys, but its backup contains them."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, None)
    result = await (
        entry.start_reauth_flow(hass)
        if source == SOURCE_REAUTH
        else entry.start_reconfigure_flow(hass)
    )
    result = await _submit(hass, result, {"next_step_id": "new_key_backup"})
    assert result["step_id"] == "new_key_backup"
    for upload, error in (
        (WRONG_FILE, "not_a_backup"),
        (OTHER_BACKUP, "not_in_backup"),
    ):
        result = await _submit(hass, result, upload)
        assert result["errors"] == {"backup": error}
    working = clients[ADDRESS].read.side_effect
    clients[ADDRESS].read.side_effect = BlindAuthError("x")
    result = await _submit(hass, result, UPLOAD)
    assert result["errors"] == {"base": "key_rejected"}
    clients[ADDRESS].read.side_effect = working
    result = await _submit(hass, result, NEW_BACKUP)
    assert result["reason"] == f"{source}_successful"
    assert entry.data[CONF_KEY] == NEW_KEY


@pytest.mark.parametrize(
    ("step", "data"),
    [
        ("new_key_backup", NEW_BACKUP),
        ("new_key", {CONF_KEY: NEW_KEY}),
        ("reset_help", {"has_key": True}),
    ],
)
async def test_blind_is_removed_while_the_dialog_is_open(
    hass: HomeAssistant,
    clients: dict[str, AsyncMock],
    step: str,
    data: dict[str, Any],
) -> None:
    """The dialog says so, instead of failing."""
    entry = make_entry()
    await setup(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    result = await _submit(hass, result, {"next_step_id": step})
    with patch.object(hass.config_entries, "async_get_entry", return_value=None):
        result = await _submit(hass, result, data)
    assert result["reason"] == "entry_removed"
