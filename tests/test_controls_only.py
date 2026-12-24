"""Tests for a camera that is already in Home Assistant through another integration."""

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
import homeassistant.helpers.entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.conftest import TEST_CONFIG_CONTROLS_ONLY, TEST_CONFIG_WITH_ALARM_SERVER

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
