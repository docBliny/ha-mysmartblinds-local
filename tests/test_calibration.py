"""Tests for the calibration dialog, with a simulated blind."""

import asyncio
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.mysmartblinds.blind import calibration as library
from custom_components.mysmartblinds.blind.client import BlindClient
from custom_components.mysmartblinds.blind.const import CHAR_CALIBRATION, StatusFlag
from custom_components.mysmartblinds.blind.exceptions import BlindUnreachableError
from custom_components.mysmartblinds.config_flow import BlindOptionsFlow
from custom_components.mysmartblinds.const import CALIBRATE, DOMAIN

from .blind.simulator import KEY as BLIND_KEY, Fault, SimulatedBlind
from .helpers import (
    OTHER_ADDRESS,
    broadcast,
    cover_state,
    make_entry,
    raw_packet,
    setup,
)

_sleep = asyncio.sleep
CLEAR = b"\x64\x00"


@pytest.fixture(autouse=True)
def quick() -> Generator[None]:
    """Remove the pauses, which only matter to a real motor."""
    with (
        patch.object(library, "STORE_INTERVAL", 0),
        patch.object(library, "JOG_INTERVAL", 0),
        patch.object(library, "JOG_STOP_TIMEOUT", 0.02),
    ):
        yield


@pytest.fixture
def reset_blind(blind: SimulatedBlind) -> SimulatedBlind:
    """Return a blind that has been paired, but does not know its positions."""
    blind.flags &= ~StatusFlag.CALIBRATED
    blind.points = {}
    blind.slats = 120
    return blind


class _Dialog:
    """Presses the buttons of the dialog, looking at the slats like the user."""

    def __init__(self, hass: HomeAssistant, blind: SimulatedBlind) -> None:
        """Prepare it."""
        self.hass = hass
        self.blind = blind
        self.step = ""
        self.result: ConfigFlowResult

    async def open(self, entry: MockConfigEntry, choice: str) -> None:
        """Start the calibration, and wait for the connection."""
        flow = self.hass.config_entries.options
        connections = self.blind.connections
        self.result = await flow.async_init(entry.entry_id, data=CALIBRATE)
        assert self.result["step_id"] == "calibrate"
        assert self.blind.connections == connections
        await self.press(choice)

    async def press(self, choice: str) -> None:
        """Press a button, and wait for what comes next."""
        assert choice in self.result["menu_options"], self.step
        self.result = await self.hass.config_entries.options.async_configure(
            self.result["flow_id"], {"next_step_id": choice}
        )
        await self.wait()

    async def wait(self) -> None:
        """Wait until there is something to press again."""
        while self.result["type"] in (
            FlowResultType.SHOW_PROGRESS,
            FlowResultType.SHOW_PROGRESS_DONE,
        ):
            await self.hass.async_block_till_done()
            self.result = await self.hass.config_entries.options.async_configure(
                self.result["flow_id"]
            )
        if self.result["type"] is FlowResultType.ABORT:
            self.step = self.result["reason"]
            await self.hass.async_block_till_done(wait_background_tasks=True)
            await _run_tasks()
        else:
            assert self.result["type"] is FlowResultType.MENU
            self.step = self.result["step_id"]
            # Loading the page again changes nothing.
            again = await self.hass.config_entries.options.async_configure(
                self.result["flow_id"]
            )
            for part in ("step_id", "menu_options"):
                assert again[part] == self.result[part]

    async def turn_to(self, slats: float, *, wrong_way: bool = False) -> None:
        """Press the buttons until the slats are there."""
        for _ in range(60):
            distance = slats - self.blind.slats
            if abs(distance) < 6:
                return
            up = (distance > 0) != wrong_way
            size = "a_lot" if abs(distance) > 48 else "a_little"
            await self.press(f"{'up' if up else 'down'}_{size}")
        raise AssertionError(f"The slats are at {self.blind.slats}")

    async def calibrate(self) -> None:
        """Set all positions."""
        assert self.step == "closed_up"
        await self.turn_to(200)
        await self.press("save_closed_up")
        assert self.step == "closed_down"
        await self.turn_to(0)
        await self.press("save_closed_down")
        assert self.step == "slats_open"
        # The blind has calculated this position, and is there already.
        assert abs(self.blind.slats - 100) < 6
        await self.press("save_slats_open")
        assert self.step == "check"


