"""Fixtures for the Home Assistant tests."""

from asyncio import Semaphore
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.data_entry_flow import FlowManager
import pytest

from custom_components.mysmartblinds import config_flow
from custom_components.mysmartblinds.blind.client import BlindClient
from custom_components.mysmartblinds.blind.const import StatusFlag

from .blind.simulator import ENERGY, SCHEDULE, UNUSED_ENERGY, SimulatedBlind
from .helpers import make_mock_client, missing_texts


@pytest.fixture(autouse=True)
def saved_keys(request: pytest.FixtureRequest) -> Generator[None]:
    """Read the saved keys from memory, as tests do not write any files."""
    if "hass" not in request.fixturenames:
        yield
        return
    stored: dict[str, Any] = request.getfixturevalue("hass_storage")

    def read(path: str) -> object:
        return stored.get(path.rsplit("/", 1)[-1], {}).get("data")

    with patch("custom_components.mysmartblinds.keys._read_keys", side_effect=read):
        yield


@pytest.fixture
def bluetooth(enable_custom_integrations: None, enable_bluetooth: None) -> None:
    """Provide a Bluetooth adapter and load this integration."""


@pytest.fixture
def client(bluetooth: None) -> Generator[AsyncMock]:
    """Replace the Bluetooth client."""
    mock = make_mock_client()
    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient", return_value=mock
    ):
        yield mock


@pytest.fixture
def blind(bluetooth: None) -> Generator[SimulatedBlind]:
    """Connect the real client to a simulated blind that never waits.

    Its clock has never run, and it has nothing but a schedule without events.
    """
    simulated = SimulatedBlind(instant=True, start=100)
    simulated.set_up(SCHEDULE[:4] + b"\xff" * 68, UNUSED_ENERGY)

    def create(name: str, key: bytes, _: object, limiter: Semaphore) -> BlindClient:
        return BlindClient(name, key, simulated.get_device, limiter, simulated.connect)

    with patch(
        "custom_components.mysmartblinds.coordinator.BlindClient", side_effect=create
    ):
        yield simulated


@pytest.fixture
def used_blind(blind: SimulatedBlind) -> SimulatedBlind:
    """Return a blind with a schedule and energy savings, both of them running."""
    blind.flags |= StatusFlag.CLOCK_VALID
    blind.set_up(SCHEDULE, ENERGY)
    return blind


@pytest.fixture
def old_blind(blind: SimulatedBlind) -> SimulatedBlind:
    """Return a blind with the same settings, but its clock has stopped."""
    blind.set_up(SCHEDULE, ENERGY)
    blind.reset_controller()
    return blind


@pytest.fixture(autouse=True)
def texts() -> Generator[None]:
    """Check that there is a text for everything that a dialog shows in any test."""
    handle_step = FlowManager._async_handle_step  # noqa: SLF001

    async def checked(manager: Any, flow: Any, *args: Any, **kwargs: Any) -> Any:
        result = await handle_step(manager, flow, *args, **kwargs)
        if type(flow).__module__ == config_flow.__name__:
            is_options = isinstance(flow, config_flow.BlindOptionsFlow)
            missing = missing_texts("options" if is_options else "config", result)
            assert not missing, f"Texts are missing: {missing}"
        return result

    with patch.object(FlowManager, "_async_handle_step", checked):
        yield
