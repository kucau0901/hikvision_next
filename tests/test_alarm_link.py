"""Tests for detection that follows an alarm."""

import asyncio
from datetime import timedelta
import logging
from unittest.mock import patch

import httpx
import pytest
import respx
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.hikvision_next.alarm_link import detection_wanted
from custom_components.hikvision_next.const import EVENTS_COORDINATOR
from tests.conftest import TEST_CONFIG_CONTROLS_ONLY, TEST_HOST

CAMERA = "DS-2CD2T86G2-ISU"
ALARM = "alarm_control_panel.house"
INTRUSION = "ds_2cd2t86g2_isu_sl00000000aawrae0000000_1_fielddetection"
MOTION = "ds_2cd2t86g2_isu_sl00000000aawrae0000000_1_motiondetection"
MODES = ["armed_away", "armed_night"]
URL = f"{TEST_HOST}/ISAPI/Smart/FieldDetection/1"

pytestmark = [
    pytest.mark.parametrize("mock_config_entry", [TEST_CONFIG_CONTROLS_ONLY], indirect=True),
    pytest.mark.parametrize("init_integration", [CAMERA], indirect=True),
]


class Detection:
    """The intrusion detection of a camera, which remembers what it was told."""

    def __init__(self) -> None:
        """Initialize."""
        self.enabled = True
        self.offline = False
        self.obeys = True
        self.writes = 0
        respx.get(URL).mock(side_effect=self.read)
        respx.put(URL).mock(side_effect=self.write)

    def read(self, request):
        """Answer with the state."""
        if self.offline:
            raise httpx.ConnectError("offline")
        enabled = str(self.enabled).lower()
        return httpx.Response(200, text=f"<FieldDetection><id>1</id><enabled>{enabled}</enabled></FieldDetection>")

    def write(self, request):
        """Take a new state."""
        if self.obeys:
            self.enabled = b"<enabled>true</enabled>" in request.content
        self.writes += 1
        return httpx.Response(200, text="<ResponseStatus/>")


async def link(hass: HomeAssistant, entry, alarm_state: str, modes=MODES, detections=(INTRUSION,)) -> Detection:
    """Link the intrusion detection to an alarm."""
    detection = Detection()
    hass.states.async_set(ALARM, alarm_state)
    options = {"alarm_entity": ALARM, "alarm_modes": modes, "alarm_detections": list(detections)}
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return detection


async def set_alarm(hass: HomeAssistant, state: str) -> None:
    """Change the alarm."""
    hass.states.async_set(ALARM, state)
    await hass.async_block_till_done(wait_background_tasks=True)


async def wait_until(condition) -> None:
    """Wait for something that happens in the background."""
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.01)


async def poll(hass: HomeAssistant, entry) -> None:
    """Ask the camera for its state, as happens every two minutes."""
    await entry.runtime_data.coordinators[EVENTS_COORDINATOR].async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_follows_the_alarm(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test a day in the house."""
    detection = await link(hass, mock_config_entry, "armed_home")
    assert detection.enabled is False  # already at start

    for state, expected in [
        ("disarmed", False),
        ("arming", False),
        ("armed_night", True),
        ("pending", True),
        ("triggered", True),
        ("unavailable", True),
        ("armed_night", True),
        ("disarmed", False),
        ("armed_away", True),
        ("armed_home", False),
    ]:
        await set_alarm(hass, state)
        assert detection.enabled is expected, state


async def test_switch_shows_it_at_once(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that the switch is right after every change, also when they follow each other quickly."""
    await link(hass, mock_config_entry, "disarmed")
    for state, expected in (("armed_away", "on"), ("disarmed", "off"), ("armed_night", "on"), ("disarmed", "off")):
        await set_alarm(hass, state)
        assert hass.states.get(f"switch.{INTRUSION}").state == expected, state


async def test_switch_shows_what_was_done(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that the switch is right too when another detection could not be switched."""
    detection = await link(hass, mock_config_entry, "disarmed", detections=("gone", INTRUSION))
    for state, expected in (("armed_away", "on"), ("disarmed", "off")):
        await set_alarm(hass, state)
        assert hass.states.get(f"switch.{INTRUSION}").state == expected, state
    assert detection.writes < 5  # what is left waits for the next poll


async def test_disarming_does_not_wait_for_a_poll(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that a camera that answers slowly is still told at once."""
    detection = await link(hass, mock_config_entry, "disarmed")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))  # so that arming polls at once
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = mock_config_entry.runtime_data.coordinators[EVENTS_COORDINATOR]
    update = coordinator._async_update_data
    asked, answers = asyncio.Event(), asyncio.Event()

    async def slow_update():
        asked.set()
        await answers.wait()
        return await update()

    with patch.object(coordinator, "_async_update_data", slow_update):
        hass.states.async_set(ALARM, "armed_away")
        await wait_until(asked.is_set)
        assert detection.enabled is True
        hass.states.async_set(ALARM, "disarmed")
        await wait_until(lambda: not detection.enabled)
        answers.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert detection.enabled is False


