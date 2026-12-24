"""Tests for the blueprint with which a camera speaks to whom it detects."""

import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint import models
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util, yaml as yaml_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.hikvision_next.const import HIKVISION_EVENT
from tests.conftest import TEST_CONFIG_CONTROLS_ONLY
from tests.test_alarm_link import ALARM, CAMERA, INTRUSION, Detection, link

BLUEPRINT = Path(__file__).parent.parent / "blueprints" / "speak_to_detected_person.yaml"
SWITCH = f"switch.{INTRUSION}"
WAIT = 15
PAUSE = 30

pytestmark = [
    pytest.mark.parametrize("mock_config_entry", [TEST_CONFIG_CONTROLS_ONLY], indirect=True),
    pytest.mark.parametrize("init_integration", [CAMERA], indirect=True),
]


class House:
    """A camera that speaks, in a house with an alarm."""

    def __init__(self, hass: HomeAssistant, player: er.RegistryEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.player = player
        self.now = dt_util.utcnow()
        self.spoken = async_mock_service(hass, "tts", "speak")
        self.stopped = async_mock_service(hass, "media_player", "media_stop")
        self.detection: Detection | None = None

    @property
    def busy(self) -> bool:
        """Whether the automation runs."""
        return self.hass.states.get("automation.speak").attributes["current"] > 0

    async def settle(self) -> None:
        """Let everything happen that can. Waiting until all is done would wait for the delays too."""
        for _ in range(500):
            await asyncio.sleep(0)

    async def set_alarm(self, state: str) -> None:
        """Change the alarm."""
        self.hass.states.async_set(ALARM, state)
        await self.settle()

    async def sees(self, event_id: str = "fielddetection", **data) -> None:
        """Report a detection."""
        event = {"device_id": self.player.device_id, "switch": SWITCH, "event_id": event_id, **data}
        self.hass.bus.async_fire(HIKVISION_EVENT, event)
        await self.settle()

    async def wait(self, seconds: int) -> None:
        """Let time pass."""
        self.now += timedelta(seconds=seconds)
        async_fire_time_changed(self.hass, self.now)
        await self.settle()


@pytest.fixture
async def house(hass: HomeAssistant, speaker, init_integration, mock_config_entry) -> House:
    """Set up a camera whose detection follows the alarm, and that speaks."""
    detection = await link(hass, mock_config_entry, "armed_away")
    entities = er.async_entries_for_config_entry(er.async_get(hass), mock_config_entry.entry_id)
    house = House(hass, next(entity for entity in entities if entity.domain == "media_player"))
    house.detection = detection

    def load(self, path):
        return models.Blueprint(
            yaml_util.load_yaml_dict(str(BLUEPRINT)),
            expected_domain=self.domain,
            path=path,
            schema=AUTOMATION_BLUEPRINT_SCHEMA,
        )

    inputs = {"camera": house.player.device_id, "alarm": ALARM, "tts_engine": "tts.voice", "message": "Go away"}
    config = {"alias": "Speak", "use_blueprint": {"path": "speak.yaml", "input": inputs}}
    with patch.object(models.DomainBlueprints, "_load_blueprint", load):
        assert await async_setup_component(hass, "automation", {"automation": config})
        await hass.async_block_till_done()
    assert hass.states.get("automation.speak").state == "on"
    return house


async def test_speaks_once_after_the_siren(house: House) -> None:
    """Test a person who stays there."""
    await house.sees(detection_target="human")
    await house.wait(WAIT - 1)
    assert house.busy
    assert not house.spoken
    await house.wait(2)
    assert len(house.spoken) == 1
    assert house.spoken[0].data["entity_id"] == ["tts.voice"]
    assert house.spoken[0].data["media_player_entity_id"] == [house.player.entity_id]
    assert house.spoken[0].data["message"] == "Go away"
    assert house.spoken[0].data["language"] == ""  # what the voice normally speaks

    await house.sees(detection_target="human")
    await house.wait(PAUSE + 1)
    assert len(house.spoken) == 1
    assert not house.stopped
    assert not house.busy

    await house.sees()  # a camera that does not say what it saw
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 2


@pytest.mark.parametrize("state", ["disarmed", "armed_home", "arming", "pending", "unavailable"])
async def test_silent_unless_armed(hass: HomeAssistant, house: House, state: str) -> None:
    """Test that a detection that is on although the alarm is not armed says nothing."""
    house.detection.obeys = False
    await house.set_alarm(state)
    assert hass.states.get(SWITCH).state == "on"
    await house.sees(detection_target="human")
    assert not house.busy
    assert not house.spoken


@pytest.mark.parametrize("obeys", [True, False])
async def test_disarmed_while_waiting(hass: HomeAssistant, house: House, obeys: bool) -> None:
    """Test who comes home, also when the camera does not turn its detection off."""
    house.detection.obeys = obeys
    await house.sees(detection_target="human")
    await house.set_alarm("disarmed")
    assert hass.states.get(SWITCH).state == ("off" if obeys else "on")
    assert not house.busy
    await house.wait(WAIT + 1)
    assert not house.spoken


async def test_disarmed_and_armed_again_while_waiting(house: House) -> None:
    """Test that who was seen before disarming is not spoken to after arming again."""
    await house.sees(detection_target="human")
    await house.set_alarm("disarmed")
    await house.set_alarm("armed_night")
    await house.wait(WAIT + 1)
    assert not house.spoken

    await house.sees(detection_target="human")
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 1


async def test_entry_delay_while_waiting(house: House) -> None:
    """Test an alarm that counts down when it is to speak: silent, as it may be who lives there."""
    await house.sees(detection_target="human")
    await house.set_alarm("pending")
    await house.wait(WAIT + 1)
    assert not house.spoken


async def test_detection_unknown(hass: HomeAssistant, house: House) -> None:
    """Test that a poll that failed does not make it silent, nor end what it says."""
    hass.states.async_set(SWITCH, "unknown")
    await house.sees(detection_target="human")
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 1
    hass.states.async_set(SWITCH, "unavailable")
    await house.settle()
    assert not house.stopped


async def test_disarmed_while_the_voice_is_made(house: House) -> None:
    """Test that it is stopped before it is heard, and not only when the voice is ready."""
    ready = asyncio.Event()

    async def slow_speak(call) -> None:
        house.spoken.append(call)
        await ready.wait()

    house.hass.services.async_register("tts", "speak", slow_speak)
    await house.sees(detection_target="human")
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 1
    await house.set_alarm("disarmed")
    assert house.stopped
    ready.set()
    await house.settle()
    assert not house.busy


@pytest.mark.parametrize("obeys", [True, False])
async def test_disarmed_while_speaking(house: House, obeys: bool) -> None:
    """Test that disarming ends the speech."""
    house.detection.obeys = obeys
    await house.sees(detection_target="human")
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 1
    assert not house.stopped
    await house.set_alarm("disarmed")
    assert house.stopped
    assert all(call.data["entity_id"] == [house.player.entity_id] for call in house.stopped)
    assert not house.busy


async def test_disarmed_while_a_long_message_is_heard(hass: HomeAssistant, house: House) -> None:
    """Test a message that lasts longer than the pause: it still stops when the alarm is disarmed."""
    await house.sees(detection_target="human")
    hass.states.async_set(house.player.entity_id, "playing")
    await house.wait(WAIT + 1)
    await house.wait(PAUSE + 1)
    assert house.busy
    assert not house.stopped
    await house.set_alarm("disarmed")
    assert house.stopped
    assert not house.busy


async def test_long_message_ends(hass: HomeAssistant, house: House) -> None:
    """Test that it is ready for the next one as soon as the message has ended."""
    await house.sees(detection_target="human")
    hass.states.async_set(house.player.entity_id, "playing")
    await house.wait(WAIT + 1)
    await house.wait(PAUSE + 1)
    hass.states.async_set(house.player.entity_id, "idle")
    await house.settle()
    assert not house.busy
    assert not house.stopped


async def test_detection_without_a_switch(house: House) -> None:
    """Test a report that does not tell which switch it belongs to."""
    await house.sees(detection_target="human", switch=None)
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 1


async def test_alarm_triggered(house: House) -> None:
    """Test an alarm that goes off: it speaks when it was armed, and not when it went off at home."""
    await house.sees(detection_target="human")
    await house.set_alarm("triggered")
    await house.wait(WAIT + 1)
    assert len(house.spoken) == 1
    assert not house.stopped
    await house.wait(PAUSE + 1)

    await house.set_alarm("armed_home")
    await house.set_alarm("triggered")
    await house.sees(detection_target="human")
    await house.wait(WAIT + 1)
    assert not house.busy
    assert len(house.spoken) == 1


async def test_only_people(house: House) -> None:
    """Test what is not a person."""
    await house.sees(detection_target="vehicle")
    await house.sees("scenechangedetection")
    assert not house.busy
