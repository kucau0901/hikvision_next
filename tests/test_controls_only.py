"""Tests for a camera that is already in Home Assistant through another integration."""

import pytest
import respx
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
import homeassistant.helpers.entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hikvision_next.const import DOMAIN
from custom_components.hikvision_next.notifications import EventNotificationsView
from tests.conftest import TEST_CONFIG_CONTROLS_ONLY, TEST_CONFIG_WITH_ALARM_SERVER, TEST_HOST
from tests.test_notifications import mock_event_notification

CAMERA = "DS-2CD2T86G2-ISU"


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
