"""Keep the device's own detection on only while the alarm is armed."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event

from .const import CONF_ALARM_DETECTIONS, CONF_ALARM_ENTITY, CONF_ALARM_MODES, EVENTS_COORDINATOR
from .hikvision_device import HikvisionDevice

_LOGGER = logging.getLogger(__name__)

ALARM_MODES = [
    AlarmControlPanelState.ARMED_AWAY,
    AlarmControlPanelState.ARMED_NIGHT,
    AlarmControlPanelState.ARMED_HOME,
    AlarmControlPanelState.ARMED_VACATION,
    AlarmControlPanelState.ARMED_CUSTOM_BYPASS,
]


def detection_wanted(state: str | None, modes: list[str]) -> bool | None:
    """Whether detection is to be on. None leaves it as it is.

    An alarm that is counting down, has gone off or cannot be reached says nothing
    new: what was being watched stays watched.
    """
    if state in modes:
        return True
    if state == AlarmControlPanelState.DISARMED or state in ALARM_MODES:
        return False
    return None


class AlarmLink:
    """Switches the chosen detections when the alarm changes mode."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device: HikvisionDevice) -> None:
        """Initialize."""
        self._hass = hass
        self._entry = entry
        self._device = device
        self._alarm = entry.options[CONF_ALARM_ENTITY]
        self._modes = entry.options[CONF_ALARM_MODES]
        self._detections = entry.options[CONF_ALARM_DETECTIONS]
        self._lock = asyncio.Lock()
        self._retry = False

    @callback
    def start(self) -> None:
        """Follow the alarm until the entry is unloaded."""
        coordinator = self._device.coordinators[EVENTS_COORDINATOR]
        self._entry.async_on_unload(async_track_state_change_event(self._hass, self._alarm, self._alarm_changed))
        self._entry.async_on_unload(coordinator.async_add_listener(self._device_polled))
        self._schedule()

    @callback
    def _alarm_changed(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new and (old is None or old.state != new.state):
            self._schedule()

    @callback
    def _device_polled(self) -> None:
        """Try again what failed, for example while the camera was offline."""
        if self._retry:
            self._schedule()

    @callback
    def _schedule(self) -> None:
        self._entry.async_create_background_task(self._hass, self._apply(), f"{self._entry.title} follows the alarm")

    async def _apply(self) -> None:
        async with self._lock:
            # Read here, not when scheduled: the newest mode counts.
            alarm = self._hass.states.get(self._alarm)
            wanted = detection_wanted(alarm.state if alarm else None, self._modes)
            if wanted is None:
                return

            available = self._device.get_detections()
            failed = False
            for unique_id in self._detections:
                if unique_id not in available:
                    continue
                camera_id, event = available[unique_id]
                try:
                    await self._device.set_event_enabled_state(camera_id, event, wanted)
                except Exception as ex:  # pylint: disable=broad-except
                    failed = True
                    level = logging.DEBUG if self._retry else logging.WARNING
                    action = "on" if wanted else "off"
                    reason = getattr(ex, "message", None) or repr(ex)
                    _LOGGER.log(level, "Cannot turn %s %s, trying again later: %s", action, event.id, reason)

            self._retry = failed
            if not failed:  # a refresh calls _device_polled, so a failure waits for the next poll
                await self._device.coordinators[EVENTS_COORDINATOR].async_request_refresh()
