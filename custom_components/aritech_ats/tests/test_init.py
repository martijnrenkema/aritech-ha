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
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.data_entry_flow import FlowResultType

from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from aritech_client import AritechError, ErrorCode

from custom_components.aritech_ats.const import CONF_PIN_CODE, DOMAIN, MAX_LOGIN_REJECTIONS
from custom_components.aritech_ats.diagnostics import async_get_config_entry_diagnostics

from .conftest import (
    MOCK_ENCRYPTION_KEY,
    MOCK_HOST,
    MOCK_PIN,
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


def entity_id(hass: HomeAssistant, entry: MockConfigEntry, platform: str, suffix: str) -> str:
    """Return the entity id that belongs to a unique id."""
    result = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    assert result
    return result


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


async def test_log_out_when_home_assistant_stops(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that stopping Home Assistant doesn't leave a session open on the panel."""
    await setup_entry(hass, add_entry(hass))

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    client.disconnect.assert_awaited_once()


async def test_log_out_when_setup_fails_after_connecting(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that a failed setup doesn't leave a session open on the panel."""
    entry = add_entry(hass)
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", side_effect=RuntimeError("boom")
    ):
        await setup_entry(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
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


# =============================================================================
# Commands
# =============================================================================


@pytest.mark.parametrize(
    ("error", "expected_class", "message"),
    [
        (
            AritechError(
                "Arm failed - active zones detected: zones 1, 1, 9",
                code=ErrorCode.ARM_ACTIVE_ZONES,
                details={"activeZones": [{"objectNumber": num} for num in (1, 1, 9)]},
            ),
            ServiceValidationError,
            "Can't arm, these zones are open: Front Door, 9",
        ),
        (
            AritechError(
                "Arm failed - zone faults detected: zone 3",
                code=ErrorCode.ARM_FAULTS,
                details={"faults": [{"objectNumber": 3}]},
            ),
            ServiceValidationError,
            "Can't arm, these zones have a fault: Kitchen Window",
        ),
        (
            AritechError(
                "Arm failed - active zones detected: (zones unknown)",
                code=ErrorCode.ARM_ACTIVE_ZONES,
                details={"activeZones": []},
            ),
            HomeAssistantError,
            "didn't carry out the command: Arm failed - active zones detected",
        ),
        (
            ConnectionResetError("Connection lost"),
            HomeAssistantError,
            "didn't carry out the command: Connection lost",
        ),
    ],
)
async def test_arm_errors_are_readable(
    hass: HomeAssistant,
    client: MagicMock,
    error: Exception,
    expected_class: type[HomeAssistantError],
    message: str,
) -> None:
    """Test that the user sees why the panel didn't arm."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)
    client.arm_area.side_effect = error

    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_away",
            {"entity_id": entity_id(hass, entry, "alarm_control_panel", "area_1")},
            blocking=True,
        )

    assert type(exc_info.value) is expected_class
    assert message in str(exc_info.value)


# =============================================================================
# Force arm
# =============================================================================


async def test_force_arm_survives_reload_while_disconnected(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that force arm isn't switched off by a restart during a connection loss."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)
    switch = entity_id(hass, entry, "switch", "area_1_force_arm")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)

    hass.data[DOMAIN][entry.entry_id]._handle_connection_lost()
    assert hass.states.get(switch).state == "unavailable"
    await reload_entry(hass, entry)

    assert hass.states.get(switch).state == "on"
    assert hass.data[DOMAIN][entry.entry_id].get_force_arm(1) is True


async def test_force_arm_restores_state_of_older_version(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that the setting is kept when updating from a version without extra data."""
    entry = add_entry(hass)
    switch = er.async_get(hass).async_get_or_create(
        "switch", DOMAIN, f"{entry.entry_id}_area_1_force_arm", config_entry=entry
    ).entity_id
    mock_restore_cache(hass, [State(switch, "on")])

    await setup_entry(hass, entry)

    assert hass.states.get(switch).state == "on"


# =============================================================================
# Diagnostics
# =============================================================================


async def test_diagnostics_contain_no_private_data(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that a diagnostics file can be shared safely."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["panel"]["model"] == "ATS4500"
    assert diagnostics["entity_counts"]["zones"] == 3
    for private in (
        "Test Panel", "Front Door", "Ground Floor", MOCK_HOST, MOCK_PIN, MOCK_ENCRYPTION_KEY,
    ):
        assert private not in str(diagnostics)


# =============================================================================
# Devices and names
# =============================================================================


async def test_area_name_is_not_repeated(hass: HomeAssistant, client: MagicMock) -> None:
    """Test that an area is called 'Ground Floor', not 'Ground Floor Ground Floor'."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)

    panel = entity_id(hass, entry, "alarm_control_panel", "area_1")
    assert hass.states.get(panel).name == "Ground Floor"


async def test_devices_are_linked_to_the_panel(
    hass: HomeAssistant, client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that zones hang under the panel, without using a deprecated parameter."""
    entry = add_entry(hass)
    await setup_entry(hass, entry)

    devices = {
        identifier: device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        for _domain, identifier in device.identifiers
    }
    panel = devices.pop(entry.entry_id)
    assert devices[f"{entry.entry_id}_zone_1"].via_device_id == panel.id
    assert all(device.via_device_id == panel.id for device in devices.values())
    assert "deprecated" not in caplog.text
