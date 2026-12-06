"""Listen for wake words in Home Assistant and relay each conversation."""
from __future__ import annotations

import asyncio
import audioop
from contextlib import aclosing, suppress
import logging
from math import log10, sin, tau
from struct import pack
from time import time

from homeassistant.components import wake_word
from homeassistant.components.assist_pipeline import PipelineEvent, async_get_pipeline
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
from .rose_assistant import (
    CONF_ECHO_CANCELLATION,
    CONF_NOISE_SUPPRESSION,
    CONF_VOICE_MODEL,
    FRAME_BYTES,
    PCM_RATE,
    SpeakerStream,
    VoiceStreamError,
    async_voice_session,
)
from .wake_verification import async_detect_wake_word, async_verify_wake_word, wake_verification_available
from .voice_debug import VoiceDebugSession

LOGGER = logging.getLogger(__name__)
MICROPHONE_TEST_SECONDS = 10
WAKE_RETRY_SECONDS = 5
WAKE_FAILURE_RETRY_SECONDS = 30
WAKE_WORD_ID = "hey_jarvis"


class MicrophoneFrames(asyncio.Queue[tuple[bytes, int]]):
    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.get()


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    satellite = runtime["satellite"] = RoseSatellite(entry, runtime)
    async_add_entities([satellite], config_subentry_id=satellite_subentry_id(entry))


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
        self._speaker_test = asyncio.Lock()
        self._live_speaker = None
        self._playback_capture: tuple[bytearray, bytearray] | None = None
        self._runtime = runtime
        self._manual_conversation = False
        self._manual_requested = asyncio.Event()
        self._conversation_task: asyncio.Task | None = None
        self._opening_audio = False
        self._work_requested = asyncio.Event()
        self._wake_retry_at = 0.0
        self._mic_deadline = 0.0
        self._mic_next_update = 0.0
        self._mic_test_timer = None
        self._mic_recording = bytearray()
        self._model_id = entry.options.get(CONF_VOICE_MODEL)
        self._noise_suppression = entry.options.get(CONF_NOISE_SUPPRESSION, False)
        self._echo_cancellation = entry.options.get(CONF_ECHO_CANCELLATION, False)
        self._attr_unique_id = scoped_id(entry, "rose_assist_satellite")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._configured and self._client.audio_ready and self._client.audio_requested

    @callback
    def async_get_configuration(self):
        return AssistSatelliteConfiguration([], [], 0)

    async def async_set_configuration(self, config):
        if config.active_wake_words:
            raise HomeAssistantError("Rose uses the fixed wake word Hey Jarvis")

    @callback
    def on_pipeline_event(self, event: PipelineEvent) -> None:
        """Rose manages conversation state through its Rose Assistant session."""

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._update_worker()

    async def async_will_remove_from_hass(self):
        self._removing = True
        self._end_microphone_test(notify=False)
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

    @property
    def _stopping(self) -> bool:
        """True once the entity is unloaded or Home Assistant is shutting down."""
        hass = getattr(self, "hass", None)
        return getattr(self, "_removing", False) or not getattr(hass, "is_running", True)

    @callback
    def _update_worker(self):
        wanted = (not self._stopping and self._configured
                  and self._client.audio_ready and self._client.audio_requested)
        generation = self._client.voice_generation
        if self._task:
            if not wanted or self._generation != generation:
                self._manual_conversation = False
                self._manual_requested.clear()
                self._end_microphone_test(notify=False)
                if not self._task.cancelling():
                    self._task.cancel()
            return
        if wanted:
            self._generation = generation
            self._task = self._entry.async_create_background_task(self.hass, self._listen(), "rose_satellite_audio")
            self._task.add_done_callback(self._worker_done)

    @callback
    def _worker_done(self, task):
        if self._task is not task:
            return
        self._task = None
        if not task.cancelled() and (exception := task.exception()) is not None:
            LOGGER.warning("Rose satellite %s audio worker failed: %s", self.entity_id, exception)
        if task.cancelled() and not self._stopping:
            self._update_worker()

    def _wake_detector(self):
        pipeline = async_get_pipeline(self.hass)
        entity_id = pipeline.wake_word_entity or wake_word.async_default_entity(self.hass)
        if entity_id is None:
            return None
        detector = wake_word.async_get_wake_word_detection_entity(self.hass, entity_id)
        return (detector, WAKE_WORD_ID) if detector is not None and detector.available else None

    def _available_detector(self):
        if asyncio.get_running_loop().time() < self._wake_retry_at:
            return None
        try:
            return self._wake_detector()
        except HomeAssistantError as exc:
            LOGGER.debug("Rose satellite %s cannot load the wake word configuration: %s", self.entity_id, exc)
            return None

    async def _listen(self):
        last_error = None
        while not self._stopping:
            self._work_requested.clear()
            detector = self._available_detector()
            manual = self._manual_conversation
            if self._speaker_test.locked() or not (detector or manual or self._mic_deadline):
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._work_requested.wait(), WAKE_RETRY_SECONDS)
                continue
            try:
                self._opening_audio = True
                async with self._client.live_audio(self._entry.data[CONF_TOKEN]) as (reader, writer):
                    enhancer = MicroVadSpeexEnhancer(0, 2, False) if self._noise_suppression else None
                    echo = EchoCanceller() if self._echo_cancellation else None
                    on_playback = echo.record_playback if echo is not None else None
                    self._live_speaker = (writer, on_playback)
                    self._opening_audio = False
                    self.coordinator.async_update_listeners()
                    await self._stream(reader, writer, enhancer, echo, on_playback, detector)
            except (RoseApiError, HomeAssistantError, VoiceStreamError, RuntimeError, OSError, EOFError,
                    TimeoutError, ValueError) as exc:
                if manual and self._manual_conversation:
                    self._manual_conversation = False
                    self._manual_requested.clear()
                error = str(exc) or type(exc).__name__
                if error != last_error:
                    LOGGER.warning("Rose satellite %s: %s", self.entity_id, error)
                    last_error = error
            finally:
                self._opening_audio = False
                self._live_speaker = None
                self.tts_response_finished()
                self.coordinator.async_update_listeners()
            if not self._manual_conversation or manual:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._work_requested.wait(), WAKE_RETRY_SECONDS)

    async def async_test_speaker(self):
        self._require_audio_enabled()
        if self.state != AssistSatelliteState.IDLE or self._speaker_test.locked():
            raise HomeAssistantError("The ESP32 speaker is busy")
        if self._opening_audio or self._manual_conversation:
            raise HomeAssistantError("The ESP32 audio stream is starting")
        async with self._speaker_test:
            try:
                if self._live_speaker is not None:
                    await self._play_test_tone(*self._live_speaker)
                else:
                    await self._client.play_audio_test_once()
                    # The firmware acknowledges before its 200 ms tone has finished.
                    await asyncio.sleep(0.3)
            except (OSError, RuntimeError, TimeoutError) as exc:
                raise HomeAssistantError(f"ESP32 speaker test failed: {exc}") from exc
            finally:
                self._work_requested.set()

    @staticmethod
    async def _play_test_tone(writer, on_playback):
        speaker = SpeakerStream(PCM_RATE)
        samples = PCM_RATE // 5
        speaker.push(pack(f"<{samples}h", *(
            int(5000 * sin(tau * 1000 * i / PCM_RATE) * min(1, i / 160, (samples - 1 - i) / 160))
            for i in range(samples)
        )))
        await speaker.play(writer, on_playback, queued_only=True)

    async def async_play_debug_audio(self, pcm: bytes, rate: int) -> None:
        self._require_audio_enabled()
        if (self.state != AssistSatelliteState.IDLE or self._speaker_test.locked()
                or self._opening_audio or self._manual_conversation):
            raise HomeAssistantError("The ESP32 audio stream is busy")
        speaker = SpeakerStream(rate)
        speaker.push(pcm)
        speaker.flush()
        generation = self._client.voice_generation

        def check_playback(_frame):
            if self._removing or generation != self._client.voice_generation:
                raise HomeAssistantError("ESP32 audio connection changed")
            self._require_audio_enabled()

        async with self._speaker_test:
            capture = self._playback_capture = (bytearray(), bytearray())
            try:
                if self._live_speaker is not None:
                    writer, reference = self._live_speaker

                    def on_playback(frame):
                        check_playback(frame)
                        if reference is not None:
                            reference(frame)

                    await speaker.play(writer, on_playback, queued_only=True)
                else:
                    async with self._client.live_audio(self._entry.data[CONF_TOKEN]) as (reader, writer):
                        echo = EchoCanceller() if self._echo_cancellation else None
                        enhancer = MicroVadSpeexEnhancer(0, 2, False) if self._noise_suppression else None

                        async def drain_capture():
                            timestamp = 0
                            while True:
                                async with asyncio.timeout(3):
                                    frame = await reader.readexactly(FRAME_BYTES)
                                self._process_capture(frame, timestamp, enhancer, echo)
                                timestamp += 10

                        def on_playback(frame):
                            check_playback(frame)
                            if echo is not None:
                                echo.record_playback(frame)

                        drain = asyncio.create_task(drain_capture())
                        playback = asyncio.create_task(speaker.play(writer, on_playback, queued_only=True))
                        try:
                            done, _ = await asyncio.wait((drain, playback), return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                task.result()
                        finally:
                            drain.cancel()
                            playback.cancel()
                            await asyncio.gather(drain, playback, return_exceptions=True)
            finally:
                if self._playback_capture is capture:
                    self._playback_capture = None
                    if capture[0]:
                        self._runtime["playback_recording"] = tuple(bytes(track) for track in capture)
                self._work_requested.set()

    async def async_test_microphone(self):
        self._require_audio_enabled()
        if self._mic_deadline:
            raise HomeAssistantError("The microphone test is already running")
        if self._manual_conversation or self.state != AssistSatelliteState.IDLE:
            raise HomeAssistantError("Finish the current voice conversation before testing the microphone")
        loop = asyncio.get_running_loop()
        self._mic_deadline = loop.time() + MICROPHONE_TEST_SECONDS
        self._mic_next_update = 0
        self._mic_recording.clear()
        self._runtime["microphone_test"] = {
            "wake_status": "listening" if self._available_detector() else "engine_unavailable",
        }
        self._mic_test_timer = loop.call_later(MICROPHONE_TEST_SECONDS, self._end_microphone_test)
        self.coordinator.async_update_listeners()
        self._work_requested.set()

    @callback
    def async_clear_voice_debug(self):
        self._playback_capture = None
        self._mic_recording.clear()
        self._end_microphone_test(notify=False)
        for key in ("microphone_test", "microphone_recording", "voice_wake", "playback_recording"):
            self._runtime.pop(key, None)
        if (debug := self._runtime.pop("voice_debug", None)) is not None:
            debug.discard()
        self.coordinator.async_update_listeners()

    def _end_microphone_test(self, *, notify=True):
        if self._mic_test_timer is None:
            return
        self._mic_test_timer.cancel()
        self._mic_test_timer = None
        self._mic_deadline = 0
        test = self._runtime["microphone_test"]
        if self._mic_recording:
            self._runtime["microphone_recording"] = bytes(self._mic_recording)
            self._mic_recording.clear()
        received_audio = "level" in test
        test.pop("level", None)
        if test["wake_status"] == "engine_unavailable":
            test["wake_status"] = "idle" if received_audio else "no_audio"
        elif not received_audio:
            test["wake_status"] = "no_audio"
        elif test["wake_status"] == "listening":
            test["wake_status"] = "no_detection"
        if notify:
            self.coordinator.async_update_listeners()
        self._work_requested.set()

    def _update_microphone_test(self, frame):
        now = asyncio.get_running_loop().time()
        if not self._mic_deadline or now >= self._mic_deadline:
            return
        if len(self._mic_recording) < MICROPHONE_TEST_SECONDS * PCM_RATE * 2:
            self._mic_recording.extend(frame)
        if now < self._mic_next_update:
            return
        peak = audioop.rms(frame, 2)
        self._runtime["microphone_test"]["level"] = round(20 * log10(peak / 32768), 1) if peak else -90.3
        self._mic_next_update = now + 0.2
        self.coordinator.async_update_listeners()

    def _require_audio_enabled(self):
        if not self._client.audio_requested or not self._client.audio_ready:
            raise HomeAssistantError("Turn on Audio and connect the ESP32 first")

    async def async_start_manual_conversation(self):
        self._require_audio_enabled()
        if not self._model_id:
            raise HomeAssistantError("Select a Rose Assistant model in the Rose options")
        self._update_worker()
        if self._manual_conversation or self.state != AssistSatelliteState.IDLE or self._speaker_test.locked():
            raise HomeAssistantError("The ESP32 audio stream is busy")
        self._manual_conversation = True
        self._manual_requested.set()
        self._end_microphone_test()
        self._work_requested.set()

    @property
    def conversation_pending_or_active(self) -> bool:
        return self._manual_conversation or self._conversation_task is not None

    @property
    def echo_cancellation_enabled(self) -> bool:
        return self._echo_cancellation

    @property
    def noise_suppression_enabled(self) -> bool:
        return self._noise_suppression

    @property
    def audio_processing_busy(self) -> bool:
        return self.conversation_pending_or_active or self._speaker_test.locked() or bool(self._mic_deadline)

    def _process_capture(self, frame, timestamp, enhancer, echo):
        processed = echo.process_capture(frame) if echo is not None else frame
        if enhancer is not None:
            processed = enhancer.enhance_chunk(processed, timestamp).audio
        if (capture := self._playback_capture) is not None and len(capture[0]) < 21 * PCM_RATE * 2:
            capture[0].extend(frame)
            capture[1].extend(processed)
        return processed

    async def async_stop_conversation(self) -> None:
        self._manual_conversation = False
        self._manual_requested.clear()
        task = self._conversation_task
        if task is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)

    async def _stream(self, reader, writer, enhancer, echo, on_playback, detector):
        frames = MicrophoneFrames(maxsize=500)

        async def capture():
            timestamp = 0
            while True:
                async with asyncio.timeout(3):
                    frame = await reader.readexactly(FRAME_BYTES)
                self._update_microphone_test(frame)
                frame = self._process_capture(frame, timestamp, enhancer, echo)
                # Keep draining the board while the model connects or finishes a session.
                if frames.full():
                    frames.get_nowait()
                frames.put_nowait((frame, timestamp))
                timestamp += 10

        tasks = (
            asyncio.create_task(capture()),
            asyncio.create_task(self._detect_and_relay(frames, writer, on_playback, detector)),
        )
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _detect_and_relay(self, microphone, writer, on_playback, detector):
        async def detect(provider, word_id, stop):
            result, gate = await async_detect_wake_word(provider, word_id, microphone, stop)
            if result is None:
                raise VoiceStreamError("The wake word provider stopped listening")
            wake = {"phrase": result.wake_word_phrase or result.wake_word_id, "status": "detected", "timestamp": time()}
            self._runtime["voice_wake"] = wake
            if self._mic_deadline or self._speaker_test.locked() or self._manual_conversation:
                return result, None
            try:
                detection_end = gate.detection_end(result.timestamp)
                if not wake_verification_available(self.hass, result):
                    history_end = gate.history[-1][1] if gate.history else -1
                    command = b"".join(
                        pcm for pcm, timestamp in gate.history if timestamp >= detection_end
                    ) + b"".join(
                        pcm for pcm, timestamp in result.queued_audio or ()
                        if timestamp >= detection_end and timestamp > history_end
                    )
                    return result, command
                command = await async_verify_wake_word(
                    self.hass, self.entity_id, result, gate.history, microphone,
                    detection_end=detection_end,
                )
            except (HomeAssistantError, OSError, TimeoutError, VoiceStreamError) as exc:
                LOGGER.warning("Rose satellite %s wake verification failed: %s", self.entity_id, exc)
                command = None
            wake["status"] = "confirmed" if command is not None else "unconfirmed"
            return result, command

        while True:
            if self._manual_conversation:
                self._manual_conversation = False
                self._manual_requested.clear()
                while not microphone.empty():
                    microphone.get_nowait()
                try:
                    await self._conversation(microphone, writer, on_playback)
                except VoiceStreamError as exc:
                    LOGGER.warning("Rose satellite %s conversation failed: %s", self.entity_id, exc)
                detector = self._available_detector()
            if detector is None and not self._mic_deadline:
                return
            while not microphone.empty():
                microphone.get_nowait()
            if detector is None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._manual_requested.wait(), max(0, self._mic_deadline - asyncio.get_running_loop().time()))
                continue
            stop_detection = asyncio.Event()
            wake_task = asyncio.create_task(detect(*detector, stop_detection))
            manual_task = asyncio.create_task(self._manual_requested.wait())
            try:
                await asyncio.wait((wake_task, manual_task), return_when=asyncio.FIRST_COMPLETED)
                if self._manual_conversation:
                    continue
                result, command = wake_task.result()
            except (HomeAssistantError, OSError, TimeoutError, VoiceStreamError) as exc:
                self._wake_retry_at = asyncio.get_running_loop().time() + WAKE_FAILURE_RETRY_SECONDS
                if not self._mic_deadline:
                    raise
                self._runtime["microphone_test"]["wake_status"] = "engine_unavailable"
                self.coordinator.async_update_listeners()
                LOGGER.debug("Wake word test stopped for %s: %s", self.entity_id, exc)
                detector = None
                continue
            finally:
                # Wyoming can await its in-flight audio read during cancellation.
                stop_detection.set()
                wake_task.cancel()
                manual_task.cancel()
                await asyncio.gather(wake_task, manual_task, return_exceptions=True)
            if self._manual_conversation:
                continue
            if self._mic_deadline:
                test = self._runtime["microphone_test"]
                test["wake_status"] = "detected"
                test["wake_word"] = result.wake_word_phrase or result.wake_word_id
                test["wake_count"] = test.get("wake_count", 0) + 1
                self.coordinator.async_update_listeners()
                continue
            if self._speaker_test.locked():
                continue
            if command is None:
                LOGGER.debug("Rose satellite %s wake candidate was not confirmed by Voice Support", self.entity_id)
                continue
            if not self._model_id:
                LOGGER.warning("Rose satellite %s detected a wake word without a configured Rose Assistant model", self.entity_id)
                continue

            try:
                await self._conversation(microphone, writer, on_playback, command)
            except VoiceStreamError as exc:
                LOGGER.warning("Rose satellite %s conversation failed: %s", self.entity_id, exc)
                await asyncio.sleep(1)
            detector = self._available_detector()

    async def _conversation(self, microphone, writer, on_playback, queued=b""):
        async def command_audio():
            for offset in range(0, len(queued), FRAME_BYTES):
                yield queued[offset:offset + FRAME_BYTES]
            async for frame, _ in microphone:
                yield frame

        self._set_state(AssistSatelliteState.LISTENING)
        debug = self._runtime["voice_debug"] = VoiceDebugSession(PCM_RATE)
        try:
            async with aclosing(command_audio()) as command:
                task = self._conversation_task = asyncio.create_task(async_voice_session(
                    self.hass, self._model_id, command, writer, on_playback=on_playback, debug=debug,
                ))
                # Stopping the model session must let the audio worker return to wake detection.
                await asyncio.gather(task, return_exceptions=True)
                if not task.cancelled():
                    task.result()
        finally:
            self._conversation_task = None
            debug.active = False
            self.tts_response_finished()
