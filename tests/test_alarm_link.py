"""Tests for detection that follows an alarm."""

import httpx
import pytest
import respx
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.hikvision_next.alarm_link import detection_wanted
from custom_components.hikvision_next.const import EVENTS_COORDINATOR
from tests.conftest import TEST_CONFIG_CONTROLS_ONLY, TEST_HOST

CAMERA = "DS-2CD2T86G2-ISU"
ALARM = "alarm_control_panel.house"
INTRUSION = "ds_2cd2t86g2_isu_sl00000000aawrae0000000_1_fielddetection"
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
        self.enabled = b"<enabled>true</enabled>" in request.content
        self.writes += 1
        return httpx.Response(200, text="<ResponseStatus/>")


async def link(hass: HomeAssistant, entry, alarm_state: str, modes=MODES) -> Detection:
    """Link the intrusion detection to an alarm."""
    detection = Detection()
    hass.states.async_set(ALARM, alarm_state)
    options = {"alarm_entity": ALARM, "alarm_modes": modes, "alarm_detections": [INTRUSION]}
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return detection


async def set_alarm(hass: HomeAssistant, state: str) -> None:
    """Change the alarm."""
    hass.states.async_set(ALARM, state)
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

    detection.offline = False
    await mock_config_entry.runtime_data.coordinators[EVENTS_COORDINATOR].async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert detection.enabled is True


async def test_switch_by_hand_stays(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that polling does not undo what a person switched."""
    detection = await link(hass, mock_config_entry, "disarmed")
    writes = detection.writes
    detection.enabled = True
    await mock_config_entry.runtime_data.coordinators[EVENTS_COORDINATOR].async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert detection.enabled is True
    assert detection.writes == writes


async def test_options_form(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test the settings, and that night and away are suggested."""
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    suggested = {str(key): (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert suggested["alarm_modes"] == MODES
    assert suggested["alarm_detections"] == [INTRUSION]

    detection = Detection()
    hass.states.async_set(ALARM, "disarmed")
    options = {"alarm_entity": ALARM, "alarm_modes": MODES, "alarm_detections": [INTRUSION]}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input=options)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_config_entry.options == options
    assert detection.enabled is False


async def test_unknown_states_change_nothing(init_integration, mock_config_entry) -> None:
    """Test states that say nothing about the mode."""
    for state in (None, "unknown", "unavailable", "arming", "disarming", "pending", "triggered"):
        assert detection_wanted(state, MODES) is None