async def test_a_poll_does_not_bring_back_the_old_state(hass, init_integration, mock_config_entry) -> None:
    """Test a poll that read the detection before the alarm changed, and ends after."""
    detection = await link(hass, mock_config_entry, "armed_away")
    device = mock_config_entry.runtime_data
    read, end = asyncio.Event(), asyncio.Event()

    async def slow_storage():
        read.set()
        await end.wait()
        return []

    with patch.object(device, "get_storage_devices", slow_storage):  # what a poll asks last
        poll_now = hass.async_create_task(device.coordinators[EVENTS_COORDINATOR].async_refresh())
        await wait_until(read.is_set)
        hass.states.async_set(ALARM, "disarmed")
        await wait_until(lambda: hass.states.get(f"switch.{INTRUSION}").state == "off")
        end.set()
        await poll_now
        assert detection.enabled is False
        assert hass.states.get(f"switch.{INTRUSION}").state == "off"

    detection.enabled = True  # by someone else: the next poll tells
    await poll(hass, mock_config_entry)
    assert hass.states.get(f"switch.{INTRUSION}").state == "on"


async def test_a_poll_tells_what_was_done_by_hand_meanwhile(hass, init_integration, mock_config_entry) -> None:
    """Test a poll during which the alarm turns a detection on, and someone turns it off again."""
    detection = await link(hass, mock_config_entry, "disarmed")
    device = mock_config_entry.runtime_data
    real = device.get_event_enabled_state
    asked, go = asyncio.Event(), asyncio.Event()

    async def slow_first(event):
        if not asked.is_set():
            asked.set()
            await go.wait()
        return await real(event)

    with patch.object(device, "get_event_enabled_state", slow_first):
        poll_now = hass.async_create_task(device.coordinators[EVENTS_COORDINATOR].async_refresh())
        await wait_until(asked.is_set)
        hass.states.async_set(ALARM, "armed_away")
        await wait_until(lambda: hass.states.get(f"switch.{INTRUSION}").state == "on")
        detection.enabled = False
        go.set()
        await poll_now
    assert hass.states.get(f"switch.{INTRUSION}").state == "off"