def _issues(hass: HomeAssistant) -> set[str | None]:
    return {
        issue.translation_key
        for issue in ir.async_get(hass).issues.values()
        if issue.domain == DOMAIN and issue.active
    }


def _positions(blind: SimulatedBlind) -> list[int]:
    return [round(blind.points[number] / 20) * 20 for number in (1, 2, 3)]


async def test_new_blind(hass: HomeAssistant, reset_blind: SimulatedBlind) -> None:
    """The cover works as soon as the dialog has ended."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, 37)
    await entry.runtime_data.async_check()
    assert _issues(hass) == {"not_calibrated"}
    assert cover_state(hass) == "unknown"
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.calibrate()
    for choice, angle in (
        ("test_closed_up", 200),
        ("test_closed_down", 0),
        ("test_open", 100),
    ):
        await dialog.press(choice)
        assert (dialog.step, reset_blind.angle) == ("check", angle)
    options = dict(entry.options)
    await dialog.press("finish")
    assert dialog.step == "calibrated"
    assert reset_blind.link is None
    assert _positions(reset_blind) == [200, 100, 0]
    assert not _issues(hass)
    assert cover_state(hass) == "open"
    assert dict(entry.options) == options
    assert not entry.runtime_data.is_calibrating
    # The motor controller got its time only now.
    assert entry.runtime_data.data.clock_runs
    await entry.runtime_data.async_move(0)
    assert cover_state(hass) == "closed"


async def test_from_the_pull_to_a_working_cover(
    hass: HomeAssistant, blind: SimulatedBlind, hass_storage: dict[str, Any]
) -> None:
    """Everything that a new blind needs happens in one go, without the app."""

    blind.factory_reset()
    blind.slats = 80
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "pair"})
    packet = raw_packet(37, paired=False, pulled=True)
    broadcast(hass, 37, raw=packet, paired=False)
    await hass.async_block_till_done()
    result = await flow.async_configure(result["flow_id"])
    result = await flow.async_configure(
        result["flow_id"],
        {"name": "Kitchen", "close_direction": "down", "other_blind": False},
    )
    await hass.async_block_till_done()
    while result["type"] is not FlowResultType.CREATE_ENTRY:
        result = await flow.async_configure(result["flow_id"])
    entry = result["result"]
    dialog = _Dialog(hass, blind)
    _, flow_id = result["next_flow"]
    dialog.result = await hass.config_entries.options.async_configure(flow_id)
    await dialog.press("recalibrate")
    await dialog.calibrate()
    await dialog.press("finish")
    assert dialog.step == "calibrated"
    assert _positions(blind) == [200, 100, 0]
    assert not _issues(hass)
    await entry.runtime_data.async_move(0)
    assert (cover_state(hass), blind.angle) == ("closed", 0)
    # The new key and the positions survive a power failure.
    blind.lose_power()
    await entry.runtime_data.async_move(100)
    assert cover_state(hass) == "open"


async def test_correcting_a_position(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The others stay, and the blind remains usable all the time."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    assert (dialog.step, blind.slats) == ("closed_up", 200)
    await dialog.press("save_closed_up")
    assert (dialog.step, blind.slats) == ("closed_down", 0)
    await dialog.press("save_closed_down")
    assert (dialog.step, blind.slats) == ("slats_open", 100)
    await dialog.turn_to(120)
    await dialog.press("save_slats_open")
    assert (dialog.step, _positions(blind)) == ("check", [200, 120, 0])
    await dialog.press("adjust_again")
    assert (dialog.step, blind.slats) == ("closed_up", 200)
    assert (CHAR_CALIBRATION, CLEAR) not in blind.writes
    hass.config_entries.options.async_abort(dialog.result["flow_id"])
    await _run_tasks()
    assert blind.link is None
    assert not entry.runtime_data.is_calibrating


@pytest.mark.parametrize("mirrored", [False, True])
async def test_buttons_the_wrong_way_round(
    hass: HomeAssistant, reset_blind: SimulatedBlind, mirrored: bool
) -> None:
    """The user swaps them, and both ends are right in the end."""
    reset_blind.mirrored = mirrored
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    before = reset_blind.slats
    await dialog.press("up_a_lot")
    if reset_blind.slats < before:
        await dialog.press("wrong_way")
        assert dialog.step == "closed_up"
    await dialog.calibrate()
    assert _positions(reset_blind) == [200, 100, 0]


@pytest.mark.parametrize(
    ("answer", "step"),
    [("direction_right", "slats_open"), ("direction_wrong", "closed_up")],
)
async def test_unexpected_direction(
    hass: HomeAssistant, reset_blind: SimulatedBlind, answer: str, step: str
) -> None:
    """Only the user can see which end is which."""
    reversed_buttons = answer == "direction_right"
    reset_blind.mirrored = reversed_buttons
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    # Either the buttons do the opposite of what they say, but the user does not
    # mind, or the user confuses both ends.
    ends = (200, 0) if reversed_buttons else (0, 200)
    await dialog.turn_to(ends[0], wrong_way=reversed_buttons)
    await dialog.press("save_closed_up")
    await dialog.turn_to(ends[1], wrong_way=reversed_buttons)
    await dialog.press("save_closed_down")
    assert dialog.step == "check_direction"
    await dialog.press(answer)
    assert dialog.step == step
    if answer == "direction_right":
        await dialog.press("save_slats_open")
        assert dialog.step == "check"
    else:
        await dialog.calibrate()
    assert _positions(reset_blind) == [200, 100, 0]


async def test_notices(hass: HomeAssistant, reset_blind: SimulatedBlind) -> None:
    """They explain what happened, and lead back to the buttons."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.turn_to(200)
    await dialog.press("save_closed_up")
    await dialog.press("save_closed_down")
    assert dialog.step == "not_moved"
    await dialog.press("go_on")
    assert dialog.step == "closed_down"
    await dialog.turn_to(0)
    # Someone pulls the cord.
    reset_blind.turn(4)
    await _run_tasks()
    await dialog.press("save_closed_down")
    assert dialog.step == "moved_by_itself"
    await dialog.press("go_on")
    await dialog.press("save_closed_down")
    await dialog.press("save_slats_open")
    # Something is in the way.
    reset_blind.stops_short = [-30, -30, -30, -30]
    await dialog.press("test_closed_up")
    assert dialog.step == "not_reached"
    await dialog.press("go_on")
    assert dialog.step == "check"


