"""Listen for wake words in Home Assistant and relay each conversation."""
from __future__ import annotations

import asyncio
from contextlib import aclosing, suppress
import logging

from homeassistant.components import wake_word
from homeassistant.components.assist_pipeline import async_get_pipeline
from homeassistant.components.assist_pipeline.audio_enhancer import MicroVadSpeexEnhancer
from homeassistant.components.assist_satellite import (
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
)
from homeassistant.components.assist_satellite.entity import AssistSatelliteState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import RoseApiError
from .const import CONF_TOKEN, DOMAIN, satellite_device_info, satellite_subentry_id, scoped_id
from .echo_cancellation import EchoCanceller
from .ports import AUDIO_PINS, audio_pins
from .realtime_voice import (
    CONF_ECHO_CANCELLATION,
    CONF_NOISE_SUPPRESSION,
    CONF_VOICE_MODEL,
    FRAME_BYTES,
    VoiceStreamError,
    async_voice_session,
)

LOGGER = logging.getLogger(__name__)


class MicrophoneFrames(asyncio.Queue[tuple[bytes, int]]):
    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.get()


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([RoseSatellite(entry, runtime)], config_subentry_id=satellite_subentry_id(entry))


class RoseSatellite(CoordinatorEntity, AssistSatelliteEntity):
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry, runtime):
        super().__init__(runtime["coordinator"])
        self._entry = entry
        self._client = runtime["client"]
        self._configured = set(AUDIO_PINS) <= audio_pins(entry).keys()
        self._task: asyncio.Task | None = None
        self._removing = False
        self._generation = None
        self._model_id = entry.options.get(CONF_VOICE_MODEL)
        self._noise_suppression = entry.options.get(CONF_NOISE_SUPPRESSION, False)
        self._echo_cancellation = entry.options.get(CONF_ECHO_CANCELLATION, False)
        self._attr_unique_id = scoped_id(entry, "rose_assist_satellite")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._configured and self._client.audio_ready and self._client.audio_on

    @callback
    def async_get_configuration(self):
        return AssistSatelliteConfiguration([], [], 0)

    async def async_set_configuration(self, config):
        if config.active_wake_words:
            raise HomeAssistantError("Configure the streaming wake word in the preferred Assist pipeline")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._update_worker()

    async def async_will_remove_from_hass(self):
        self._removing = True
        if self._task:
            if not self._task.cancelling():
                self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self):
        self._update_worker()
        super()._handle_coordinator_update()

    @callback
    def _update_worker(self):
        wanted = not self._removing and self._configured and self._client.audio_ready and self._client.audio_requested
        generation = self._client.voice_generation
        if self._task:
            if not wanted or self._generation != generation:
                if not self._task.cancelling():
                    self._task.cancel()
            return
        if wanted:
            self._generation = generation
            self._task = self._entry.async_create_background_task(self.hass, self._listen(), "rose_satellite_audio")
            self._task.add_done_callback(self._worker_done)

    @callback
    def _worker_done(self, task):
        if self._task is task:
            self._task = None
            if task.cancelled():
                self._update_worker()

    async def _listen(self):
        last_error = None
        while True:
            try:
                async with self._client.live_audio(self._entry.data[CONF_TOKEN]) as (reader, writer):
                    self.coordinator.async_update_listeners()
                    enhancer = MicroVadSpeexEnhancer(0, 2, False) if self._noise_suppression else None
                    echo = EchoCanceller() if self._echo_cancellation else None
                    await self._stream(reader, writer, enhancer, echo)
            except (RoseApiError, HomeAssistantError, VoiceStreamError, OSError, EOFError, TimeoutError, ValueError) as exc:
                error = str(exc) or type(exc).__name__
                if error != last_error:
                    LOGGER.warning("Rose satellite %s: %s", self.entity_id, error)
                    last_error = error
            finally:
                self.tts_response_finished()
                self.coordinator.async_update_listeners()
            await asyncio.sleep(3)

    async def _stream(self, reader, writer, enhancer, echo):
        frames = MicrophoneFrames(maxsize=200)

        async def capture():
            timestamp = 0
            while True:
                async with asyncio.timeout(3):
                    frame = await reader.readexactly(FRAME_BYTES)
                if echo is not None:
                    frame = echo.process_capture(frame)
                if enhancer is not None:
                    frame = enhancer.enhance_chunk(frame, timestamp).audio
                # Keep draining the board while the model connects or finishes a session.
                if frames.full():
                    frames.get_nowait()
                frames.put_nowait((frame, timestamp))
                timestamp += 10

        on_playback = echo.record_playback if echo is not None else None
        tasks = (asyncio.create_task(capture()), asyncio.create_task(self._detect_and_relay(frames, writer, on_playback)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _detect_and_relay(self, microphone, writer, on_playback):
        last_error = None
        while True:
            pipeline = async_get_pipeline(self.hass)
            detector = None
            if pipeline.wake_word_entity:
                detector = wake_word.async_get_wake_word_detection_entity(self.hass, pipeline.wake_word_entity)
            if detector is None or not detector.available:
                error = ("The preferred Assist pipeline's wake word provider is unavailable"
                         if pipeline.wake_word_entity else "Set a streaming wake word in the preferred Assist pipeline")
                if error != last_error:
                    LOGGER.warning("Rose satellite %s: %s", self.entity_id, error)
                    last_error = error
                await asyncio.sleep(3)
                continue
            last_error = None
            while not microphone.empty():
                microphone.get_nowait()
            result = await detector.async_process_audio_stream(microphone, pipeline.wake_word_id)
            if result is None:
                raise VoiceStreamError("The wake word provider stopped listening")
            if not self._model_id:
                LOGGER.warning("Rose satellite %s detected a wake word without a configured Realtime Voice model", self.entity_id)
                continue

            async def command_audio():
                for frame, _ in result.queued_audio or ():
                    yield frame
                async for frame, _ in microphone:
                    yield frame

            self._set_state(AssistSatelliteState.LISTENING)
            try:
                async with aclosing(command_audio()) as command:
                    await async_voice_session(self.hass, self._model_id, command, writer, on_playback=on_playback)
            except VoiceStreamError as exc:
                LOGGER.warning("Rose satellite %s conversation failed: %s", self.entity_id, exc)
                await asyncio.sleep(1)
            finally:
                self.tts_response_finished()
