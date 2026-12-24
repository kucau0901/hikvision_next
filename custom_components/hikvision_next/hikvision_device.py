"ISAPI client for Home Assistant integration."

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.util import slugify

from .const import (
    ALARM_SERVER_PATH,
    CONF_ALARM_SERVER_HOST,
    CONF_CONTROLS_ONLY,
    CONF_REPORT_DETECTIONS,
    CONF_SET_ALARM_SERVER,
    DETECTIONS,
    DOMAIN,
    EVENTS,
    EVENTS_COORDINATOR,
    RTSP_PORT_FORCED,
    SECONDARY_COORDINATOR,
)
from .coordinator import EventsCoordinator, SecondaryCoordinator
from .isapi import (
    EventInfo,
    IPCamera,
    ISAPIClient,
    ISAPIForbiddenError,
    ISAPIUnauthorizedError,
)
from .isapi.const import EVENT_IO

_LOGGER = logging.getLogger(__name__)


class HikvisionDevice(ISAPIClient):
    """Hikvision device for Home Assistant integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Initialize device."""

        config = entry.data if entry else data
        self.entry = entry
        self.hass = hass
        self.auth_token_expired = False
        self.controls_only = config.get(CONF_CONTROLS_ONLY, False)
        if self.controls_only:
            # Without the event sensors nothing here listens to the device, unless asked for
            self.receives_events = bool(entry and entry.options.get(CONF_REPORT_DETECTIONS))
            self.control_alarm_server_host = self.receives_events
        else:
            self.receives_events = True
            self.control_alarm_server_host = config[CONF_SET_ALARM_SERVER]
        self.alarm_server_host = config[CONF_ALARM_SERVER_HOST]
        self.is_reporting = False
        self._not_reporting_said = False

        # init ISAPI client
        host = config[CONF_HOST]
        username = config[CONF_USERNAME]
        password = config[CONF_PASSWORD]
        verify_ssl = config.get(CONF_VERIFY_SSL, True)
        rtsp_port_forced = config.get(RTSP_PORT_FORCED, None)
        session = get_async_client(hass, verify_ssl)
        super().__init__(host, username, password, verify_ssl, rtsp_port_forced, session)

        self.events_info: list[EventInfo] = []
        self.root_device_id: str | None = None
        self._forbidden: set[str] = set()

    async def init_coordinators(self):
        """Initialize coordinators."""

        # init events supported by integration
        self.events_info = self.get_device_event_capabilities()
        for camera in self.cameras:
            camera.events_info = self.get_device_event_capabilities(camera.id)

        # create coordinators
        self.coordinators = {}
        self.coordinators[EVENTS_COORDINATOR] = EventsCoordinator(self.hass, self)
        if (
            self.capabilities.support_holiday_mode
            or self.capabilities.support_alarm_server
            or self.storage
        ):
            self.coordinators[SECONDARY_COORDINATOR] = SecondaryCoordinator(self.hass, self)

        if self.control_alarm_server_host:
            try:
                if self.controls_only:
                    await self.start_reporting()
                elif self.capabilities.support_alarm_server:
                    await self.set_alarm_server(self.alarm_server_host, ALARM_SERVER_PATH)
            except httpx.RequestError as ex:
                raise ConfigEntryNotReady(f"Cannot set the notifications host of {self.host}: {ex!r}") from ex

        # first data fetch
        for coordinator in self.coordinators.values():
            await coordinator.async_config_entry_first_refresh()

    async def start_reporting(self) -> None:
        """Have the device send its events here. Tried again at every poll until it does."""
        try:
            await self.set_alarm_server(self.alarm_server_host, ALARM_SERVER_PATH)
            server = await self.get_alarm_server()
        except (httpx.HTTPStatusError, ISAPIForbiddenError, ISAPIUnauthorizedError):
            server = None  # refused: said once below
        address = urlparse(self.alarm_server_host).hostname
        self.is_reporting = (
            server is not None
            and server.url == ALARM_SERVER_PATH
            and address in (server.ip_address, server.host_name)
        )
        if not self.is_reporting and not self._not_reporting_said:
            self._not_reporting_said = True
            _LOGGER.warning(
                "%s does not report its detections: it did not take %s as its notifications host. Trying again. "
                "Check that its user may change the settings of the device",
                self.host,
                self.alarm_server_host,
            )

    def hass_device_info(self, camera_id: int = 0) -> DeviceInfo:
        """Return Home Assistant entity device information."""
        if camera_id == 0:
            return DeviceInfo(
                manufacturer=self.device_info.manufacturer,
                identifiers={(DOMAIN, self.device_info.serial_no)},
                connections={(dr.CONNECTION_NETWORK_MAC, self.device_info.mac_address)},
                model=self.device_info.model,
                name=self.device_info.name,
                sw_version=self.device_info.firmware,
            )
        else:
            camera_info = self.get_camera_by_id(camera_id)
            is_ip_camera = isinstance(camera_info, IPCamera)

            # Show the camera under its NVR. An NVR may give a camera its own serial number,
            # and a device cannot be under itself.
            parent = {}
            if self.device_info.is_nvr and self.root_device_id and camera_info.serial_no != self.device_info.serial_no:
                parent["via_device_id"] = self.root_device_id

            return DeviceInfo(
                manufacturer=self.device_info.manufacturer,
                identifiers={(DOMAIN, camera_info.serial_no)},
                model=camera_info.model,
                name=camera_info.name,
                sw_version=camera_info.firmware if is_ip_camera else "Unknown",
                **parent,
            )

    def get_device_event_capabilities(
        self,
        camera_id: int | None = None,
    ) -> list[EventInfo]:
        """Get events info handled by integration (camera id:  NVR = None, camera > 0)."""
        events = []

        if camera_id is None:  # NVR
            integration_supported_events = [
                s for s in self.supported_events if (s.id in EVENTS and EVENTS[s.id].get("type") == EVENT_IO)
            ]
        else:  # Camera
            integration_supported_events = [
                s for s in self.supported_events if (s.channel_id == int(camera_id) and s.id in EVENTS)
            ]

        for event in integration_supported_events:
            # Build unique_id
            device_id_param = f"_{camera_id}" if camera_id else ""
            io_port_id_param = f"_{event.io_port_id}" if event.io_port_id != 0 else ""
            unique_id = f"{slugify(self.device_info.serial_no.lower())}{device_id_param}{io_port_id_param}_{event.id}"

            if EVENTS.get(event.id):
                event.unique_id = unique_id
                # Disable if not set Notify Surveillance Center, without which nothing is reported. A switch works.
                event.disabled = "center" not in event.notifications and not self.controls_only
                events.append(event)
        return events

    def get_detections(self) -> dict[str, tuple[int, EventInfo]]:
        """Get detections an alarm can switch, with the id of their camera, by unique id."""
        return {
            event.unique_id: (camera.id, event)
            for camera in self.cameras
            for event in camera.events_info
            if event.id in DETECTIONS
        }

    def handle_exception(self, ex: Exception, details: str = ""):
        """Handle common exceptions."""

        error = "Unexpected exception"

        if isinstance(ex, ISAPIUnauthorizedError):
            if not self.auth_token_expired:
                # after device reboot, authorization token may have expired
                self.auth_token_expired = True
                self._auth_method = None
                self._session = get_async_client(self.hass, self.verify_ssl)
                _LOGGER.warning("Unauthorized access to %s, started checking if token expired", self.host)
                return
            self.auth_token_expired = False
            self.entry.async_start_reauth(self.hass)
            error = "Unauthorized access"
        elif isinstance(ex, ISAPIForbiddenError):
            # Permissions do not change by asking again: say it once, not at every poll
            if details in self._forbidden:
                return
            self._forbidden.add(details)
            error = "Forbidden access"
        elif isinstance(ex, (httpx.TimeoutException, httpx.ConnectTimeout)):
            error = "Timeout"
        elif isinstance(ex, (httpx.ConnectError, httpx.NetworkError)):
            error = "Connection error"

        _LOGGER.warning("%s | %s | %s | %s", error, self.host, details, ex)