async def _run_tasks() -> None:
    for _ in range(10):
        await _sleep(0)


@pytest.mark.parametrize("answer", ["resume", "stop_calibration"])
async def test_lost_connection(
    hass: HomeAssistant, reset_blind: SimulatedBlind, answer: str
) -> None:
    """The user goes on from the same position, or leaves an uncalibrated blind."""
    entry = make_entry()
    await setup(hass, entry)
    broadcast(hass, 37)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.turn_to(200)
    await dialog.press("save_closed_up")
    reset_blind.drop(reset_blind.link)
    await dialog.press("down_a_lot")
    assert dialog.step == "interrupted"
    await dialog.press(answer)
    if answer == "stop_calibration":
        assert dialog.step == "not_finished"
        assert "not_calibrated" in _issues(hass)
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_move(0)
        return
    assert dialog.step == "closed_down"
    await dialog.turn_to(0)
    await dialog.press("save_closed_down")
    await dialog.press("save_slats_open")
    await dialog.press("finish")
    assert dialog.step == "calibrated"


async def test_stopping_early(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """Without a change, the old positions remain."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "recalibrate")
    await dialog.press("up_a_little")
    blind.drop(blind.link)
    await dialog.press("up_a_little")
    await dialog.press("stop_calibration")
    assert dialog.step == "calibration_stopped"
    assert _positions(blind) == [200, 100, 0]


async def test_missing_blind(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The user can try again as soon as it is in range."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    with patch.object(BlindClient, "hold", side_effect=_unreachable):
        await dialog.open(entry, "adjust")
    assert dialog.step == "interrupted"
    await dialog.press("resume")
    assert dialog.step == "closed_up"


async def _unreachable(*_: Any) -> None:
    raise BlindUnreachableError("asleep")


async def test_problems_that_end_the_dialog(
    hass: HomeAssistant, blind: SimulatedBlind, hass_client: ClientSessionGenerator
) -> None:
    """Each of them has its own explanation."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    blind.flags |= StatusFlag.LOW_VOLTAGE_LOCKOUT
    await dialog.open(entry, "adjust")
    assert dialog.step == "battery_low"
    blind.flags &= ~StatusFlag.LOW_VOLTAGE_LOCKOUT

    with patch.object(
        library, "decode_version", return_value=type("V", (), {"protocol": 2})
    ):
        await dialog.open(entry, "adjust")
    assert dialog.step == "not_supported"

    with patch.object(BlindClient, "hold", side_effect=RuntimeError("bug")):
        await dialog.open(entry, "adjust")
    assert dialog.step == "unknown"

    await dialog.open(entry, "adjust")
    blind.key = b"\x31" * 6
    blind.drop(blind.link)
    await dialog.press("up_a_little")
    await dialog.press("resume")
    assert dialog.step == "key_rejected"
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"
    blind.key = BLIND_KEY
    assert not entry.runtime_data.is_calibrating


async def test_commands_during_the_calibration(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """They fail with an explanation, instead of waiting for a long time."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_move(0)
    assert error.value.translation_key == "being_calibrated"
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_check()
    assert error.value.translation_key == "being_calibrated"
    # A regular check does not count as a failure.
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success


async def test_pressing_twice(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The second one is dropped, as the user has not seen what it would do."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    configure = hass.config_entries.options.async_configure
    flow_id = dialog.result["flow_id"]
    before = len(blind.writes)
    results = await asyncio.gather(
        *(configure(flow_id, {"next_step_id": "up_a_little"}) for _ in range(2))
    )
    assert {result["step_id"] for result in results} == {"closed_up"}
    # One press, and the command that stops the motor.
    assert len(blind.writes) - before == library.JOG_SMALL[1] + 1
    # A button of the previous screen.
    await configure(flow_id, {"next_step_id": "save_closed_up"})
    calibration = entry.runtime_data.calibration
    assert calibration is not None
    with patch.object(calibration, "save") as save:
        flow = hass.config_entries.options._progress[flow_id]  # noqa: SLF001
        assert isinstance(flow, BlindOptionsFlow)
        result = await flow.async_step_save_closed_up()
    assert result["step_id"] == "closed_down"
    save.assert_not_called()


async def test_closing_the_dialog_while_connecting(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The blind is free again at once."""
    entry = make_entry()
    await setup(hass, entry)
    blind.faults.append(Fault("connect", hang=True))
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id, data=CALIBRATE)
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "adjust"}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await _run_tasks()
    options.async_abort(result["flow_id"])
    await _run_tasks()
    blind.faults.clear()
    assert not entry.runtime_data.is_calibrating
    await entry.runtime_data.async_move(0)
    assert blind.angle == 0


