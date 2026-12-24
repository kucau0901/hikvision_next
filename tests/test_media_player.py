"""Tests for the speaker."""

import asyncio
from unittest.mock import patch

import httpx
import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.hikvision_next.isapi.audio_stream import AudioStreamError
from tests.conftest import TEST_CONFIG_CONTROLS_ONLY

PLAYER = "media_player.camera_3_speaker"
SOUND = "http://1.0.0.9/chime.mp3"

pytestmark = [
    pytest.mark.parametrize("mock_config_entry", [TEST_CONFIG_CONTROLS_ONLY], indirect=True),
    pytest.mark.parametrize("init_integration", ["DS-2CD2T86G2-ISU"], indirect=True),
]


class FakeStream:
    """Stands in for the connection that carries audio."""

    def __init__(self) -> None:
        """Initialize."""
        self.sent = b""
        self.closed = False
        self.hold = asyncio.Event()
        self.hold.set()

    async def connect(self) -> None:
        """Connect."""

    async def play(self, audio, codec) -> None:
        """Take the audio."""
        async for data in audio:
            self.sent += data
        await self.hold.wait()

    async def close(self) -> None:
        """Close."""
        self.closed = True


@pytest.fixture
def stream():
    """Replace ffmpeg and the connection."""
    fake = FakeStream()

    async def transcode(self, source, codec):
        assert codec == "G.711ulaw"
        if "broken" in source:
            raise AudioStreamError("The media has no sound")
        yield b"one"
        yield b"two"

    package = "custom_components.hikvision_next"
    with (
        patch(f"{package}.media_player.HikvisionSpeaker._transcode", transcode),
        patch(f"{package}.isapi.ISAPIClient.get_audio_stream", return_value=fake),
    ):
        yield fake


async def call(hass: HomeAssistant, service: str, **data) -> None:
    """Call a media player action."""
    await hass.services.async_call("media_player", service, {"entity_id": PLAYER, **data}, blocking=True)


async def play(hass: HomeAssistant, media: str = SOUND) -> None:
    """Play a sound."""
    await call(hass, "play_media", media_content_id=media, media_content_type="music")


