"""Keep the device's own detection on only while the alarm is armed."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.entity_registry import EventEntityRegistryUpdatedData
from homeassistant.helpers.event import async_track_entity_registry_updated_event, async_track_state_change_event
from homeassistant.helpers.start import async_at_started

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
        self._lock = asyncio.Lock()
        self._wanted: bool | None = None  # as the last mode that said something
        self._todo: set[str] = set()  # detections that are not known to be so yet
        self._warned: set[tuple[str, bool]] = set()

    @callback
    def start(self) -> None:
        """Follow the alarm until the entry is unloaded."""
        for stop in (
            async_track_state_change_event(self._hass, self._alarm, self._alarm_changed),
            async_track_entity_registry_updated_event(self._hass, self._alarm, self._alarm_renamed),
            self._device.coordinators[EVENTS_COORDINATOR].async_add_listener(self._device_polled),
            async_at_started(self._hass, self._check_alarm),
        ):
            self._entry.async_on_unload(stop)
        if alarm := self._hass.states.get(self._alarm):
            self._follow(alarm.state)

    @callback
    def _check_alarm(self, hass: HomeAssistant) -> None:
        if not hass.states.get(self._alarm):
            _LOGGER.warning("%s does not exist: detection of %s does not follow it", self._alarm, self._entry.title)

    @callback
    def _alarm_renamed(self, event: Event[EventEntityRegistryUpdatedData]) -> None:
        if event.data["action"] == "update" and "entity_id" in event.data["changes"]:
            options = {**self._entry.options, CONF_ALARM_ENTITY: event.data["entity_id"]}
            self._hass.config_entries.async_update_entry(self._entry, options=options)
            self._hass.config_entries.async_schedule_reload(self._entry.entry_id)
        elif event.data["action"] == "remove":
            _LOGGER.warning("%s was removed: detection of %s no longer follows it", self._alarm, self._entry.title)

    @callback
    def _alarm_changed(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new and (old is None or old.state != new.state):
            self._follow(new.state)

    @callback
    def _follow(self, state: str) -> None:
        wanted = detection_wanted(state, self._modes)
        if wanted is not None:
            self._wanted = wanted
            self._todo = set(self._entry.options[CONF_ALARM_DETECTIONS])
            self._schedule()

    @callback
    def _device_polled(self) -> None:
        """Try again what failed, for example while the camera was offline."""
        if self._todo and not self._lock.locked():
            self._schedule()

    @callback
    def _schedule(self) -> None:
        self._entry.async_create_background_task(self._hass, self._apply(), f"{self._entry.title} follows the alarm")

    async def _apply(self) -> None:
        """Switch what is still to do. What was done is left alone, so it can be switched by hand."""
        async with self._lock:
            wanted, todo = self._wanted, self._todo
            available = self._device.get_detections()
            written = []
            for unique_id in sorted(todo):
                if self._todo is not todo:
                    return  # the alarm changed meanwhile, and the next run is waiting
                if unique_id not in available:
                    self._report(unique_id, wanted, "the device does not offer it")
                    continue
                camera_id, event = available[unique_id]
                try:
                    await self._device.set_event_enabled_state(camera_id, event, wanted)
                    written.append((unique_id, event))
                except Exception as ex:  # pylint: disable=broad-except
                    self._report(unique_id, wanted, getattr(ex, "message", None) or repr(ex))

            # After all are written: one detection can switch off another
            coordinator = self._device.coordinators[EVENTS_COORDINATOR]
            for unique_id, event in written:
                try:
                    state = await self._device.get_event_enabled_state(event)
                    # Shown at once: a poll takes seconds, in which a switch would be on after disarming
                    coordinator.show(unique_id, state)
                    done = state == wanted
                    reason = "the device did not do it"
                except Exception as ex:  # pylint: disable=broad-except
                    done, reason = False, getattr(ex, "message", None) or repr(ex)
                if done:
                    todo.discard(unique_id)
                    self._warned.discard((unique_id, wanted))
                else:
                    self._report(unique_id, wanted, reason)

            coordinator.async_update_listeners()

        # Not under the lock: the next change of the alarm must not wait for a poll
        if not todo:  # a refresh calls _device_polled, so what is left waits for the next poll
            await coordinator.async_request_refresh()

    def _report(self, unique_id: str, wanted: bool, reason: str) -> None:
        """Log a failure, once as a warning."""
        level = logging.DEBUG if (unique_id, wanted) in self._warned else logging.WARNING
        self._warned.add((unique_id, wanted))
        _LOGGER.log(level, "Cannot turn %s %s, trying again: %s", "on" if wanted else "off", unique_id, reason)
