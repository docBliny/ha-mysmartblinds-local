"""Tests for pairing blinds from Home Assistant, with a simulated blind."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.mysmartblinds import keys, pairing
from custom_components.mysmartblinds.blind.client import BlindClient
from custom_components.mysmartblinds.blind.const import (
    CHAR_SCHEDULE,
    LOCAL_NAME,
    StatusFlag,
)
from custom_components.mysmartblinds.blind.exceptions import (
    BlindAuthError,
    BlindBusyError,
    BlindError,
    BlindUnreachableError,
)
from custom_components.mysmartblinds.blind.settings import Settings
from custom_components.mysmartblinds.config_flow import CONF_OTHER_BLIND
from custom_components.mysmartblinds.const import (
    CLOSE_UP,
    CONF_CLOSE_DIRECTION,
    CONF_KEY,
    DOMAIN,
)
from custom_components.mysmartblinds.coordinator import DATA_PAIRINGS, BlindCoordinator
from custom_components.mysmartblinds.keys import (
    async_remember_key,
    async_remembered_keys,
    async_save_new_key,
)

from .blind.simulator import KEPT_SCHEDULE, Fault, SimulatedBlind
from .helpers import (
    ADDRESS,
    KEY,
    OTHER_ADDRESS,
    broadcast,
    make_entry,
    now,
    raw_packet,
    service_data,
    setup,
    tilt,
)

_sleep = asyncio.sleep
# The fixture below replaces it.
READ_KEYS = keys._read_keys  # noqa: SLF001
SAVE = "custom_components.mysmartblinds.pairing.async_save_new_key"
BLUETOOTH = "custom_components.mysmartblinds.pairing.bluetooth"
NAME = {CONF_NAME: "Kitchen", CONF_CLOSE_DIRECTION: CLOSE_UP}


def test_reading_a_saved_key(tmp_path: Path) -> None:
    """Whatever is wrong with the file, the key does not count as saved."""
    file = tmp_path / "keys"
    file.write_text(json.dumps({"data": {ADDRESS: [KEY]}}), encoding="utf-8")
    assert READ_KEYS(str(file)) == {ADDRESS: [KEY]}
    for damaged in ("", "[]", '{"data": 1}', "{}"):
        file.write_text(damaged, encoding="utf-8")
        assert READ_KEYS(str(file)) != {ADDRESS: [KEY]}
    assert READ_KEYS(str(tmp_path)) is None


@pytest.fixture
def new_blind(blind: SimulatedBlind) -> SimulatedBlind:
    """Return a blind that has no key and no positions."""
    blind.factory_reset()
    return blind


def _pull(
    hass: HomeAssistant,
    address: str = ADDRESS,
    *,
    paired: bool = False,
    at: float | None = None,
) -> None:
    packet = raw_packet(37, address, paired=paired, pulled=True)
    broadcast(hass, 37, raw=packet, address=address, paired=paired, at=at)


async def _start(hass: HomeAssistant) -> ConfigFlowResult:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["menu_options"] == ["pair", "import_backup", "manual", "reset_help"]
    return await flow.async_configure(result["flow_id"], {"next_step_id": "pair"})


async def _next(
    hass: HomeAssistant, result: ConfigFlowResult, data: dict[str, Any] | None = None
) -> ConfigFlowResult:
    """Go on, and wait as long as there is some progress."""
    if data is not None:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done()
    while result["type"] in (
        FlowResultType.SHOW_PROGRESS,
        FlowResultType.SHOW_PROGRESS_DONE,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
        await hass.async_block_till_done()
    return result


async def _run_tasks() -> None:
    """Let other tasks run. Waiting for all of them would include the dialog."""
    for _ in range(10):
        await _sleep(0)


def _flows(hass: HomeAssistant) -> list[Any]:
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


def _entry(hass: HomeAssistant) -> Any:
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    return entry


async def test_new_blind(hass: HomeAssistant, new_blind: SimulatedBlind) -> None:
    """A pull shows which blind is meant. Nothing changes on it before the name."""
    broadcast(hass, 37, paired=False)
    result = await _start(hass)
    assert (result["type"], result["progress_action"]) == (
        FlowResultType.SHOW_PROGRESS,
        "wait_for_pull",
    )
    _pull(hass)
    result = await _next(hass, result)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "new_blind")
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders[CONF_ADDRESS] == ADDRESS
    assert new_blind.connections == 0
    result = await _next(hass, result, NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = _entry(hass)
    assert entry.title == "Kitchen"
    assert entry.unique_id == ADDRESS
    assert entry.options[CONF_CLOSE_DIRECTION] == CLOSE_UP
    assert bytes.fromhex(entry.data[CONF_KEY]) == new_blind.key
    assert new_blind.is_paired
    assert (await async_remembered_keys(hass, ADDRESS))[0] == entry.data[CONF_KEY]
    assert entry.state is ConfigEntryState.LOADED
    # Other dialogs about this blind are gone, and it is not offered again.
    assert not _flows(hass)
    # It does not know its positions, so the calibration comes next.
    (_, options_flow) = result["next_flow"]
    (flow,) = hass.config_entries.options.async_progress()
    assert (flow["flow_id"], flow["step_id"]) == (options_flow, "calibrate")
    assert tilt(hass) is None


async def test_calibrated_blind_needs_nothing_else(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """For example, if only pairing was interrupted earlier."""
    new_blind.flags |= StatusFlag.CALIBRATED
    new_blind.points = {1: 200, 2: 100, 3: 0}
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, await _next(hass, result), NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "next_flow" not in result


async def test_calibration_that_cannot_start(
    hass: HomeAssistant, new_blind: SimulatedBlind, caplog: pytest.LogCaptureFixture
) -> None:
    """The blind has been added all the same."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    with patch.object(
        hass.config_entries.options, "async_init", side_effect=RuntimeError("bug")
    ):
        result = await _next(hass, result, NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "Could not start the calibration" in caplog.text


async def test_what_counts_as_a_pull(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Old packets and blinds that do not take part must not be mistaken for it."""
    _pull(hass)
    before = now() - 1
    result = await _start(hass)
    broadcast(hass, 37, raw=raw_packet(None), paired=False)
    broadcast(hass, 37, raw=raw_packet(37, paired=False), paired=False)
    _pull(hass, at=before)
    # An adapter merges the last pull into later packets.
    broadcast(hass, 37, paired=False)
    await _run_tasks()
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    _pull(hass)
    result = await _next(hass, result)
    assert result["step_id"] == "new_blind"


async def test_pull_of_another_blind(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """A scanner may attribute it to the wrong one, which must not be paired."""
    result = await _start(hass)
    packet = raw_packet(37, OTHER_ADDRESS, paired=False, pulled=True)
    broadcast(hass, 37, raw=packet, paired=False, data_of=OTHER_ADDRESS)
    await _run_tasks()
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    _pull(hass, OTHER_ADDRESS)
    result = await _next(hass, result)
    assert result["description_placeholders"] is not None
    assert result["description_placeholders"][CONF_ADDRESS] == OTHER_ADDRESS


async def test_pull_heard_by_an_adapter(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """It has no raw packets, but the change shows that the data is new."""
    result = await _start(hass)
    broadcast(hass, 37, paired=False)
    with patch(
        "tests.helpers.service_data",
        return_value=service_data(37, paired=False, pulled=True),
    ):
        broadcast(hass, 37)
    result = await _next(hass, result)
    assert result["step_id"] == "new_blind"


async def test_blind_of_a_neighbour(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """The user can tell that it is another one, which then stays as it is."""
    result = await _start(hass)
    _pull(hass, OTHER_ADDRESS)
    result = await _next(hass, result)
    assert result["description_placeholders"] is not None
    assert result["description_placeholders"][CONF_ADDRESS] == OTHER_ADDRESS
    flow = hass.config_entries.flow
    result = await flow.async_configure(
        result["flow_id"], {**NAME, CONF_OTHER_BLIND: True}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert new_blind.connections == 0
    _pull(hass, OTHER_ADDRESS)
    _pull(hass)
    result = await _next(hass, result)
    assert result["description_placeholders"] is not None
    assert result["description_placeholders"][CONF_ADDRESS] == ADDRESS


@pytest.mark.parametrize(
    ("name", "data_of", "is_offered"),
    [
        ("Remote", OTHER_ADDRESS, False),
        (None, OTHER_ADDRESS, False),
        # Its own data, or its name, shows that it is a blind.
        (None, ADDRESS, True),
        (LOCAL_NAME, OTHER_ADDRESS, True),
    ],
)
async def test_what_is_discovered(
    hass: HomeAssistant,
    new_blind: SimulatedBlind,
    name: str | None,
    data_of: str,
    is_offered: bool,
) -> None:
    """A scanner may attribute the scan response of a blind to another device."""
    broadcast(hass, 37, name=name, data_of=data_of)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_flows(hass)) == is_offered
    # A blind that was turned away is offered as soon as its name is heard.
    broadcast(hass, 37, data_of=data_of)
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _flows(hass)
    assert flow["step_id"] == "discovered"


async def test_nobody_pulls(hass: HomeAssistant, new_blind: SimulatedBlind) -> None:
    """The user can try again as often as necessary."""
    with patch.object(pairing, "PULL_TIMEOUT", 0):
        result = await _next(hass, await _start(hass))
    assert (result["step_id"], result["errors"]) == ("pair_retry", {"base": "no_pull"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    _pull(hass)
    assert (await _next(hass, result))["step_id"] == "new_blind"


async def test_error_while_waiting(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Problems of the Bluetooth integration do not break the dialog."""
    with patch(f"{BLUETOOTH}.async_register_callback", side_effect=RuntimeError("bug")):
        result = await _next(hass, await _start(hass))
    assert (result["step_id"], result["errors"]) == ("pair_retry", {"base": "unknown"})


async def test_scanning(hass: HomeAssistant, new_blind: SimulatedBlind) -> None:
    """Scans go on until the pull, even if some fail."""
    scans = []
    running = 0

    async def scan(_: HomeAssistant, duration: float) -> None:
        nonlocal running
        scans.append(duration)
        if len(scans) == 1:
            raise RuntimeError("bug")
        running += 1
        try:
            await asyncio.Event().wait()
        finally:
            running -= 1

    with (
        patch(f"{BLUETOOTH}.async_request_active_scan", side_effect=scan),
        patch("asyncio.sleep", side_effect=lambda _: _run_tasks()),
    ):
        result = await _start(hass)
        for _ in range(3):
            await _run_tasks()
        assert scans == [pairing.SCAN_SECONDS] * 2
        assert running == 1
        _pull(hass)
        await _next(hass, result)
    assert running == 0


@pytest.mark.parametrize("step", ["connect", "read key"])
async def test_failure_while_pairing(
    hass: HomeAssistant, new_blind: SimulatedBlind, step: str
) -> None:
    """Trying again does not need another pull."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    new_blind.faults.append(Fault(step, error=RuntimeError("bug"), times=99))
    result = await _next(hass, result, NAME)
    assert (result["step_id"], result["errors"]) == ("pair_retry", {"base": "unknown"})
    assert not hass.config_entries.async_entries(DOMAIN)
    new_blind.faults.clear()
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _entry(hass).title == "Kitchen"


@pytest.mark.parametrize("error", [BlindError("no"), RuntimeError("bug")])
async def test_refusal_while_pairing(
    hass: HomeAssistant, new_blind: SimulatedBlind, error: Exception
) -> None:
    """Loading the page again shows the same message, and changes nothing."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    with patch.object(BlindClient, "pair", side_effect=error):
        result = await _next(hass, result, NAME)
    configure = hass.config_entries.flow.async_configure
    for shown in (result, await configure(result["flow_id"])):
        assert shown["step_id"] == "pair_retry"
        assert shown["errors"] == {"base": "unknown"}
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_key_that_cannot_be_saved(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Then the blind must not be told to use it."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    with patch("custom_components.mysmartblinds.keys._read_keys", return_value=None):
        result = await _next(hass, result, NAME)
    assert result["errors"] == {"base": "key_not_saved"}
    assert not new_blind.is_paired
    assert (await _next(hass, result, {}))["type"] is FlowResultType.CREATE_ENTRY


async def test_missing_blind(hass: HomeAssistant, new_blind: SimulatedBlind) -> None:
    """The message says so, instead of asking for another reset."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    with patch.object(
        BlindClient, "pair", side_effect=BlindUnreachableError("out of range")
    ):
        result = await _next(hass, result, NAME)
    assert result["errors"] == {"base": "unreachable"}


async def test_pulling_another_blind_than_the_discovered_one(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Nobody can tell from an address which blind was discovered."""
    broadcast(hass, 37, paired=False)
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _flows(hass)
    configure = hass.config_entries.flow.async_configure
    result = await configure(flow["flow_id"], {"next_step_id": "pair"})
    _pull(hass, OTHER_ADDRESS)
    result = await _next(hass, result)
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders[CONF_ADDRESS] == OTHER_ADDRESS
    result = await _next(hass, result, NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == OTHER_ADDRESS
    assert "next_flow" in result
    # The first one is still offered.
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _flows(hass)
    assert flow["context"]["unique_id"] == ADDRESS


async def test_ignored_blind(hass: HomeAssistant, new_blind: SimulatedBlind) -> None:
    """Ignoring the discovery does not prevent pairing the blind on purpose."""
    MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, source=SOURCE_IGNORE).add_to_hass(
        hass
    )
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, await _next(hass, result), NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _entry(hass).source == SOURCE_USER


async def test_ignored_blind_is_offered_after_pairing(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Only Home Assistant knows its key now, so it must be possible to add it."""
    MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, source=SOURCE_IGNORE).add_to_hass(
        hass
    )
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    configure = hass.config_entries.flow.async_configure
    result = await configure(result["flow_id"], NAME)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert new_blind.is_paired
    assert not hass.config_entries.async_entries(DOMAIN)
    (flow,) = _flows(hass)
    result = await _next(
        hass, {**result, "flow_id": flow["flow_id"]}, {**NAME, CONF_NAME: " "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Blind {ADDRESS[-5:]}"


async def test_adding_a_paired_blind_by_its_address(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Home Assistant may know several keys, and only one of them works."""
    for key in (KEY, "0a0b0c0d0e0f"):
        await async_save_new_key(hass, ADDRESS, key)
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    await flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    data = {**NAME, CONF_ADDRESS: OTHER_ADDRESS}
    result = await _next(hass, result, data)
    assert result["errors"] == {CONF_KEY: "invalid_key"}
    result = await _next(hass, result, {**data, CONF_ADDRESS: ADDRESS})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEY] == KEY


async def test_default_name_after_pulling_another_blind(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """A name that contains an address must not go to another blind."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    await flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    data = {**NAME, CONF_NAME: "", CONF_ADDRESS: ADDRESS, CONF_KEY: KEY}
    result = await _next(hass, result, data)
    assert result["step_id"] == "reset_help"
    result = await flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    _pull(hass, OTHER_ADDRESS)
    result = await _next(hass, result)
    assert result["step_id"] == "new_blind"
    schema = result["data_schema"]
    assert schema is not None
    name = next(field for field in schema.schema if field == CONF_NAME)
    assert name.default() == f"Blind {OTHER_ADDRESS[-5:]}"


async def test_listening_during_a_reset(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """A reset counts as a pull, so we must listen before it is finished."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(
        result["flow_id"], {"next_step_id": "reset_help"}
    )
    # Loading the page again changes nothing.
    for shown in (result, await flow.async_configure(result["flow_id"])):
        assert (shown["type"], shown["step_id"]) == (FlowResultType.FORM, "reset_new")
    result = await flow.async_configure(result["flow_id"], {})
    assert result["progress_action"] == "wait_for_reset"
    broadcast(hass, 37, paired=False)
    _pull(hass)
    result = await _next(hass, result)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "new_blind")
    result = await _next(hass, result, NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_finding_the_key_after_all(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Nobody should have to reset a blind because of a wrong click."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(
        result["flow_id"], {"next_step_id": "reset_help"}
    )
    assert result["step_id"] == "reset_new"
    result = await _next(hass, result, {"has_key": True})
    assert result["step_id"] == "user"
    # It may be in a backup, or on paper.
    assert result["menu_options"] == ["pair", "import_backup", "manual", "reset_help"]
    broadcast(hass, 37, paired=False)
    await hass.async_block_till_done(wait_background_tasks=True)
    discovery = next(f for f in _flows(hass) if f["flow_id"] != result["flow_id"])
    with patch("custom_components.mysmartblinds.pairing.PULL_TIMEOUT", 0):
        result = await flow.async_configure(
            discovery["flow_id"], {"next_step_id": "pair"}
        )
        result = await _next(hass, result)
    assert result["errors"] == {"base": "no_pull"}
    result = await _next(hass, result, {"has_key": True})
    assert result["step_id"] == "enter_key"


async def test_reauth_with_a_key_after_all(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The dialog returns to the ways to enter it."""
    entry = make_entry(key="0a0b0c0d0e0f")
    await setup(hass, entry)
    result = await _next(hass, await _reset_help(hass, entry), {"has_key": True})
    assert result["step_id"] == "reauth_confirm"
    result = await _next(hass, result, {"next_step_id": "new_key"})
    result = await _next(hass, result, {CONF_KEY: KEY})
    assert result["reason"] == "reauth_successful"


async def test_closing_the_dialog_before_a_pull(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """Nothing goes on, as nothing has happened."""
    result = await _start(hass)
    hass.config_entries.flow.async_abort(result["flow_id"])
    _pull(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert new_blind.connections == 0
    assert not hass.data.get(DATA_PAIRINGS)


async def test_closing_the_dialog_while_pairing(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """The blind may have its key by then, so pairing is finished and offered."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    saving = asyncio.Event()

    async def slowly(*args: Any) -> None:
        await saving.wait()
        await async_save_new_key(*args)

    with patch(SAVE, side_effect=slowly):
        configure = hass.config_entries.flow.async_configure
        result = await configure(result["flow_id"], NAME)
        assert (result["type"], result["progress_action"]) == (
            FlowResultType.SHOW_PROGRESS,
            "pairing",
        )
        await _run_tasks()
        hass.config_entries.flow.async_abort(result["flow_id"])
        assert list(hass.data[DATA_PAIRINGS]) == [ADDRESS]
        saving.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert new_blind.is_paired
    assert not hass.data[DATA_PAIRINGS]
    key = (await async_remembered_keys(hass, ADDRESS))[0]
    assert key == new_blind.key.hex()
    # The dialog does not ask for the key.
    (flow,) = _flows(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert result["step_id"] == "enter_key"
    result = await _next(hass, result, NAME)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEY] == key
    assert "next_flow" in result


# Blinds that are configured already


async def _reset_help(
    hass: HomeAssistant, entry: MockConfigEntry, *, reconfigure: bool = False
) -> ConfigFlowResult:
    result: ConfigFlowResult = await (
        entry.start_reconfigure_flow(hass)
        if reconfigure
        else entry.start_reauth_flow(hass)
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "reset_help"}
    )
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "reset_help")
    return result


async def test_configured_blind_after_a_reset(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """It needs neither a pull nor a reload, and keeps its entry."""
    entry = make_entry()
    await setup(hass, entry)
    coordinator = entry.runtime_data
    blind.factory_reset()
    result = await _next(hass, await _reset_help(hass, entry), {})
    assert (result["type"], result["reason"]) == (
        FlowResultType.ABORT,
        "paired_not_calibrated",
    )
    assert bytes.fromhex(entry.data[CONF_KEY]) == blind.key
    assert (await async_remembered_keys(hass, ADDRESS))[0] == entry.data[CONF_KEY]
    assert entry.runtime_data is coordinator
    assert coordinator.data.settings.schedule.latest is None
    assert not _flows(hass)
    # The new key works.
    await coordinator.async_check()


async def test_pulling_a_configured_blind(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The user does not have to know where to start."""
    entry = make_entry()
    await setup(hass, entry)
    blind.factory_reset()
    blind.flags |= StatusFlag.CALIBRATED
    blind.points = {1: 200, 2: 100, 3: 0}
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "paired_again")
    assert bytes.fromhex(entry.data[CONF_KEY]) == blind.key
    assert _entry(hass) is entry


@pytest.mark.parametrize("key", [KEY, "damaged"])
async def test_blind_that_is_not_loaded(
    hass: HomeAssistant, blind: SimulatedBlind, key: str
) -> None:
    """It is loaded with the new key, and with what pairing has read."""
    entry = make_entry(key=key)
    await setup(hass, entry)
    if key == KEY:
        await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is not ConfigEntryState.LOADED
    blind.factory_reset()
    result = await _next(hass, await _reset_help(hass, entry), {})
    assert result["reason"] == "paired_not_calibrated"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert bytes.fromhex(entry.data[CONF_KEY]) == blind.key
    assert not entry.runtime_data.data.is_calibrated


async def test_blind_is_loaded_even_if_the_dialog_is_closed(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """Otherwise, it would stay unusable until the next restart."""
    entry = make_entry()
    await setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.config_entries.async_loaded_entries(DOMAIN)
    blind.factory_reset()
    await pairing.async_pair(hass, "Kitchen", ADDRESS)
    freezer.tick(pairing.RELOAD_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.runtime_data.data.is_calibrated
    # This does nothing if it has been loaded already.
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        pairing.async_load_again(hass, ADDRESS)
    reload.assert_not_called()


async def test_reset_that_did_not_work(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The blind has a key that nobody knows, so the user has to try again."""
    entry = make_entry()
    await setup(hass, entry)
    blind.key = b"\x31" * 6
    result = await _next(hass, await _reset_help(hass, entry), {})
    assert (result["step_id"], result["errors"]) == (
        "reset_help",
        {"base": "still_paired"},
    )
    assert entry.data[CONF_KEY] == KEY
    blind.factory_reset()
    result = await _next(hass, result, {})
    assert result["reason"] == "paired_not_calibrated"


async def test_reset_that_was_not_necessary(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """An older key may still work."""
    entry = make_entry(key="0a0b0c0d0e0f")
    await setup(hass, entry)
    await async_remember_key(hass, ADDRESS, KEY)
    result = await _next(hass, await _reset_help(hass, entry), {})
    assert result["reason"] == "paired_again"
    assert entry.data[CONF_KEY] == KEY


async def test_dialogs_share_the_result(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Pairing twice at once would leave one of them with an old key."""
    entry = make_entry()
    await setup(hass, entry)
    blind.factory_reset()
    before = blind.connections
    first = await _reset_help(hass, entry)
    results = await asyncio.gather(
        pairing.async_pair(hass, "Kitchen", ADDRESS), _next(hass, first, {})
    )
    assert results[1]["reason"] == "paired_not_calibrated"
    assert results[0].key == entry.data[CONF_KEY] == blind.key.hex()
    assert blind.connections - before == 2


async def test_pairing_during_a_calibration(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The other dialog has the connection."""
    entry = make_entry()
    await setup(hass, entry)
    calibration = entry.runtime_data.async_new_calibration(from_scratch=False)
    await entry.runtime_data.async_calibrate(calibration.connect())
    form = await _reset_help(hass, entry, reconfigure=True)
    result = await _next(hass, form, {})
    assert (result["step_id"], result["errors"]) == (
        "pair_retry",
        {"base": "being_calibrated"},
    )
    entry.runtime_data.async_end_calibration()
    result = await _next(hass, result, {})
    assert result["reason"] == "paired_again"


@pytest.mark.parametrize("action", ["async_reload", "async_unload", "async_remove"])
async def test_entry_changes_while_pairing(
    hass: HomeAssistant, blind: SimulatedBlind, action: str
) -> None:
    """The new key is never lost, whatever someone else does meanwhile."""
    entry = make_entry()
    await setup(hass, entry)
    blind.factory_reset()
    form = await _reset_help(hass, entry)
    reached = asyncio.Event()

    async def slowly(*args: Any) -> None:
        await async_save_new_key(*args)
        reached.set()
        await _run_tasks()

    with patch(SAVE, side_effect=slowly):
        flow = hass.async_create_task(
            hass.config_entries.flow.async_configure(form["flow_id"], {})
        )
        await reached.wait()
        await getattr(hass.config_entries, action)(entry.entry_id)
        await flow
        await hass.async_block_till_done()
    key = (await async_remembered_keys(hass, ADDRESS))[0]
    assert key == blind.key.hex()
    assert blind.is_paired
    if action == "async_remove":
        assert not hass.config_entries.async_entries(DOMAIN)
    else:
        assert entry.data[CONF_KEY] == key
    if action == "async_reload":
        assert entry.state is ConfigEntryState.LOADED
        await entry.runtime_data.async_check()


async def test_entry_of_a_dialog_is_gone(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """A dialog about a certain entry does not create another one."""
    entry = make_entry()
    await setup(hass, entry)
    form = await _reset_help(hass, entry, reconfigure=True)
    await hass.config_entries.async_remove(entry.entry_id)
    # It is an ordinary blind now, so the user has to pull its cord.
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {})
    assert result["progress_action"] == "wait_for_pull"
    _pull(hass)
    result = await _next(hass, await _next(hass, result), NAME)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "entry_removed")
    assert not hass.config_entries.async_entries(DOMAIN)
    (flow,) = _flows(hass)
    assert flow["context"]["source"] == "bluetooth"


async def test_removal_after_pairing_that_was_interrupted(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The entry has an old key, which must not replace the new one."""
    entry = make_entry()
    await setup(hass, entry)
    blind.factory_reset()
    form = await _reset_help(hass, entry)
    # The second connection fails, which would prove that the key works.
    with patch.object(
        BlindClient, "_find_key", side_effect=BlindUnreachableError("no")
    ):
        result = await _next(hass, form, {})
    assert result["errors"] == {"base": "unreachable"}
    assert blind.is_paired
    assert entry.data[CONF_KEY] != blind.key.hex()
    await hass.config_entries.async_remove(entry.entry_id)
    keys = await async_remembered_keys(hass, ADDRESS)
    assert keys == [blind.key.hex(), KEY]


async def test_new_key_while_the_entry_is_loading(
    hass: HomeAssistant, blind: SimulatedBlind, freezer: FrozenDateTimeFactory
) -> None:
    """The old key was already read, so the entry has to be loaded once more."""
    entry = make_entry()
    entry.add_to_hass(hass)
    blind.factory_reset()
    reached, go_on = asyncio.Event(), asyncio.Event()
    forward = hass.config_entries.async_forward_entry_setups

    async def slowly(*args: Any) -> None:
        reached.set()
        await go_on.wait()
        await forward(*args)

    with patch.object(hass.config_entries, "async_forward_entry_setups", slowly):
        loading = hass.async_create_task(
            hass.config_entries.async_setup(entry.entry_id)
        )
        await reached.wait()
        paired = await pairing.async_pair(hass, "Kitchen", ADDRESS)
        go_on.set()
        await loading
    assert entry.data[CONF_KEY] == paired.key
    freezer.tick(pairing.RELOAD_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    await entry.runtime_data.async_check()
    assert not entry.runtime_data.data.key_rejected
    assert not _flows(hass)


async def test_other_key_while_the_connection_is_bad(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The key may be right all the same, so it is tried again later."""
    entry = make_entry(key="0a0b0c0d0e0f")
    await setup(hass, entry)
    await async_remember_key(hass, ADDRESS, KEY)
    coordinator = entry.runtime_data
    move = coordinator.client.move
    rejected = BlindAuthError("no")
    with (
        patch.object(
            coordinator.client,
            "move",
            side_effect=[rejected, BlindUnreachableError("no")],
        ),
        pytest.raises(HomeAssistantError) as error,
    ):
        await coordinator.async_move(0)
    assert error.value.translation_key == "unreachable"
    assert coordinator.client.key == bytes.fromhex("0a0b0c0d0e0f")
    await hass.async_block_till_done()
    assert not _flows(hass)

    async def replaced(*args: Any, **kwargs: Any) -> Any:
        # Pairing finds the right key at the same time.
        coordinator.client.move = move
        coordinator.client.replace_key(bytes.fromhex(KEY))
        raise rejected

    coordinator.client.move = replaced
    await coordinator.async_move(0)
    assert coordinator.client.key == bytes.fromhex(KEY)


async def test_new_key_when_a_calibration_begins(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """It begins while the other dialog waits for the connection."""
    entry = make_entry()
    await setup(hass, entry)
    configure = hass.config_entries.flow.async_configure
    result = await entry.start_reconfigure_flow(hass)
    result = await configure(result["flow_id"], {"next_step_id": "new_key"})
    with patch.object(
        entry.runtime_data.client, "paused", side_effect=BlindBusyError("no")
    ):
        result = await configure(result["flow_id"], {CONF_KEY: KEY})
    assert result["reason"] == "being_calibrated"


async def test_key_saved_just_before_a_crash(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The entry still has the old key, but the new one is known."""
    entry = make_entry(key="0a0b0c0d0e0f")
    await setup(hass, entry)
    await async_remember_key(hass, ADDRESS, KEY)
    await entry.runtime_data.async_move(0)
    assert entry.data[CONF_KEY] == KEY
    assert not _flows(hass)
    # If it does not work either, the entry stays as it is.
    blind.key = b"\x31" * 6
    await async_remember_key(hass, ADDRESS, "0a0b0c0d0e0f")
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_move(100)
    assert entry.data[CONF_KEY] == KEY
    await hass.async_block_till_done()
    assert len(_flows(hass)) == 1


async def test_new_key_during_a_calibration(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Checking it would need the connection that the other dialog has."""
    entry = make_entry()
    await setup(hass, entry)
    calibration = entry.runtime_data.async_new_calibration(from_scratch=False)
    await entry.runtime_data.async_calibrate(calibration.connect())
    configure = hass.config_entries.flow.async_configure
    result = await entry.start_reconfigure_flow(hass)
    result = await configure(result["flow_id"], {"next_step_id": "new_key"})
    result = await configure(result["flow_id"], {CONF_KEY: KEY})
    assert (result["type"], result["reason"]) == (
        FlowResultType.ABORT,
        "being_calibrated",
    )
    entry.runtime_data.async_end_calibration()


async def test_closing_the_dialog_of_a_discovered_blind_while_pairing(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """The blind is offered again, although Home Assistant knew it already."""
    broadcast(hass, 37, paired=False)
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _flows(hass)
    configure = hass.config_entries.flow.async_configure
    result = await configure(flow["flow_id"], {"next_step_id": "pair"})
    _pull(hass)
    result = await _next(hass, result)
    saving = asyncio.Event()

    async def slowly(*args: Any) -> None:
        await saving.wait()
        await async_save_new_key(*args)

    async with asyncio.timeout(10):
        with patch(SAVE, side_effect=slowly):
            result = await configure(result["flow_id"], NAME)
            await _run_tasks()
            hass.config_entries.flow.async_abort(result["flow_id"])
            await _run_tasks()
            assert not _flows(hass)
            saving.set()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert new_blind.is_paired
        broadcast(hass, 37, paired=True)
        await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _flows(hass)
    assert (await configure(flow["flow_id"]))["step_id"] == "enter_key"


async def test_nobody_pulls_after_a_failure(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """The dialog waits for the pull again, instead of connecting."""
    result = await _start(hass)
    _pull(hass)
    result = await _next(hass, result)
    new_blind.flags |= StatusFlag.PAIRED
    new_blind.key = b"\x31" * 6
    result = await _next(hass, result, NAME)
    assert result["errors"] == {"base": "still_paired"}
    with patch.object(pairing, "PULL_TIMEOUT", 0):
        result = await _next(hass, result, {})
    assert result["errors"] == {"base": "no_pull"}
    connections = new_blind.connections
    flow = hass.config_entries.flow
    result = await flow.async_configure(result["flow_id"], {})
    await _run_tasks()
    assert result["progress_action"] == "wait_for_pull"
    assert new_blind.connections == connections
    flow.async_abort(result["flow_id"])


# What Home Assistant has stored on the blind


def _use_schedule(coordinator: BlindCoordinator) -> Settings:
    """Act as if Home Assistant had stored a schedule on the blind."""
    settings = coordinator.data.settings
    schedule = replace(settings.schedule, latest=KEPT_SCHEDULE, ours=KEPT_SCHEDULE)
    settings = replace(settings, schedule=schedule)
    coordinator.data = replace(coordinator.data, settings=settings)
    return settings


async def test_reset_forgets_the_settings(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The owner may have wanted to get rid of them."""
    entry = make_entry()
    await setup(hass, entry)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    _use_schedule(coordinator)
    blind.factory_reset()
    await _next(hass, await _reset_help(hass, entry), {})
    assert coordinator.data.settings.schedule.ours != KEPT_SCHEDULE
    await coordinator.async_check()
    assert not blind.settings[CHAR_SCHEDULE].startswith(KEPT_SCHEDULE)


async def test_same_key_keeps_the_settings(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """It was no reset after all."""
    entry = make_entry()
    await setup(hass, entry)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    settings = _use_schedule(coordinator)
    await _next(hass, await _reset_help(hass, entry), {})
    assert coordinator.data.settings == settings


async def test_other_key_forgets_the_settings(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Another key means that the blind was reset."""
    entry = make_entry(key="0a0b0c0d0e0f")
    await setup(hass, entry)
    _use_schedule(entry.runtime_data)
    await async_remember_key(hass, ADDRESS, KEY)
    await entry.runtime_data.async_move(0)
    assert entry.data[CONF_KEY] == KEY
    assert entry.runtime_data.data.settings.schedule.ours != KEPT_SCHEDULE


async def test_both_keys_are_rejected_for_a_while(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Everything is as before when the blind accepts its key again."""
    entry = make_entry()
    await setup(hass, entry)
    coordinator = entry.runtime_data
    await coordinator.async_check()
    settings = _use_schedule(coordinator)
    right, blind.key = blind.key, b"\x31" * 6
    await async_remember_key(hass, ADDRESS, "0a0b0c0d0e0f")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_move(100)
    assert coordinator.data.settings == settings
    blind.key = right
    connections = blind.connections
    await coordinator.async_move(0)
    assert blind.connections == connections + 1
    assert entry.data[CONF_KEY] == KEY


async def test_damaged_remembered_key(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """It is as good as none."""
    entry = make_entry(key="0a0b0c0d0e0f")
    await setup(hass, entry)
    await async_remember_key(hass, ADDRESS, "zz")
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_move(0)
    assert error.value.translation_key == "key_rejected"


async def test_new_key_without_calibration(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """After a reset, this is final, unlike after a restart."""
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    blind.factory_reset()
    result = await _next(hass, await _reset_help(hass, entry), {})
    assert result["reason"] == "paired_not_calibrated"
    assert not entry.runtime_data.data.is_calibrated
    assert not entry.runtime_data.data.restarted
    issues = ir.async_get(hass).issues.values()
    assert "not_calibrated" in {i.translation_key for i in issues if i.active}


async def test_key_after_pulling_another_blind(
    hass: HomeAssistant, new_blind: SimulatedBlind
) -> None:
    """The dialog returns to the blind that it was opened for."""
    broadcast(hass, 37, paired=False)
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _flows(hass)
    configure = hass.config_entries.flow.async_configure
    result = await configure(flow["flow_id"], {"next_step_id": "pair"})
    _pull(hass, OTHER_ADDRESS)
    result = await _next(hass, result)
    with patch.object(BlindClient, "pair", side_effect=BlindUnreachableError("no")):
        result = await _next(hass, result, NAME)
    assert result["errors"] == {"base": "unreachable"}
    result = await _next(hass, result, {"has_key": True})
    assert result["step_id"] == "enter_key"
    new_blind.flags |= StatusFlag.PAIRED
    result = await _next(hass, result, NAME | {CONF_KEY: new_blind.key.hex()})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = _entry(hass)
    assert (entry.unique_id, entry.data[CONF_ADDRESS]) == (ADDRESS, ADDRESS)