async def test_play(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test playing a sound to its end."""
    assert hass.states.get(PLAYER).state == "idle"
    stream.hold.clear()
    await play(hass)
    assert hass.states.get(PLAYER).state == "playing"
    assert speaker.codec == "G.711ulaw"
    assert speaker.open.call_count == 1

    stream.hold.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert stream.sent == b"onetwo"
    assert stream.closed
    assert speaker.close.call_count == 2  # before opening, and at the end
    assert hass.states.get(PLAYER).state == "idle"


async def test_stop(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test stopping a sound."""
    stream.hold.clear()
    await play(hass)
    await call(hass, "media_stop")
    assert stream.closed
    assert hass.states.get(PLAYER).state == "idle"


async def test_stop_before_it_is_heard(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test stopping a sound that takes long to begin: nothing is heard, and the speaker is free."""
    connecting, closing, answer = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_connect():
        connecting.set()
        await asyncio.sleep(60)

    async def slow_close():
        closing.set()
        await answer.wait()
        stream.closed = True

    stream.connect, stream.close = slow_connect, slow_close
    async with asyncio.timeout(5):
        sound = hass.async_create_task(play(hass))
        await connecting.wait()
        first = hass.async_create_task(call(hass, "media_stop"))
        await closing.wait()
        second = hass.async_create_task(call(hass, "media_stop"))  # which must not disturb the first
        await asyncio.sleep(0.05)
        answer.set()
        await asyncio.gather(sound, first, second)
    assert stream.sent == b""
    assert stream.closed
    assert speaker.close.call_count == 2  # before opening, and at the end
    assert hass.states.get(PLAYER).state == "idle"

    del stream.connect, stream.close
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert stream.sent == b"onetwo"


@pytest.mark.parametrize("before", ["starting", "ending"])
async def test_stop_a_sound_waiting_its_turn(hass: HomeAssistant, speaker, init_integration, stream, before) -> None:
    """Test that a sound behind another one is not heard either."""
    reached, answer = asyncio.Event(), asyncio.Event()

    async def slow():
        reached.set()
        await answer.wait()

    setattr(stream, "connect" if before == "starting" else "close", slow)
    async with asyncio.timeout(5):
        first = hass.async_create_task(play(hass))
        await reached.wait()
        second = hass.async_create_task(play(hass))
        await asyncio.sleep(0.05)
        stop = hass.async_create_task(call(hass, "media_stop"))
        await asyncio.sleep(0.05)
        sent = stream.sent
        answer.set()
        await asyncio.gather(first, second, stop)
    assert speaker.open.call_count == 1  # by the first
    assert stream.sent == sent
    assert hass.states.get(PLAYER).state == "idle"


@pytest.mark.parametrize("why", ["failed", "stopped"])
async def test_giving_back_the_speaker_is_let_finish(hass, speaker, init_integration, stream, why) -> None:
    """Test a start that failed and is then stopped, or that was stopped and whose caller is then cancelled."""
    connecting, closing, answer = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def connect():
        connecting.set()
        if why == "failed":
            raise AudioStreamError("busy")
        await asyncio.sleep(60)

    async def slow_close():
        closing.set()
        await answer.wait()
        stream.closed = True

    stream.connect, stream.close = connect, slow_close
    async with asyncio.timeout(5):
        sound = asyncio.ensure_future(play(hass))
        await connecting.wait()
        stop = None if why == "failed" else hass.async_create_task(call(hass, "media_stop"))
        await closing.wait()
        if why == "failed":
            stop = hass.async_create_task(call(hass, "media_stop"))
        else:
            sound.cancel()
        await asyncio.sleep(0.05)
        answer.set()
        with pytest.raises(HomeAssistantError if why == "failed" else asyncio.CancelledError):
            await sound
        await stop
    assert stream.closed
    assert speaker.close.call_count == 2  # before opening, and at the end


async def test_stop_while_a_sound_is_ending(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test that the end is let finish: the channel closed, and the player idle."""
    closing, answer = asyncio.Event(), asyncio.Event()

    async def slow_close():
        closing.set()
        await answer.wait()
        stream.closed = True

    stream.close = slow_close
    await play(hass)
    await closing.wait()
    stop = hass.async_create_task(call(hass, "media_stop"))
    await asyncio.sleep(0)
    answer.set()
    await stop
    assert stream.closed
    assert speaker.close.call_count == 2
    assert hass.states.get(PLAYER).state == "idle"


async def test_next_sound_waits_for_the_last(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test a play that is cancelled while it waits, as an automation in restart mode does."""
    closing, answer = asyncio.Event(), asyncio.Event()

    async def slow_close():
        closing.set()
        await answer.wait()

    stream.close = slow_close
    await play(hass)
    await closing.wait()
    first = asyncio.ensure_future(play(hass))
    await asyncio.sleep(0.05)
    first.cancel()
    second = asyncio.ensure_future(play(hass))
    await asyncio.sleep(0.05)
    assert speaker.open.call_count == 1  # the last one still has the channel
    answer.set()
    await second
    assert speaker.open.call_count == 2


async def test_codec_not_taken(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test that nothing is sent to a device that would play it as noise."""
    speaker.takes_codec = False
    with pytest.raises(HomeAssistantError, match="G.711"):
        await play(hass)
    assert stream.sent == b""
    assert speaker.listen.call_count == 1
    assert speaker.open.call_count == 1  # to listen
    assert speaker.close.call_count == 2  # before opening, and after listening


@pytest.mark.parametrize("delay", [0, 1.4])
async def test_codec_taken_but_not_reported(hass: HomeAssistant, speaker, init_integration, stream, delay) -> None:
    """Test a camera that always reports the same codec, whatever it uses, also over a slow network."""
    speaker.reports_codec = False
    speaker.delay = delay
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert speaker.reported == "G.722.1"
    assert stream.sent == b"onetwo"

    # A restart of the camera may bring the old codec back: set it each time, but listen only once
    speaker.codec = "G.722.1"
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert speaker.codec == "G.711ulaw"
    assert speaker.listen.call_count == 1


async def test_listening_leaves_the_channel_closed(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test a sound that is cancelled just as the camera opens the channel to be listened to."""
    speaker.reports_codec = False
    opened = asyncio.Event()

    async def slow_open(_):
        opened.set()
        await asyncio.sleep(60)

    speaker.open.mock(side_effect=slow_open)
    sound = asyncio.ensure_future(play(hass))
    async with asyncio.timeout(5):
        await opened.wait()
    sound.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sound
    assert speaker.close.call_count == 2


async def test_failing_close_after_listening(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test a camera that has let go of the channel by itself, and refuses to close it."""
    speaker.reports_codec = False
    speaker.close.mock(return_value=httpx.Response(403))
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert stream.sent == b"onetwo"


async def test_codec_that_cannot_be_told_by_listening(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test a codec that may be as fast as G.711: it is not guessed."""
    speaker.codec = speaker.reported = "MP2L2"
    speaker.takes_codec = False
    with pytest.raises(HomeAssistantError, match="G.711"):
        await play(hass)
    assert speaker.listen.call_count == 0
    assert speaker.open.call_count == 0


async def test_listening_fails(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test that a refusal is reported, not taken for sound, and the channel given back."""
    speaker.reports_codec = False
    speaker.listen.mock(return_value=httpx.Response(403, content=bytes(8000)))
    with pytest.raises(HomeAssistantError, match="403"):
        await play(hass)
    assert stream.sent == b""
    assert speaker.close.call_count == 2


async def test_bad_media_does_not_take_the_speaker(hass, speaker, init_integration, stream) -> None:
    """Test that a failure is reported to who asked."""
    with pytest.raises(HomeAssistantError, match="no sound"):
        await play(hass, "http://1.0.0.9/broken.mp3")
    assert speaker.open.call_count == 0
    assert speaker.close.call_count == 0  # someone else may be talking
    assert hass.states.get(PLAYER).state == "idle"


async def test_local_files_are_refused(hass: HomeAssistant, speaker, init_integration, stream) -> None:
    """Test that a file of the host cannot be read by its path."""
    for media in ("file:///config/secrets.yaml", "concat:/config/secrets.yaml"):
        with pytest.raises(ServiceValidationError):
            await play(hass, media)


async def test_volume(hass: HomeAssistant, speaker, init_integration) -> None:
    """Test that it starts quiet, and can be set."""
    assert hass.states.get(PLAYER).attributes["volume_level"] == 0.5
    await call(hass, "volume_set", volume_level=0.2)
    assert hass.states.get(PLAYER).attributes["volume_level"] == 0.2


@pytest.fixture
def quiet_before(hass: HomeAssistant) -> None:
    """Have a volume from before a restart."""
    mock_restore_cache(hass, [State(PLAYER, "idle", {"volume_level": 0.1})])


async def test_volume_is_remembered(hass: HomeAssistant, quiet_before, speaker, init_integration) -> None:
    """Test that a restart does not make the speaker loud."""
    assert hass.states.get(PLAYER).attributes["volume_level"] == 0.1


async def test_no_speaker(hass: HomeAssistant, init_integration) -> None:
    """Test a camera without one."""
    assert hass.states.get(PLAYER) is None