async def test_modes_are_configurable(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test other modes than the suggested ones."""
    detection = await link(hass, mock_config_entry, "armed_home", modes=["armed_home"])
    assert detection.enabled is True
    await set_alarm(hass, "armed_night")
    assert detection.enabled is False


async def test_camera_offline(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that a missed change is made when the camera is back."""
    detection = await link(hass, mock_config_entry, "disarmed")
    detection.offline = True
    await set_alarm(hass, "armed_away")
    assert detection.enabled is False

    await set_alarm(hass, "triggered")  # which must not make it forget
    detection.offline = False
    await poll(hass, mock_config_entry)
    assert detection.enabled is True


async def test_camera_does_not_obey(hass: HomeAssistant, init_integration, mock_config_entry, caplog) -> None:
    """Test a camera that says yes and does nothing: it is tried again, and said once."""
    detection = await link(hass, mock_config_entry, "disarmed")
    detection.obeys = False
    await set_alarm(hass, "armed_away")
    await poll(hass, mock_config_entry)
    assert detection.enabled is False
    messages = [r for r in caplog.records if "Cannot turn on" in r.message and r.levelno == logging.WARNING]
    assert len(messages) == 1

    detection.obeys = True
    await poll(hass, mock_config_entry)
    assert detection.enabled is True


async def test_missing_detection_is_said(hass: HomeAssistant, init_integration, mock_config_entry, caplog) -> None:
    """Test that a detection the camera no longer has does not go unnoticed, and does not stop the others."""
    detection = await link(hass, mock_config_entry, "armed_night", detections=("gone", INTRUSION))
    assert detection.enabled is True
    assert "Cannot turn on gone" in caplog.text

    # what worked can still be switched by hand
    detection.enabled = False
    await poll(hass, mock_config_entry)
    assert detection.enabled is False


async def test_camera_still_starting(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that Home Assistant tries again instead of going on without detections."""
    for endpoint in ("Event/triggers", "Streaming/channels"):
        url = f"{TEST_HOST}/ISAPI/{endpoint}"
        before = respx.get(url).return_value
        respx.get(url).respond(status_code=503)
        await hass.config_entries.async_reload(mock_config_entry.entry_id)
        assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY, endpoint
        respx.get(url).return_value = before


async def test_alarm_renamed(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that the link follows the alarm to its new name."""
    registry = er.async_get(hass)
    registry.async_get_or_create("alarm_control_panel", "test", "1", suggested_object_id="house")
    detection = await link(hass, mock_config_entry, "disarmed")

    registry.async_update_entity(ALARM, new_entity_id="alarm_control_panel.home")
    hass.states.async_remove(ALARM)
    hass.states.async_set("alarm_control_panel.home", "disarmed")
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set("alarm_control_panel.home", "armed_away")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_config_entry.options["alarm_entity"] == "alarm_control_panel.home"
    assert detection.enabled is True


async def test_missing_alarm_is_said(hass: HomeAssistant, init_integration, mock_config_entry, caplog) -> None:
    """Test an alarm that does not exist."""
    options = {"alarm_entity": "alarm_control_panel.gone", "alarm_modes": MODES, "alarm_detections": [INTRUSION]}
    hass.config_entries.async_update_entry(mock_config_entry, options=options)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    assert "alarm_control_panel.gone does not exist" in caplog.text


async def test_switch_by_hand_stays(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that polling does not undo what a person switched."""
    detection = await link(hass, mock_config_entry, "disarmed")
    writes = detection.writes
    detection.enabled = True
    await poll(hass, mock_config_entry)
    assert detection.enabled is True
    assert detection.writes == writes


async def test_options_form(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test the settings, and that night and away are suggested."""
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    suggested = {str(key): (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert suggested["alarm_modes"] == MODES
    assert suggested["alarm_detections"] == [MOTION, INTRUSION]

    detection = Detection()
    hass.states.async_set(ALARM, "disarmed")
    options = {"alarm_entity": ALARM, "alarm_modes": MODES, "alarm_detections": [INTRUSION], "report_detections": False}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input=options)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_config_entry.options == options
    assert detection.enabled is False


async def test_options_form_guards(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test a link that would do nothing, and a stored detection the camera no longer has."""
    await link(hass, mock_config_entry, "disarmed", detections=("gone", INTRUSION))
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    suggested = {str(key): (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert suggested["alarm_detections"] == [INTRUSION]

    empty = {"alarm_entity": ALARM, "alarm_modes": MODES, "alarm_detections": []}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input=empty)
    assert result["errors"] == {"alarm_detections": "no_detections"}

    unlinked = {"alarm_modes": MODES, "alarm_detections": []}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input=unlinked)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_unknown_states_change_nothing(init_integration, mock_config_entry) -> None:
    """Test states that say nothing about the mode."""
    for state in (None, "unknown", "unavailable", "arming", "disarming", "pending", "triggered"):
        assert detection_wanted(state, MODES) is None