async def test_second_dialog(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The newest one wins, and closing the old one does not disturb it."""
    entry = make_entry()
    await setup(hass, entry)
    first, second = _Dialog(hass, blind), _Dialog(hass, blind)
    await first.open(entry, "adjust")
    await second.open(entry, "adjust")
    await first.press("up_a_little")
    assert first.step == "calibration_ended"
    await second.press("down_a_little")
    assert second.step == "closed_up"
    assert blind.link is not None


async def test_calibration_of_another_blind(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """Nobody can look at two blinds, and connections are scarce."""
    entry = make_entry()
    await setup(hass, entry)
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Office",
        unique_id=OTHER_ADDRESS,
        data={**entry.data, CONF_ADDRESS: OTHER_ADDRESS},
        options=dict(entry.options),
    )
    await setup(hass, other)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    second = _Dialog(hass, SimulatedBlind())
    await second.open(other, "adjust")
    assert second.step == "other_calibration"
    assert second.result["description_placeholders"] == {"name": "Kitchen"}


async def test_reload_during_the_calibration(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The connection is not left behind, and the dialog ends."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert blind.link is None
    await dialog.press("up_a_little")
    assert dialog.step == "calibration_ended"
    await hass.config_entries.async_unload(entry.entry_id)
    result = await hass.config_entries.options.async_init(
        entry.entry_id, data=CALIBRATE
    )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "not_loaded")


async def test_unloaded_before_the_start(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The first page may be open for hours."""
    entry = make_entry()
    await setup(hass, entry)
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id, data=CALIBRATE)
    await hass.config_entries.async_unload(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "adjust"}
    )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "not_loaded")


