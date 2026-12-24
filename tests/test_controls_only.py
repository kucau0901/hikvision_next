"""Tests for a camera that is already in Home Assistant through another integration."""

from datetime import timedelta

import httpx
import pytest
import respx
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
import homeassistant.helpers.device_registry as dr
import homeassistant.helpers.entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.hikvision_next.const import (
    ALARM_SERVER_PATH,
    DOMAIN,
    EVENTS_COORDINATOR,
    HIKVISION_EVENT,
)
from custom_components.hikvision_next.isapi import ISAPIClient
from custom_components.hikvision_next.notifications import EventNotificationsView
from tests.conftest import TEST_CONFIG_CONTROLS_ONLY, TEST_CONFIG_WITH_ALARM_SERVER, TEST_HOST, mock_device_endpoints
from tests.test_notifications import mock_event_notification

CAMERA = "DS-2CD2T86G2-ISU"
REPORTING = {**TEST_CONFIG_WITH_ALARM_SERVER, "controls_only": True, "set_alarm_server": False}
HOSTS = f"{TEST_HOST}/ISAPI/Event/notification/httpHosts"


def domains(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Get the kinds of entities an entry has."""
    return {entity.domain for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}


@pytest.mark.parametrize("mock_config_entry", [TEST_CONFIG_CONTROLS_ONLY], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_no_duplicates(hass: HomeAssistant, speaker, init_integration, mock_config_entry) -> None:
    """Test that only the controls are added."""
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert domains(hass, mock_config_entry) == {"switch", "media_player"}

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_changing_to_controls_only(hass: HomeAssistant, speaker, init_integration, mock_config_entry) -> None:
    """Test that the duplicates go when the choice is made later."""
    assert {"camera", "image", "binary_sensor"} <= domains(hass, mock_config_entry)

    hass.config_entries.async_update_entry(mock_config_entry, data=TEST_CONFIG_CONTROLS_ONLY)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert domains(hass, mock_config_entry) == {"switch", "media_player"}


@pytest.mark.parametrize(
    "mock_config_entry", [{**TEST_CONFIG_WITH_ALARM_SERVER, "controls_only": True}], indirect=True
)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_notifications_host_left_alone(hass, respx_mock, init_integration, mock_config_entry) -> None:
    """Test that nothing is written to the camera."""
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert not [call for call in respx_mock.calls if call.request.method != "GET"]


@pytest.mark.parametrize("mock_config_entry", [TEST_CONFIG_CONTROLS_ONLY], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_switches_need_no_surveillance_center(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that all detection switches are there, and that one a person disabled stays so."""
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    assert not [entity.entity_id for entity in entities if entity.disabled]

    entity_id = next(entity.entity_id for entity in entities if entity.entity_id.endswith("linedetection"))
    registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.USER


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_events_while_another_camera_is_offline(hass: HomeAssistant, init_integration) -> None:
    """Test that a camera that is not loaded does not stop the events of a recorder, which come without its MAC."""
    offline = MockConfigEntry(domain=DOMAIN, data=TEST_CONFIG_CONTROLS_ONLY, version=3, unique_id="offline")
    offline.add_to_hass(hass)
    await EventNotificationsView(hass).post(mock_event_notification("nvr_2_fielddetection"))
    sensor = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_fielddetection"
    assert hass.states.get(sensor).state == "on"


@pytest.mark.parametrize("init_integration", [("DS-2CD2386G2-IU", True)], indirect=True)
async def test_storage_without_notifications_host(hass, init_integration, mock_config_entry, caplog) -> None:
    """Test a camera that has a memory card and keeps its notifications host to itself."""
    respx.get(f"{TEST_HOST}/ISAPI/Event/notification/httpHosts").respond(status_code=403)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert "Error adding entity" not in caplog.text


class NotificationsHost:
    """Where a camera sends its detections, which it remembers."""

    def __init__(self) -> None:
        """Initialize."""
        self.page = (
            "<HttpHostNotificationList><HttpHostNotification><id>1</id><url>/</url><protocolType>HTTP</protocolType>"
            "<addressingFormatType>ipaddress</addressingFormatType><ipAddress>0.0.0.0</ipAddress><portNo>80</portNo>"
            "</HttpHostNotification></HttpHostNotificationList>"
        )
        self.answer: int | Exception = 200
        self.writes = 0
        respx.get(HOSTS).mock(side_effect=lambda _: httpx.Response(200, text=self.page))
        respx.put(HOSTS).mock(side_effect=self.write)

    def write(self, request: httpx.Request) -> httpx.Response:
        """Take another host, or refuse it."""
        self.writes += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer == 200:
            self.page = request.content.decode()
        return httpx.Response(self.answer, text="<ResponseStatus/>")


async def report(hass: HomeAssistant, entry: MockConfigEntry, on: bool) -> None:
    """Choose whether a camera reports its detections."""
    form = await hass.config_entries.options.async_init(entry.entry_id)
    choice = {"alarm_modes": ["armed_away"], "alarm_detections": [], "report_detections": on}
    await hass.config_entries.options.async_configure(form["flow_id"], user_input=choice)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("mock_config_entry", [REPORTING], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_reports_detections(hass, hass_client_no_auth, speaker, init_integration, mock_config_entry) -> None:
    """Test that a camera tells what it detects, to the address it was given, and adds nothing for it."""
    host = NotificationsHost()
    await report(hass, mock_config_entry, True)
    assert "<ipAddress>1.0.0.11</ipAddress>" in host.page
    assert "<portNo>8123</portNo>" in host.page
    assert f"<url>{ALARM_SERVER_PATH}</url>" in host.page
    assert domains(hass, mock_config_entry) == {"switch", "media_player"}

    events = async_capture_events(hass, HIKVISION_EVENT)
    client = await hass_client_no_auth()
    body = await mock_event_notification("fielddetection_human").read()
    response = await client.post(ALARM_SERVER_PATH, data=body, headers={"Content-Type": "application/xml"})
    assert response.status == 200
    await hass.async_block_till_done()

    assert len(events) == 1
    data = events[0].data
    assert (data["event_id"], data["detection_target"], data["channel_id"]) == ("fielddetection", "human", 1)
    assert hass.states.get(data["switch"]).attributes["friendly_name"].endswith("Intrusion Detection")
    reported = er.async_entries_for_device(er.async_get(hass), data["device_id"])
    assert {entity.domain for entity in reported} == {"switch", "media_player"}
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


@pytest.mark.parametrize("mock_config_entry", [REPORTING], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_stops_reporting(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that the camera is told to stop when the choice is undone."""
    host = NotificationsHost()
    await report(hass, mock_config_entry, True)
    await report(hass, mock_config_entry, False)
    assert "<ipAddress>0.0.0.0</ipAddress>" in host.page


@pytest.mark.parametrize("mock_config_entry", [{**REPORTING, "host": "http://1.0.0.77"}], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_only_who_was_asked_reports(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test two cameras of which one reports: the detections of the other are not taken for its."""
    mock_device_endpoints("DS-2CD2386G2-IU")
    other = MockConfigEntry(domain=DOMAIN, data=REPORTING, options={"report_detections": True}, version=3)
    other.add_to_hass(hass)
    respx.put(HOSTS).respond(text="<ResponseStatus/>")
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    events = async_capture_events(hass, HIKVISION_EVENT)

    request = mock_event_notification("fielddetection_human")
    await EventNotificationsView(hass).post(request)
    request.remote = "1.0.0.77"
    await EventNotificationsView(hass).post(request)
    # Its own, by its MAC address and then by its address
    mock_config_entry.runtime_data.device_info.mac_address = "ac:b9:2f:49:44:75"
    await EventNotificationsView(hass).post(request)
    await hass.async_block_till_done()

    assert len(events) == 1
    assert dr.async_get(hass).async_get(events[0].data["device_id"]).config_entry_id == other.entry_id
    assert await hass.config_entries.async_unload(other.entry_id)


@pytest.mark.parametrize("mock_config_entry", [REPORTING], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_no_events_when_not_asked(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test the only camera there is, when it still sends what it no longer has to."""
    events = async_capture_events(hass, HIKVISION_EVENT)
    await EventNotificationsView(hass).post(mock_event_notification("fielddetection_human"))
    await hass.async_block_till_done()
    assert not events


@pytest.mark.parametrize("mock_config_entry", [REPORTING], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectError("offline")])
async def test_tries_again_to_be_told(hass: HomeAssistant, init_integration, mock_config_entry, error) -> None:
    """Test that a camera that is briefly gone during setup is tried again: its alarm link must not stay off."""
    host = NotificationsHost()
    await report(hass, mock_config_entry, True)
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    host.answer = error
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY

    host.answer = 200
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_config_entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("mock_config_entry", [REPORTING], indirect=True)
@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
@pytest.mark.parametrize("answer", [400, 401, 403, 503])
async def test_refuses_to_report(hass, speaker, init_integration, mock_config_entry, caplog, answer) -> None:
    """Test a camera that does not take the notifications host: it is said, tried again, and the rest works."""
    host = NotificationsHost()
    host.answer = answer
    await report(hass, mock_config_entry, True)
    assert domains(hass, mock_config_entry) == {"switch", "media_player"}

    events = mock_config_entry.runtime_data.coordinators[EVENTS_COORDINATOR]
    writes = host.writes
    await events.async_refresh()
    await events.async_refresh()
    assert host.writes == writes + 2
    assert caplog.text.count("does not report its detections") == 1  # said once, however often it is tried
    assert "Cannot set the notifications host" not in caplog.text

    host.answer = 200
    await events.async_refresh()
    assert f"<url>{ALARM_SERVER_PATH}</url>" in host.page
    writes = host.writes
    await events.async_refresh()
    assert host.writes == writes


@pytest.mark.parametrize("mock_config_entry", [REPORTING], indirect=True)
@pytest.mark.parametrize("init_integration", ["DS-2CD2T46G2-ISU"], indirect=True)
async def test_reports_an_alarm_input(hass: HomeAssistant, init_integration, mock_config_entry) -> None:
    """Test that an alarm input is reported with its own switch."""
    NotificationsHost()
    await report(hass, mock_config_entry, True)
    events = async_capture_events(hass, HIKVISION_EVENT)
    await EventNotificationsView(hass).post(mock_event_notification("cam1_DS-2CD2T46G2-ISU_io_notification"))
    await hass.async_block_till_done()
    assert events[0].data["event_id"] == "io"
    assert events[0].data["switch"].endswith("_1_io")


def test_person_in_several_regions() -> None:
    """Test a report about two regions."""
    entry = "<DetectionRegionEntry><regionID>{}</regionID><detectionTarget>{}</detectionTarget></DetectionRegionEntry>"
    for targets, expected in ((("vehicle", "human"), ("human", 2)), (("vehicle", "vehicle"), ("vehicle", 1))):
        regions = "".join(entry.format(number, target) for number, target in enumerate(targets, 1))
        alert = ISAPIClient.parse_event_notification(
            "<EventNotificationAlert><eventType>fielddetection</eventType><channelID>1</channelID>"
            f"<DetectionRegionList>{regions}</DetectionRegionList></EventNotificationAlert>"
        )
        assert (alert.detection_target, alert.region_id) == expected


@pytest.mark.parametrize("init_integration", [CAMERA], indirect=True)
async def test_reporting_is_not_asked_with_event_sensors(hass, init_integration, mock_config_entry) -> None:
    """Test that the choice is only there where it does something."""
    form = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    assert "report_detections" not in form["data_schema"].schema
