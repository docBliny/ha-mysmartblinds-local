"""Tests for adding all blinds of a home at once, with the real client."""

import asyncio
from collections.abc import Generator
import json
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import patch

from aiohttp import FormData
from bleak.exc import BleakError
from homeassistant.components.file_upload import TEMP_DIR_NAME
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.mysmartblinds.blind.client import BlindClient
from custom_components.mysmartblinds.blind.const import StatusFlag
from custom_components.mysmartblinds.const import DOMAIN, MAX_CONNECTIONS

from .blind.simulator import ENERGY, SCHEDULE, UNUSED_ENERGY, Fault, SimulatedBlind
from .helpers import broadcast, make_backup

NO_EVENTS = SCHEDULE[:4] + b"\xff" * 68


def _address(number: int) -> str:
    return f"AA:BB:CC:00:00:{number:02X}"


@pytest.fixture
def home(bluetooth: None) -> Generator[dict[str, SimulatedBlind]]:
    """Return seven blinds as they are found in a home that used the app."""
    blinds = {
        name: SimulatedBlind(instant=True, start=100, key=bytes([number]) * 6)
        for number, name in enumerate(
            ("Scheduled", "Warm", "Plain", "Old", "Weak", "Away", "Reset"), 1
        )
    }
    for blind in blinds.values():
        blind.set_up(NO_EVENTS, UNUSED_ENERGY)
    for name in ("Scheduled", "Warm"):
        blinds[name].flags |= StatusFlag.CLOCK_VALID
    blinds["Scheduled"].set_up(SCHEDULE, UNUSED_ENERGY)
    blinds["Warm"].set_up(SCHEDULE, ENERGY)
    # Its clock stopped long ago, for example when its battery was empty.
    blinds["Old"].set_up(SCHEDULE, ENERGY)
    blinds["Old"].reset_controller()
    blinds["Weak"].faults.append(
        Fault("subscribe", drop=True, error=BleakError("x"), times=2)
    )
    blinds["Away"].in_range = False
    blinds["Reset"].key = b"\x99" * 6

    def create(name: str, key: bytes, _: object, limiter: asyncio.Semaphore) -> Any:
        blind = blinds[name]
        return BlindClient(name, key, blind.get_device, limiter, blind.connect)

    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient", side_effect=create
    ):
        yield blinds


async def test_whole_home(
    hass: HomeAssistant,
    home: dict[str, SimulatedBlind],
    hass_client: ClientSessionGenerator,
) -> None:
    """One bad blind does not hold up the others, and nothing moves or starts."""
    blinds = {
        name: (_address(number), f"{number:02x}" * 6)
        for number, name in enumerate(home, 1)
    }
    backup = make_backup({"Kitchen": blinds})
    assert await async_setup_component(hass, "file_upload", {})
    client = await hass_client()
    form = FormData()
    form.add_field("file", json.dumps(backup).encode(), filename="backup.json")
    response = await client.post("/api/file_upload", data=form)
    file_id = (await response.json())["file_id"]
    folder = Path(tempfile.gettempdir()) / TEMP_DIR_NAME
    assert list(folder.rglob("backup.json"))
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(
        result["flow_id"], {"next_step_id": "import_backup"}
    )
    result = await flow.async_configure(result["flow_id"], {"backup": file_id})
    assert result["step_id"] == "select"
    # It contains keys.
    assert not list(folder.rglob("backup.json"))
    schema = result["data_schema"]
    assert schema is not None
    result = await flow.async_configure(result["flow_id"], schema({}))
    await hass.async_block_till_done(wait_background_tasks=True)
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        result = await flow.async_configure(result["flow_id"])
    assert result["reason"] == "import_finished"
    names = result["description_placeholders"]
    assert names is not None
    assert names["added"] == "Scheduled, Warm, Plain, Old, Weak"
    assert names["unreachable"] == "Away"
    assert "Reset" in names["rejected"] + names["reset"]

    entries = hass.config_entries.async_entries(DOMAIN)
    assert {entry.state for entry in entries} == {ConfigEntryState.LOADED}
    for number in range(1, len(home) + 1):
        broadcast(hass, 100, address=_address(number))
    await asyncio.gather(*(entry.runtime_data.async_check() for entry in entries))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not any(blind.moves for blind in home.values())
    running = {name for name, blind in home.items() if blind.runs_schedule}
    assert running == {"Scheduled", "Warm"}
    assert {name for name, blind in home.items() if blind.saves_energy} == {"Warm"}
    issues = [i for i in ir.async_get(hass).issues.values() if i.active]
    assert [issue.translation_key for issue in issues] == ["old_settings"]

    # A scene closes all of them at the same time.
    most = 0

    async def count() -> None:
        nonlocal most
        while True:
            most = max(most, sum(blind.link is not None for blind in home.values()))
            await asyncio.sleep(0)

    counting = asyncio.create_task(count())
    covers = [state.entity_id for state in hass.states.async_all("cover")]
    assert len(covers) == 5
    await hass.services.async_call(
        "cover", "close_cover_tilt", {"entity_id": covers}, blocking=True
    )
    counting.cancel()
    assert {hass.states.get(cover).state for cover in covers} == {"closed"}  # type: ignore[union-attr]
    assert 1 <= most <= MAX_CONNECTIONS