async def test_unload_while_turning(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """The running step ends with an answer for the dialog."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    blind.silent.add(CHAR_CALIBRATION)
    press = hass.async_create_task(dialog.press("save_closed_up"))
    await _run_tasks()
    async with asyncio.timeout(3):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await press
    assert dialog.step in ("interrupted", "calibration_ended")
    assert blind.link is None
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_crash_after_clearing(
    hass: HomeAssistant, blind: SimulatedBlind, hass_storage: dict[str, Any]
) -> None:
    """Home Assistant still knows that the blind has lost its positions."""
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "recalibrate")
    await dialog.turn_to(200)
    status = []
    clear = SimulatedBlind.calibrate

    def calibrate(self: SimulatedBlind, command: bytes) -> None:
        if command == CLEAR:
            stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["status"]
            status.append(StatusFlag.CALIBRATED in StatusFlag(stored))
        clear(self, command)

    with patch.object(SimulatedBlind, "calibrate", calibrate):
        await dialog.press("save_closed_up")
    assert status == [False]


async def test_repair(
    hass: HomeAssistant,
    reset_blind: SimulatedBlind,
    hass_client: ClientSessionGenerator,
) -> None:
    """The issue leads to the calibration."""
    assert await async_setup_component(hass, "repairs", {})
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    (issue,) = ir.async_get(hass).issues.values()
    assert issue.is_fixable
    http = await hass_client()
    dialog = await start_repair_fix_flow(http, DOMAIN, issue.issue_id)
    assert dialog.get("step_id") == "confirm", dialog
    dialog = await process_repair_fix_flow(http, dialog["flow_id"], json={})
    assert (dialog["type"], dialog["reason"]) == ("abort", "calibration_started")
    (flow,) = hass.config_entries.options.async_progress()
    assert dialog["next_flow"] == ["options_flow", flow["flow_id"]]
    assert flow["step_id"] == "calibrate"
    # The problem is still there.
    assert _issues(hass) == {"not_calibrated"}

    dialog = await start_repair_fix_flow(http, DOMAIN, issue.issue_id)
    await hass.config_entries.async_unload(entry.entry_id)
    dialog = await process_repair_fix_flow(http, dialog["flow_id"], json={})
    assert dialog["reason"] == "not_loaded"


@pytest.mark.parametrize("notices", [False, True])
async def test_ends_that_were_confused_before(
    hass: HomeAssistant, blind: SimulatedBlind, notices: bool
) -> None:
    """Then correcting single positions is not enough."""
    blind.store_calibration({1: 0, 2: 100, 3: 200})
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "adjust")
    assert (dialog.step, blind.slats) == ("closed_up", 0)
    if notices:
        await dialog.press("wrong_way")
    else:
        await dialog.turn_to(206, wrong_way=True)
        await dialog.press("save_closed_up")
    assert dialog.step == "started_over"
    await dialog.press("go_on")
    await dialog.calibrate()
    assert _positions(blind) == [200, 100, 0]


@pytest.mark.parametrize("answer", ["direction_right", "direction_wrong"])
async def test_answering_twice(
    hass: HomeAssistant, reset_blind: SimulatedBlind, answer: str
) -> None:
    """The second click must not swap the buttons once more."""
    reset_blind.mirrored = True
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.turn_to(200, wrong_way=True)
    await dialog.press("save_closed_up")
    await dialog.turn_to(0, wrong_way=True)
    await dialog.press("save_closed_down")
    assert dialog.step == "check_direction"
    configure = hass.config_entries.options.async_configure
    calibration = entry.runtime_data.calibration
    with patch.object(
        calibration, "turn_around", wraps=calibration.turn_around
    ) as turn_around:
        # The second click still belongs to the old page.
        flow = hass.config_entries.options._progress[dialog.result["flow_id"]]  # noqa: SLF001
        step = getattr(flow, f"async_step_{answer}")
        await asyncio.gather(step(), step())
    assert turn_around.call_count == (answer == "direction_right")
    result = await configure(dialog.result["flow_id"])
    assert result["type"] is FlowResultType.MENU


async def test_blind_is_removed_while_the_options_are_open(
    hass: HomeAssistant, blind: SimulatedBlind
) -> None:
    """The dialog says so."""
    entry = make_entry()
    await setup(hass, entry)
    flow = hass.config_entries.options
    results = [await flow.async_init(entry.entry_id) for _ in range(2)]
    form = await flow.async_configure(
        results[1]["flow_id"], {"next_step_id": "settings"}
    )
    await hass.config_entries.async_remove(entry.entry_id)
    result = await flow.async_configure(
        results[0]["flow_id"], {"next_step_id": "settings"}
    )
    assert result["reason"] == "entry_removed"
    result = await flow.async_configure(
        form["flow_id"], {"open_position": 50, "close_direction": "down"}
    )
    assert result["reason"] == "entry_removed"


@pytest.mark.parametrize("choice", ["adjust", "recalibrate"])
async def test_saving_after_the_cord_was_pulled(
    hass: HomeAssistant, blind: SimulatedBlind, choice: str
) -> None:
    """If the user is content with where the slats are now, that is what is saved."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, choice)
    for step, slats in (("save_closed_up", 200), ("save_closed_down", 0)):
        await dialog.turn_to(slats)
        await dialog.press(step)
    assert dialog.step == "slats_open"
    await _run_tasks()
    blind.turn(130)
    await _run_tasks()
    await dialog.press("save_slats_open")
    assert dialog.step == "moved_by_itself"
    await dialog.press("go_on")
    await dialog.press("save_slats_open")
    assert (dialog.step, blind.points[2]) == ("check", 130)


async def test_direction_after_a_lost_connection(
    hass: HomeAssistant, reset_blind: SimulatedBlind
) -> None:
    """The answer of the user counts for the whole dialog."""
    reset_blind.mirrored = True
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.press("wrong_way")
    reset_blind.drop(reset_blind.link)
    await dialog.press("up_a_lot")
    assert dialog.step == "interrupted"
    await dialog.press("resume")
    before = reset_blind.slats
    await dialog.press("up_a_lot")
    assert reset_blind.slats > before


async def test_direction_after_the_question(
    hass: HomeAssistant, reset_blind: SimulatedBlind
) -> None:
    """The slats are open when the dialog says so, and the buttons are right."""
    reset_blind.mirrored = True
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.turn_to(200, wrong_way=True)
    await dialog.press("save_closed_up")
    await dialog.turn_to(0, wrong_way=True)
    await dialog.press("save_closed_down")
    await dialog.press("direction_right")
    before = reset_blind.slats
    assert abs(before - 100) < 6
    await dialog.press("up_a_lot")
    assert reset_blind.slats > before


async def test_correcting_a_new_calibration(
    hass: HomeAssistant, reset_blind: SimulatedBlind
) -> None:
    """Every step begins at the saved position, and nothing is cleared again."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.calibrate()
    await dialog.press("test_closed_up")
    await dialog.press("adjust_again")
    assert (dialog.step, reset_blind.angle) == ("closed_up", 200)
    await dialog.press("save_closed_up")
    assert (dialog.step, reset_blind.angle) == ("closed_down", 0)
    await dialog.press("save_closed_down")
    assert (dialog.step, reset_blind.angle) == ("slats_open", 100)
    await dialog.press("save_slats_open")
    assert dialog.step == "check"
    assert reset_blind.writes.count((CHAR_CALIBRATION, CLEAR)) == 1
    assert _positions(reset_blind) == [200, 100, 0]


async def test_reload_before_the_end(
    hass: HomeAssistant, reset_blind: SimulatedBlind
) -> None:
    """All positions are saved, so nothing is missing."""
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    dialog = _Dialog(hass, reset_blind)
    await dialog.open(entry, "recalibrate")
    await dialog.calibrate()
    connections = reset_blind.connections
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.data.is_calibrated
    assert not _issues(hass)
    assert reset_blind.connections == connections


async def test_buttons(hass: HomeAssistant, blind: SimulatedBlind) -> None:
    """They differ in direction and distance."""
    entry = make_entry()
    await setup(hass, entry)
    dialog = _Dialog(hass, blind)
    await dialog.open(entry, "recalibrate")
    distances = []
    for choice in ("up_a_lot", "up_a_little", "down_a_little", "down_a_lot"):
        blind.slats = 100
        await dialog.press(choice)
        distances.append(blind.slats - 100)
    up_a_lot, up_a_little, down_a_little, down_a_lot = distances
    assert up_a_lot > 3 * up_a_little > 0 > 3 * down_a_little > down_a_lot


async def test_nothing_to_correct(
    hass: HomeAssistant, reset_blind: SimulatedBlind
) -> None:
    """A blind without positions needs all of them."""
    entry = make_entry()
    await setup(hass, entry)
    await entry.runtime_data.async_check()
    result = await hass.config_entries.options.async_init(
        entry.entry_id, data=CALIBRATE
    )
    assert result["menu_options"] == ["recalibrate"]
