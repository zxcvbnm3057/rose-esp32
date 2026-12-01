"""Route one Assist conversation per Rose board."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import io
import logging
import wave

from homeassistant.components import tts
from homeassistant.components.assist_pipeline import PipelineEventType
from homeassistant.components.assist_satellite import AssistSatelliteConfiguration, AssistSatelliteEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import RoseApiError
from .const import DOMAIN, satellite_device_info, satellite_subentry_id, scoped_id
from .ports import AUDIO_PINS, audio_pins

LOGGER = logging.getLogger(__name__)
CAPTURE_FRAME = 320
PLAYBACK_FRAME = 960


@dataclass
class VoiceSession:
    generation: int
    id: int
    queue: asyncio.Queue[bytes | None] = field(default_factory=lambda: asyncio.Queue(maxsize=200))
    ended: bool = False
    output: dict | None = None

    async def audio(self):
        while (frame := await self.queue.get()) is not None:
            yield frame


def playback_pcm(data: bytes) -> bytes:
    with wave.open(io.BytesIO(data), "rb") as wav:
        if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (24000, 2, 1):
            raise ValueError("Expected 24 kHz, 16-bit, mono PCM from Assist")
        return wav.readframes(wav.getnframes())


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([RoseSatellite(entry, runtime)], config_subentry_id=satellite_subentry_id(entry))


class RoseSatellite(CoordinatorEntity, AssistSatelliteEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_tts_options = {
        "preferred_format": "wav", "preferred_sample_rate": 24000,
        "preferred_sample_channels": 1, "preferred_sample_bytes": 2,
    }

    def __init__(self, entry, runtime):
        super().__init__(runtime["coordinator"])
        self._entry = entry
        self._client = runtime["client"]
        self._runtime_complete = set(AUDIO_PINS) <= audio_pins(entry).keys()
        self._voice_task: asyncio.Task | None = None
        self._session: VoiceSession | None = None
        self._attr_unique_id = scoped_id(entry, "rose_assist_satellite")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._client.audio_ready and self._client.audio_on and self._runtime_complete

    @callback
    def async_get_configuration(self):
        # Wake words are provisioned in firmware rather than selected by HA.
        return AssistSatelliteConfiguration([], [], 0)

    async def async_set_configuration(self, config):
        if config.active_wake_words:
            raise HomeAssistantError("Rose wake words are configured in firmware")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._client.set_voice_listener(self._voice_event)

    async def async_will_remove_from_hass(self):
        self._client.set_voice_listener(None)
        if self._voice_task:
            self._voice_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._voice_task
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self):
        if self._voice_task and self._session and (
            not self.available or self._session.generation != self._client.voice_generation
        ):
            self._voice_task.cancel()
        super()._handle_coordinator_update()

    @callback
    def _voice_event(self, opcode, session_id, data):
        if not session_id:
            return
        if opcode == 0x73:
            if self._session is not None:
                return
            session = self._session = VoiceSession(self._client.voice_generation, session_id)
            phrase = data.decode("utf-8", errors="replace") or None
            self._voice_task = self._entry.async_create_background_task(
                self.hass, self._run_voice(session, phrase), "rose_assist_session",
            )
            return
        session = self._session
        if not session or session.id != session_id or session.ended:
            return
        if opcode == 0x74 and len(data) != CAPTURE_FRAME:
            return
        if opcode == 0x75:
            session.ended = True
        try:
            session.queue.put_nowait(None if session.ended else data)
        except asyncio.QueueFull:
            LOGGER.warning("Rose capture exceeded its buffer; cancelling session")
            if self._voice_task:
                self._voice_task.cancel()

    @callback
    def on_pipeline_event(self, event):
        if self._session and event.type is PipelineEventType.TTS_END and event.data:
            self._session.output = event.data.get("tts_output")

    async def _get_reply(self, output):
        if media_id := output.get("media_id"):
            _, data = await tts.async_get_media_source_audio(self.hass, media_id)
        elif (token := output.get("token")) and (get_stream := getattr(tts, "async_get_stream", None)):
            stream = get_stream(self.hass, token)
            if stream is None:
                raise ValueError("Assist reply stream is no longer available")
            data = b"".join([chunk async for chunk in stream.async_stream_result()])
        else:
            raise ValueError("Assist did not supply reply audio")
        return await self.hass.async_add_executor_job(playback_pcm, data)

    async def _run_voice(self, session, phrase):
        async def command(opcode, data=b""):
            await self._client.voice_command(session.generation, opcode, session.id, data)

        finished = False
        try:
            async with asyncio.timeout(90):
                await self.async_accept_pipeline_from_satellite(session.audio(), wake_word_phrase=phrase)
                if session.output:
                    await command(0x73)
                    pcm = await self._get_reply(session.output)
                    for offset in range(0, len(pcm), PLAYBACK_FRAME):
                        await command(0x74, pcm[offset:offset + PLAYBACK_FRAME])
                    await command(0x75)
                    finished = True
        except (RoseApiError, HomeAssistantError, TimeoutError, wave.Error, EOFError, ValueError) as exc:
            LOGGER.warning("Rose Assist session failed: %s", exc)
        finally:
            try:
                if not finished and self.available and session.generation == self._client.voice_generation:
                    with suppress(RoseApiError):
                        await command(0x76)
            finally:
                self._session = None
                self._voice_task = None
                self.tts_response_finished()
