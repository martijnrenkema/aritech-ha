"""DataUpdateCoordinator for Aritech integration."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_USERNAME, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from aritech_client import AritechClient, AritechError, AritechMonitor, ErrorCode
from aritech_client import ChangeEvent, InitializedEvent
from aritech_client import AreaState, ZoneState, OutputState, TriggerState, DoorState, FilterState

from .const import (
    DOMAIN,
    CONF_ENCRYPTION_KEY,
    CONF_PIN_CODE,
    CONF_PANEL_TYPE,
    PANEL_TYPE_X700,
    CONNECT_TIMEOUT,
    INITIALIZE_TIMEOUT,
    DISCONNECT_TIMEOUT,
    DATA_LOGIN_REJECTIONS,
    MAX_LOGIN_REJECTIONS,
)
from .helpers import is_login_rejected

_LOGGER = logging.getLogger(__name__)

# HA 2026.8+ links devices by registry id (via_device_id); via_device is deprecated
_SUPPORTS_VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__

# Errors that name the zones that block arming: translation key, key in the details
ARM_BLOCKED_ERRORS = {
    ErrorCode.ARM_ACTIVE_ZONES: ("arm_active_zones", "activeZones"),
    ErrorCode.ARM_FAULTS: ("arm_faults", "faults"),
    ErrorCode.ARM_INHIBITED: ("arm_inhibited_zones", "inhibitedZones"),
}


@dataclass
class AritechData:
    """Class to hold all Aritech panel data."""

    # Panel info
    panel_model: str | None = None
    panel_name: str | None = None
    firmware_version: str | None = None
    protocol_version: int | None = None

    # Entity lists (name + number)
    areas: list[dict[str, Any]] = field(default_factory=list)
    zones: list[dict[str, Any]] = field(default_factory=list)
    outputs: list[dict[str, Any]] = field(default_factory=list)
    triggers: list[dict[str, Any]] = field(default_factory=list)
    doors: list[dict[str, Any]] = field(default_factory=list)
    filters: list[dict[str, Any]] = field(default_factory=list)

    # Current states keyed by entity number
    area_states: dict[int, dict[str, Any]] = field(default_factory=dict)
    zone_states: dict[int, dict[str, Any]] = field(default_factory=dict)
    output_states: dict[int, dict[str, Any]] = field(default_factory=dict)
    trigger_states: dict[int, dict[str, Any]] = field(default_factory=dict)
    door_states: dict[int, dict[str, Any]] = field(default_factory=dict)
    filter_states: dict[int, dict[str, Any]] = field(default_factory=dict)


class AritechCoordinator(DataUpdateCoordinator[AritechData]):
    """Coordinator to manage Aritech panel connection and updates."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,  # We use push updates, not polling
        )
        self.config_entry = entry
        self._client: AritechClient | None = None
        self._monitor: AritechMonitor | None = None
        self._data = AritechData()
        self._connected = False
        self._shutting_down = False
        self._reconnect_task: asyncio.Task | None = None
        self._resync_task: asyncio.Task | None = None
        self._resync_needed = False
        self.panel_device_id: str | None = None

        # Reconnection backoff settings
        self._reconnect_attempt: int = 0
        self._reconnect_delays: list[int] = [5, 10, 20, 40, 60, 120]
        self._max_reconnect_attempts: int = 20

        # Event that is set once the on_initialized callback has fired
        self._initialized = asyncio.Event()

        # Kept outside this object: every setup attempt creates a new coordinator
        self._login_rejections: dict[str, int] = hass.data.setdefault(
            DATA_LOGIN_REJECTIONS, {}
        )

        # Force arm state per area
        self._force_arm: dict[int, bool] = {}

    @property
    def client(self) -> AritechClient | None:
        """Return the Aritech client."""
        return self._client

    @property
    def connected(self) -> bool:
        """Return connection status."""
        return self._connected

    def via_panel_device(self) -> dict[str, Any]:
        """Return DeviceInfo kwargs linking a child device to the panel device."""
        if _SUPPORTS_VIA_DEVICE_ID:
            return {"via_device_id": self.panel_device_id}
        return {"via_device": (DOMAIN, self.config_entry.entry_id)}

    @property
    def panel_model(self) -> str | None:
        """Return the panel model."""
        return self._data.panel_model

    @property
    def panel_name(self) -> str | None:
        """Return the panel name."""
        return self._data.panel_name

    @property
    def firmware_version(self) -> str | None:
        """Return the firmware version."""
        return self._data.firmware_version

    async def async_connect(self) -> None:
        """Connect to the alarm panel and start monitoring.

        Raises ConfigEntryAuthFailed when the panel keeps refusing the login,
        and UpdateFailed for everything that is worth another attempt.
        """
        config = self.config_entry.data

        client_config = {
            "host": config[CONF_HOST],
            "port": config[CONF_PORT],
            "encryption_key": config[CONF_ENCRYPTION_KEY],
        }

        panel_type = config.get(CONF_PANEL_TYPE)
        if panel_type == PANEL_TYPE_X700:
            client_config["username"] = config[CONF_USERNAME]
            client_config["password"] = config[CONF_PASSWORD]
        else:
            client_config["pin"] = config.get(CONF_PIN_CODE, "")

        self._shutting_down = False
        self._initialized.clear()
        self._client = AritechClient(client_config)

        try:
            _LOGGER.debug("Connecting to Aritech panel at %s:%s", config[CONF_HOST], config[CONF_PORT])

            await asyncio.wait_for(self._client.connect(), timeout=CONNECT_TIMEOUT)
            await asyncio.wait_for(self._client.initialize(), timeout=INITIALIZE_TIMEOUT)

            self._data.panel_model = self._client.panel_model
            self._data.panel_name = self._client.panel_name
            self._data.firmware_version = self._client.firmware_version

            _LOGGER.info(
                "Connected to %s (%s) firmware %s",
                self._data.panel_name,
                self._data.panel_model,
                self._data.firmware_version,
            )

            self._monitor = AritechMonitor(self._client)
            self._setup_monitor_callbacks()
            await self._monitor.start()

            self._connected = True
            self._reconnect_attempt = 0

            _LOGGER.info("Aritech monitoring started, waiting for initialization data...")

            # Wait for the on_initialized callback to fire with entity data.
            # This ensures coordinator.data has areas/zones/etc before platforms
            # try to create entities.
            await asyncio.wait_for(self._initialized.wait(), timeout=INITIALIZE_TIMEOUT)

            self._login_rejections.pop(self.config_entry.entry_id, None)
            _LOGGER.info("Aritech initialization complete")

        except asyncio.TimeoutError as err:
            self._connected = False
            _LOGGER.error("Timeout connecting to Aritech panel at %s:%s", config[CONF_HOST], config[CONF_PORT])
            await self._async_teardown()
            raise UpdateFailed("Connection timed out") from err
        except Exception as err:
            self._connected = False
            _LOGGER.error("Failed to connect to Aritech panel: %s", err)
            await self._async_teardown()
            if is_login_rejected(err):
                self._count_login_rejection(err)
            raise UpdateFailed(f"Failed to connect: {err}") from err

    def _count_login_rejection(self, err: Exception) -> None:
        """Count a refused login and raise once the credentials must be wrong."""
        entry_id = self.config_entry.entry_id
        rejections = self._login_rejections.pop(entry_id, 0) + 1
        if rejections >= MAX_LOGIN_REJECTIONS:
            raise ConfigEntryAuthFailed(
                f"Panel refused the login {rejections} times: {err}"
            ) from err
        self._login_rejections[entry_id] = rejections

    async def async_disconnect(self) -> None:
        """Disconnect from the alarm panel and stop reconnecting."""
        self._shutting_down = True

        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        self._reconnect_task = None

        await self._async_teardown()
        _LOGGER.debug("Disconnected from Aritech panel")

    async def _async_teardown(self) -> None:
        """Tear down the current connection without touching the shutdown flag.

        Used both on unload and between reconnect attempts, so it must never
        raise: a failing logout on a dead socket may not block a reconnect.
        """
        monitor, self._monitor = self._monitor, None
        client, self._client = self._client, None
        self._connected = False

        if self._resync_task:
            self._resync_task.cancel()
            self._resync_task = None

        if monitor:
            try:
                monitor.stop()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error stopping monitor: %s", err)

        if client:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=DISCONNECT_TIMEOUT)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error disconnecting client: %s", err)

    def _setup_monitor_callbacks(self) -> None:
        """Set up callbacks for monitor events."""
        if not self._monitor:
            return

        # Callbacks of a previous connection can still arrive after a
        # reconnect; they must not take down the new connection.
        client = self._client

        @self._monitor.on_initialized
        def handle_initialized(event: InitializedEvent) -> None:
            """Handle initialization event — dispatch to event loop for thread safety."""
            self.hass.loop.call_soon_threadsafe(self._handle_initialized, event)

        # State change callbacks — use call_soon_threadsafe because the
        # aritech_client library may invoke these from a background thread.
        @self._monitor.on_zone_changed
        def handle_zone_changed(event: ChangeEvent) -> None:
            self.hass.loop.call_soon_threadsafe(
                self._handle_state_change, "Zone", event, self._data.zone_states
            )

        @self._monitor.on_area_changed
        def handle_area_changed(event: ChangeEvent) -> None:
            self.hass.loop.call_soon_threadsafe(
                self._handle_state_change, "Area", event, self._data.area_states
            )

        @self._monitor.on_output_changed
        def handle_output_changed(event: ChangeEvent) -> None:
            self.hass.loop.call_soon_threadsafe(
                self._handle_state_change, "Output", event, self._data.output_states
            )

        @self._monitor.on_trigger_changed
        def handle_trigger_changed(event: ChangeEvent) -> None:
            self.hass.loop.call_soon_threadsafe(
                self._handle_state_change, "Trigger", event, self._data.trigger_states
            )

        @self._monitor.on_door_changed
        def handle_door_changed(event: ChangeEvent) -> None:
            self.hass.loop.call_soon_threadsafe(
                self._handle_state_change, "Door", event, self._data.door_states
            )

        @self._monitor.on_filter_changed
        def handle_filter_changed(event: ChangeEvent) -> None:
            self.hass.loop.call_soon_threadsafe(
                self._handle_state_change, "Filter", event, self._data.filter_states
            )

        @self._monitor.on_error
        def handle_error(error: Exception) -> None:
            self.hass.loop.call_soon_threadsafe(self._handle_monitor_error, client, error)

        if self._client:
            @self._client.on_connection_lost
            def handle_connection_lost() -> None:
                _LOGGER.warning("Aritech client connection lost detected")
                self.hass.loop.call_soon_threadsafe(self._handle_connection_lost, client)

    @callback
    def _handle_initialized(self, event: InitializedEvent) -> None:
        """Handle initialization event with all entity data."""
        _LOGGER.debug(
            "Initialized: %d zones, %d areas, %d outputs, %d triggers, %d doors, %d filters",
            len(event.zones), len(event.areas), len(event.outputs),
            len(event.triggers), len(event.doors), len(event.filters),
        )

        self._data.zones = [{"number": z.number, "name": z.name} for z in event.zones]
        self._data.areas = [{"number": a.number, "name": a.name} for a in event.areas]
        self._data.outputs = [{"number": o.number, "name": o.name} for o in event.outputs]
        self._data.triggers = [{"number": t.number, "name": t.name} for t in event.triggers]
        self._data.doors = [{"number": d.number, "name": d.name} for d in event.doors]
        self._data.filters = [{"number": f.number, "name": f.name} for f in event.filters]

        self._data.zone_states = event.zone_states
        self._data.area_states = event.area_states
        self._data.output_states = event.output_states
        self._data.trigger_states = event.trigger_states
        self._data.door_states = event.door_states
        self._data.filter_states = event.filter_states

        self.async_set_updated_data(self._data)
        self._initialized.set()

    @callback
    def _handle_connection_lost(self, client: AritechClient | None = None) -> None:
        """Handle connection loss — mark disconnected and schedule reconnect."""
        if self._shutting_down:
            return
        if client is not None and client is not self._client:
            return
        self._connected = False
        self.async_set_updated_data(self._data)
        self._schedule_reconnect()

    @callback
    def _handle_monitor_error(self, client: AritechClient | None, error: Exception) -> None:
        """Handle an error while the monitor was processing a change.

        When the panel refuses a single request the connection still works, so
        dropping it would only make every entity unavailable. The change that was
        being processed is lost though, so all states are read again.
        """
        if self._shutting_down or client is not self._client:
            return
        if not (isinstance(error, AritechError) and error.code == ErrorCode.PANEL_ERROR):
            _LOGGER.error("Aritech monitor error: %s", error)
            self._handle_connection_lost(client)
            return

        _LOGGER.warning("Panel refused a request, reading all states again: %s", error)
        self._resync_needed = True
        if self._resync_task is None or self._resync_task.done():
            self._resync_task = self.hass.async_create_background_task(
                self._async_resync(), name=f"{DOMAIN}_resync"
            )

    async def _async_resync(self) -> None:
        """Read the state of every entity again, over the existing connection."""
        client, monitor, data = self._client, self._monitor, self._data
        if not client or not monitor:
            return

        # Areas and zones come first: without them the alarm state can't be trusted
        sources = [
            ("area", True, data.areas, client.get_area_states, data.area_states, monitor.area_states),
            ("zone", True, data.zones, client.get_zone_states, data.zone_states, monitor.zone_states),
            ("output", False, data.outputs, client.get_output_states, data.output_states, monitor.output_states),
            ("trigger", False, data.triggers, client.get_trigger_states, data.trigger_states, monitor.trigger_states),
            ("door", False, data.doors, client.get_door_states, data.door_states, monitor.door_states),
            ("filter", False, data.filters, client.get_filter_states, data.filter_states, monitor.filter_states),
        ]

        while self._resync_needed:
            self._resync_needed = False
            for name, required, items, get_states, states, monitor_states in sources:
                if not items:
                    continue
                try:
                    results = await get_states([item["number"] for item in items])
                except Exception as err:  # noqa: BLE001
                    refused = isinstance(err, AritechError) and err.code == ErrorCode.PANEL_ERROR
                    if required or not refused:
                        _LOGGER.error("Reading %s states failed, reconnecting: %s", name, err)
                        self._handle_connection_lost(client)
                        return
                    _LOGGER.warning("Panel refused to report %s states: %s", name, err)
                    continue
                for result in results:
                    state = {"state": result.state, "raw_hex": result.raw_hex}
                    states[result.number] = state
                    # The monitor only reports differences with its own copy
                    monitor_states[result.number] = dict(state)
            self.async_set_updated_data(data)

    @callback
    def _handle_state_change(
        self,
        entity_type: str,
        event: ChangeEvent,
        state_dict: dict[int, dict[str, Any]],
    ) -> None:
        """Handle a state change event — update data and notify listeners once."""
        _LOGGER.debug(
            "%s %d (%s) changed: %s -> %s",
            entity_type, event.id, event.name,
            event.old_data.get("state") if event.old_data else "NEW",
            event.new_data.get("state"),
        )
        state_dict[event.id] = event.new_data
        self.async_set_updated_data(self._data)

    def _get_reconnect_delay(self) -> int:
        """Get the delay for the current reconnection attempt using exponential backoff."""
        if self._reconnect_attempt >= len(self._reconnect_delays):
            return self._reconnect_delays[-1]
        return self._reconnect_delays[self._reconnect_attempt]

    @callback
    def _schedule_reconnect(self) -> None:
        """Start the reconnect loop unless it is already running."""
        if self._shutting_down:
            return
        if self._reconnect_task and not self._reconnect_task.done():
            return

        self._reconnect_task = self.hass.async_create_background_task(
            self._async_reconnect_loop(), name=f"{DOMAIN}_reconnect"
        )

    async def _async_reconnect_loop(self) -> None:
        """Keep trying to reconnect with exponential backoff until it works."""
        while not self._shutting_down:
            delay = self._get_reconnect_delay()
            self._reconnect_attempt += 1
            attempt = self._reconnect_attempt

            _LOGGER.info(
                "Attempting to reconnect to Aritech panel in %d seconds (attempt %d)...",
                delay, attempt,
            )
            await asyncio.sleep(delay)
            if self._shutting_down:
                return

            try:
                await self._async_teardown()
                await self.async_connect()
            except ConfigEntryAuthFailed as err:
                _LOGGER.error("Stopped reconnecting, new credentials needed: %s", err)
                self.config_entry.async_start_reauth(self.hass)
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Reconnection failed (attempt %d): %s", attempt, err)
                if attempt == self._max_reconnect_attempts:
                    _LOGGER.warning(
                        "Max reconnection attempts (%d) reached. Will continue retrying with max delay (%ds).",
                        self._max_reconnect_attempts, self._reconnect_delays[-1],
                    )
                continue

            _LOGGER.info(
                "Reconnected to Aritech panel successfully after %d attempts", attempt
            )
            self.async_set_updated_data(self._data)
            return

    async def _async_update_data(self) -> AritechData:
        """Fetch data from the panel (fallback, not normally used)."""
        if not self._connected:
            raise UpdateFailed("Not connected to panel")
        return self._data

    # =========================================================================
    # FORCE ARM STATE
    # =========================================================================

    def set_force_arm(self, area_num: int, enabled: bool) -> None:
        """Set force arm state for an area."""
        self._force_arm[area_num] = enabled

    def get_force_arm(self, area_num: int) -> bool:
        """Get force arm state for an area."""
        return self._force_arm.get(area_num, False)

    # =========================================================================
    # CONTROL METHODS
    # =========================================================================

    async def _async_command(
        self, command: Callable[[AritechClient], Awaitable[Any]]
    ) -> None:
        """Send a command to the panel, with errors the user can understand."""
        if not self._client or not self._connected:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_connected"
            )
        try:
            await command(self._client)
        except (AritechError, OSError) as err:
            raise self._command_error(err) from err

    def _command_error(self, err: Exception) -> HomeAssistantError:
        """Turn a client error into an error message for the user."""
        if isinstance(err, AritechError) and err.code in ARM_BLOCKED_ERRORS:
            translation_key, details_key = ARM_BLOCKED_ERRORS[err.code]
            names = {zone["number"]: zone["name"] for zone in self._data.zones}
            # Some panels report the same zone many times
            numbers = dict.fromkeys(
                issue["objectNumber"] for issue in err.details.get(details_key, [])
            )
            if numbers:
                return ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key=translation_key,
                    translation_placeholders={
                        "zones": ", ".join(names.get(num) or str(num) for num in numbers)
                    },
                )
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="command_failed",
            translation_placeholders={"error": str(err)},
        )

    async def async_arm_area(self, area_num: int, mode: str = "full", force: bool = False) -> None:
        """Arm an area."""
        await self._async_command(lambda client: client.arm_area(area_num, set_type=mode, force=force))

    async def async_disarm_area(self, area_num: int) -> None:
        """Disarm an area."""
        await self._async_command(lambda client: client.disarm_area(area_num))

    async def async_inhibit_zone(self, zone_num: int) -> None:
        """Inhibit a zone."""
        await self._async_command(lambda client: client.inhibit_zone(zone_num))

    async def async_uninhibit_zone(self, zone_num: int) -> None:
        """Uninhibit a zone."""
        await self._async_command(lambda client: client.uninhibit_zone(zone_num))

    async def async_activate_trigger(self, trigger_num: int) -> None:
        """Activate a trigger."""
        await self._async_command(lambda client: client.activate_trigger(trigger_num))

    async def async_deactivate_trigger(self, trigger_num: int) -> None:
        """Deactivate a trigger."""
        await self._async_command(lambda client: client.deactivate_trigger(trigger_num))

    async def async_lock_door(self, door_num: int) -> None:
        """Lock a door."""
        await self._async_command(lambda client: client.lock_door(door_num))

    async def async_unlock_door(self, door_num: int) -> None:
        """Unlock a door."""
        await self._async_command(lambda client: client.unlock_door(door_num))

    async def async_unlock_door_standard_time(self, door_num: int) -> None:
        """Unlock a door for the standard configured time."""
        await self._async_command(lambda client: client.unlock_door_standard_time(door_num))

    async def async_enable_door(self, door_num: int) -> None:
        """Enable a door."""
        await self._async_command(lambda client: client.enable_door(door_num))

    async def async_disable_door(self, door_num: int) -> None:
        """Disable a door."""
        await self._async_command(lambda client: client.disable_door(door_num))

    # =========================================================================
    # DATA ACCESS
    # =========================================================================

    def get_area_state_obj(self, area_num: int) -> AreaState | None:
        """Get the AreaState dataclass for an area."""
        state_data = self._data.area_states.get(area_num)
        if state_data:
            return state_data.get("state")
        return None

    def get_zone_state_obj(self, zone_num: int) -> ZoneState | None:
        """Get the ZoneState dataclass for a zone."""
        state_data = self._data.zone_states.get(zone_num)
        if state_data:
            return state_data.get("state")
        return None

    def get_output_state_obj(self, output_num: int) -> OutputState | None:
        """Get the OutputState dataclass for an output."""
        state_data = self._data.output_states.get(output_num)
        if state_data:
            return state_data.get("state")
        return None

    def get_trigger_state_obj(self, trigger_num: int) -> TriggerState | None:
        """Get the TriggerState dataclass for a trigger."""
        state_data = self._data.trigger_states.get(trigger_num)
        if state_data:
            return state_data.get("state")
        return None

    def get_door_state_obj(self, door_num: int) -> DoorState | None:
        """Get the DoorState dataclass for a door."""
        state_data = self._data.door_states.get(door_num)
        if state_data:
            return state_data.get("state")
        return None

    def get_filter_state_obj(self, filter_num: int) -> FilterState | None:
        """Get the FilterState dataclass for a filter."""
        state_data = self._data.filter_states.get(filter_num)
        if state_data:
            return state_data.get("state")
        return None

    def get_areas(self) -> list[dict[str, Any]]:
        """Get list of all areas."""
        return self._data.areas

    def get_zones(self) -> list[dict[str, Any]]:
        """Get list of all zones."""
        return self._data.zones

    def get_outputs(self) -> list[dict[str, Any]]:
        """Get list of all outputs."""
        return self._data.outputs

    def get_triggers(self) -> list[dict[str, Any]]:
        """Get list of all triggers."""
        return self._data.triggers

    def get_doors(self) -> list[dict[str, Any]]:
        """Get list of all doors."""
        return self._data.doors

    def get_filters(self) -> list[dict[str, Any]]:
        """Get list of all filters."""
        return self._data.filters
