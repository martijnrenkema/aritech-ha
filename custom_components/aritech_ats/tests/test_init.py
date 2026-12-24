"""Tests that set up the whole integration in Home Assistant."""
from __future__ import annotations

import sys
from collections.abc import Generator
from pathlib import Path

# Add the repository root to the path, so the tests use the same module as Home Assistant
_repo_root = Path(__file__).parents[3]
sys.path.insert(0, str(_repo_root))

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from pytest_homeassistant_custom_component.common import MockConfigEntry

from aritech_client import AritechError, ErrorCode

from custom_components.aritech_ats.const import CONF_PIN_CODE, DOMAIN, MAX_LOGIN_REJECTIONS

from .conftest import (
    MOCK_HOST,
    MOCK_X500_CONFIG,
    MOCK_X700_CONFIG,
    create_mock_client,
    create_mock_monitor,
)

LOGIN_REFUSED = AritechError(
    "Login failed - status code 0x01", code=ErrorCode.LOGIN_FAILED, status=1
)
LOGIN_NO_ANSWER = AritechError("Login failed - no response", code=ErrorCode.LOGIN_FAILED)


@pytest.fixture
def client() -> Generator[MagicMock]:
    """Patch the client library everywhere with one mock client."""
    mock_client = create_mock_client()
    with (
        patch("custom_components.aritech_ats.coordinator.AritechClient", return_value=mock_client),
        patch("custom_components.aritech_ats.config_flow.AritechClient", return_value=mock_client),
        patch(
            "custom_components.aritech_ats.coordinator.AritechMonitor",
            side_effect=lambda _client: create_mock_monitor(),
        ),
    ):
        yield mock_client


def add_entry(hass: HomeAssistant, data: dict[str, Any] = MOCK_X500_CONFIG) -> MockConfigEntry:
    """Add a config entry without setting it up."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=data, version=2, unique_id=MOCK_HOST, title="Test Panel"
    )
    entry.add_to_hass(hass)
    return entry


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up a config entry and wait for it."""
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def reload_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Reload a config entry and wait for it."""
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def reauth_flows(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Return the open 'enter new credentials' dialogs."""
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == "reauth"
    ]


async def test_setup_and_unload(hass: HomeAssistant, client: MagicMock) -> None:
    """Test that an entry loads, and logs out of the panel when unloaded."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    client.disconnect.assert_awaited_once()


# =============================================================================
# Login
# =============================================================================


async def test_unanswered_login_keeps_retrying(hass: HomeAssistant, client: MagicMock) -> None:
    """Test that a login without an answer never asks for new credentials."""
    client.initialize.side_effect = LOGIN_NO_ANSWER
    entry = add_entry(hass)
    await setup_entry(hass, entry)

    for _ in range(MAX_LOGIN_REJECTIONS + 1):
        assert entry.state is ConfigEntryState.SETUP_RETRY
        await reload_entry(hass, entry)

    assert not reauth_flows(hass)


async def test_refused_login_is_retried_before_asking(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that a short refusal recovers by itself, and resets the count."""
    client.initialize.side_effect = LOGIN_REFUSED
    entry = add_entry(hass)
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    client.initialize.side_effect = None
    await reload_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    client.initialize.side_effect = LOGIN_REFUSED
    for _ in range(MAX_LOGIN_REJECTIONS - 1):
        await reload_entry(hass, entry)
        assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not reauth_flows(hass)


@pytest.mark.parametrize(
    ("data", "new_credentials"),
    [
        (MOCK_X500_CONFIG, {CONF_PIN_CODE: "9876"}),
        (MOCK_X700_CONFIG, {CONF_USERNAME: "ha", CONF_PASSWORD: "new"}),
    ],
)
async def test_wrong_credentials_can_be_replaced(
    hass: HomeAssistant,
    client: MagicMock,
    data: dict[str, Any],
    new_credentials: dict[str, Any],
) -> None:
    """Test that a login that stays refused opens a dialog that fixes the entry."""
    client.initialize.side_effect = LOGIN_REFUSED
    entry = add_entry(hass, data)
    await setup_entry(hass, entry)
    for _ in range(MAX_LOGIN_REJECTIONS - 1):
        await reload_entry(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    [flow] = reauth_flows(hass)
    assert flow["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], new_credentials)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    client.initialize.side_effect = None
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], new_credentials)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {**data, **new_credentials}
    assert entry.state is ConfigEntryState.LOADED


async def test_reconnect_stops_when_credentials_are_refused(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that a PIN changed on the panel isn't tried forever while reconnecting."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator._reconnect_delays = [0]
    client.initialize.reset_mock()
    client.initialize.side_effect = LOGIN_REFUSED

    coordinator._handle_connection_lost()
    await coordinator._reconnect_task
    await hass.async_block_till_done()

    assert client.initialize.await_count == MAX_LOGIN_REJECTIONS
    assert coordinator.connected is False
    assert len(reauth_flows(hass)) == 1
