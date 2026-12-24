"""The speaker of a Hikvision device, as a media player."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import suppress
import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from homeassistant.components import media_source
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.media_player import (
    ATTR_MEDIA_VOLUME_LEVEL,
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util.ssl import get_default_context, get_default_no_verify_context

from . import HikvisionConfigEntry
from .hikvision_device import HikvisionDevice
from .isapi import ISAPIForbiddenError, ISAPIUnauthorizedError
from .isapi.audio_stream import SAMPLE_RATE, AudioStream, AudioStreamError

_LOGGER = logging.getLogger(__name__)

DEFAULT_VOLUME = 0.5  # these speakers are made to be heard across a garden
START_TIMEOUT = 20
FFMPEG_FORMATS = {"G.711ulaw": "mulaw", "G.711alaw": "alaw"}
PLAY_ERRORS = (AudioStreamError, ISAPIForbiddenError, ISAPIUnauthorizedError, httpx.HTTPError, TimeoutError)


async def async_setup_entry(
    hass: HomeAssistant, entry: HikvisionConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add a media player for each speaker."""
    device = entry.runtime_data
    async_add_entities([HikvisionSpeaker(device, channel_id) for channel_id in device.audio_channels])


class HikvisionSpeaker(MediaPlayerEntity, RestoreEntity):
    """Plays sound on the device through its two-way audio channel."""

    _attr_has_entity_name = True
    _attr_translation_key = "speaker"
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_media_content_type = MediaType.MUSIC
    _attr_should_poll = False
    _attr_state = MediaPlayerState.IDLE
    _attr_volume_level = DEFAULT_VOLUME
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.VOLUME_SET
    )

    def __init__(self, device: HikvisionDevice, channel_id: str) -> None:
        """Initialize."""
        self._device = device
        self._channel_id = channel_id
        self._attr_unique_id = f"{device.device_info.serial_no}_speaker_{channel_id}"
        self._attr_device_info = device.hass_device_info()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._starting: asyncio.Task | None = None
        self._releasing = False
        self._stops = 0

    async def async_added_to_hass(self) -> None:
        """Restore the volume, so a restart does not make the speaker loud."""
        await super().async_added_to_hass()
        if last_state := await self.async_get_last_state():
            volume = last_state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL)
            if volume is not None:
                self._attr_volume_level = volume

    async def async_will_remove_from_hass(self) -> None:
        """Stop playing."""
        await self.async_media_stop()

    async def async_browse_media(
        self, media_content_type: MediaType | str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """Browse the audio Home Assistant has."""
        return await media_source.async_browse_media(
            self.hass, media_content_id, content_filter=lambda item: item.media_content_type.startswith("audio/")
        )

    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume, from the next sound on."""
        self._attr_volume_level = volume
        self.async_write_ha_state()

    async def async_media_stop(self) -> None:
        """Stop playing, or what is about to play."""
        self._stops += 1
        self._cancel_start()
        async with self._lock:
            await self._stop()

    def _cancel_start(self) -> None:
        """End what is about to play, unless it already gives back the speaker: that must be let finish."""
        if self._starting and not self._releasing and not self._starting.cancelling():
            self._starting.cancel()

    async def async_play_media(self, media_type: MediaType | str, media_id: str, **kwargs: Any) -> None:
        """Play a sound, in place of the one playing."""
        stops = self._stops
        async with self._lock:
            await self._stop()
            if stops != self._stops:
                return  # stopped while it waited for its turn
            # A task of its own: a voice can take seconds to make, and must not be heard when stopped meanwhile
            self._starting = self.hass.async_create_task(self._start(media_id), f"{self.entity_id} start")
            try:
                await asyncio.shield(self._starting)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    self._cancel_start()
                    await asyncio.wait([self._starting])
                    raise
            finally:
                self._starting = None

    async def _start(self, media_id: str) -> None:
        """Take the speaker and begin to play."""
        source = await self._resolve(media_id)
        try:
            codec = await self._device.prepare_audio_channel(self._channel_id)
        except PLAY_ERRORS as ex:
            raise HomeAssistantError(f"Cannot use the speaker: {ex}") from ex

        audio = self._transcode(source, codec)
        verify_ssl = self._device.verify_ssl
        stream = self._device.get_audio_stream(
            self._channel_id, get_default_context() if verify_ssl else get_default_no_verify_context()
        )
        opened = False
        try:
            # The media first: a bad file must not take the speaker.
            async with asyncio.timeout(START_TIMEOUT):
                first = await anext(audio)
            opened = True
            await self._device.open_audio_channel(self._channel_id)
            await stream.connect()
        except PLAY_ERRORS as ex:
            await self._release(audio, stream, opened)
            raise HomeAssistantError(f"Cannot play: {ex or type(ex).__name__}") from ex
        except BaseException:
            await self._release(audio, stream, opened)
            raise

        self._attr_state = MediaPlayerState.PLAYING
        self.async_write_ha_state()
        self._task = self.hass.async_create_background_task(
            self._play(first, audio, stream, codec), f"{self.entity_id} play"
        )

    async def _resolve(self, media_id: str) -> str:
        """Return the file or the address ffmpeg is to read."""
        if media_source.is_media_source_id(media_id):
            media = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            if media.path:
                return str(media.path)
            media_id = media.url
        url = async_process_play_media_url(self.hass, media_id)
        if urlparse(url).scheme not in ("http", "https"):
            raise ServiceValidationError("Only media sources and http(s) addresses can be played")
        return url

    async def _transcode(self, source: str, codec: str) -> AsyncGenerator[bytes]:
        """Turn any media into the audio the device takes."""
        # A radio that goes silent without hanging up would hold the speaker for ever
        timeout = ("-rw_timeout", str(START_TIMEOUT * 1_000_000)) if source.startswith(("http://", "https://")) else ()
        process = await asyncio.create_subprocess_exec(
            get_ffmpeg_manager(self.hass).binary,
            *("-nostdin", "-hide_banner", "-loglevel", "error"),
            *timeout,
            *("-i", source, "-vn", "-af", f"volume={self.volume_level:.2f}"),
            *("-ac", "1", "-ar", str(SAMPLE_RATE), "-f", FFMPEG_FORMATS[codec], "pipe:1"),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        errors = asyncio.ensure_future(process.stderr.read())
        empty = True
        try:
            while data := await process.stdout.read(4096):
                empty = False
                yield data
            if empty:
                # The address may be signed: keep it out of the log.
                lines = (await errors).decode(errors="replace").replace(source, "the media").strip().splitlines()
                raise AudioStreamError(lines[-1] if lines else "The media has no sound")
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
            errors.cancel()

    async def _play(self, first: bytes, audio: AsyncGenerator[bytes], stream: AudioStream, codec: str) -> None:
        """Send the sound until it ends or is stopped."""

        async def whole() -> AsyncGenerator[bytes]:
            yield first
            async for data in audio:
                yield data

        try:
            await stream.play(whole(), codec)
        except AudioStreamError as ex:
            _LOGGER.warning("%s stopped: %s", self.entity_id, ex)
        finally:
            try:
                await self._release(audio, stream)
            finally:
                self._attr_state = MediaPlayerState.IDLE
                self.async_write_ha_state()

    async def _stop(self) -> None:
        """End the sound that is playing, and wait until the speaker is free."""
        if self._task and not self._task.done():
            if not self._releasing:  # it is ending by itself, and must be let finish
                self._task.cancel()
            await asyncio.wait([self._task])
        self._task = None

    async def _release(self, audio: AsyncGenerator[bytes], stream: AudioStream, opened: bool = True) -> None:
        """Give back ffmpeg, the connection and, if it was taken, the audio channel."""
        self._releasing = True
        try:
            with suppress(RuntimeError):
                await audio.aclose()
            await stream.close()
            if opened:
                with suppress(*PLAY_ERRORS):
                    await self._device.close_audio_channel(self._channel_id)
        finally:
            self._releasing = False
