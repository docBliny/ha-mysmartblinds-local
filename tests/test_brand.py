"""Tests for the icon."""

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.mysmartblinds.const import DOMAIN


@pytest.mark.parametrize(
    ("image", "size"),
    [("icon.png", 256), ("icon@2x.png", 512), ("dark_icon.png", 256)],
)
async def test_icon(
    hass: HomeAssistant,
    bluetooth: None,
    hass_client: ClientSessionGenerator,
    image: str,
    size: int,
) -> None:
    """Home Assistant finds it without asking any server."""
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()
    response = await client.get(f"/api/brands/integration/{DOMAIN}/{image}")
    assert response.status == 200
    data = await response.read()
    assert data.startswith(b"\x89PNG")
    assert (data[16:20], data[20:24]) == (size.to_bytes(4), size.to_bytes(4))
