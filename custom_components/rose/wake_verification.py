"""Verify a candidate using a bounded slice of satellite PCM."""

import asyncio
from collections import deque
from contextlib import aclosing

from homeassistant.components.assist_pipeline.audio_enhancer import MicroVadSpeexEnhancer

try:
    from homeassistant.components import voice_support
except ImportError:
    voice_support = None  # Home Assistant before 2026.12.

from .rose_assistant import FRAME_BYTES, VoiceStreamError

FRAME_MS = 10
REFERENCE_FRAMES = 200
FOLLOWUP_FRAMES = 40
SILENCE = bytes(FRAME_BYTES)


async def async_detect_wake_word(provider, word_id, microphone, stop):
    gate = WakeAudio()
    vad = MicroVadSpeexEnhancer(0, 0, True)

    async def wake_audio():
        while not stop.is_set():
            try:
                frame = await asyncio.wait_for(anext(microphone), 0.2)
            except TimeoutError:
                continue
            except StopAsyncIteration:
                return
            if stop.is_set():
                return
            if not provider.available:
                raise VoiceStreamError("The preferred Assist pipeline's wake word provider is unavailable")
            pcm, timestamp = frame
            probability = vad.enhance_chunk(pcm, timestamp).speech_probability
            for candidate_frame in gate.feed(frame, probability):
                gate.sent(candidate_frame[1])
                yield candidate_frame

    async with aclosing(wake_audio()) as audio:
        result = await provider.async_process_audio_stream(audio, word_id)
    return result, gate


class WakeAudio:
    def __init__(self):
        self.history = deque(maxlen=REFERENCE_FRAMES)
        self._pending = deque(maxlen=40)
        self._active_until = -1
        self._sent_frames = 0
        self._sent_timestamps = deque(maxlen=REFERENCE_FRAMES)

    def sent(self, timestamp):
        self._sent_timestamps.append(timestamp)
        self._sent_frames += 1

    def detection_end(self, timestamp):
        if timestamp is not None and timestamp >= 0:
            index = timestamp // FRAME_MS - self._sent_frames + len(self._sent_timestamps)
            if 0 <= index < len(self._sent_timestamps):
                return self._sent_timestamps[index] + FRAME_MS
        return self.history[-1][1] + FRAME_MS if self.history else 0

    def feed(self, frame, speech_probability):
        _, timestamp = frame
        self.history.append(frame)
        self._pending.append(frame)
        if speech_probability is not None and speech_probability >= 0.5:
            self._active_until = timestamp + 700
        if timestamp > self._active_until:
            # Wyoming may wait for one more frame before returning a pending detection.
            return ((SILENCE, timestamp),) if timestamp % 160 == 0 else ()
        frames = tuple(self._pending)
        self._pending.clear()
        return frames


def wake_verification_available(hass, result):
    phrase = result.wake_word_phrase
    return voice_support is not None and bool(phrase) and voice_support.async_verifies_wake_word(hass, phrase)


async def async_verify_wake_word(hass, satellite_id, result, history, microphone, *, detection_end=None):
    """Return command pre-roll after verification, or None for an unconfirmed wake."""
    if not history or not wake_verification_available(hass, result):
        return None

    wake_ms = len(history) * FRAME_MS
    if detection_end is not None:
        wake_ms = min(wake_ms, max(0, detection_end - history[0][1]))
        if not wake_ms:
            return None
    last_timestamp = history[-1][1]
    frames = [pcm for pcm, _ in history]
    followup = [(pcm, timestamp) for pcm, timestamp in result.queued_audio or () if timestamp > last_timestamp]
    try:
        async with asyncio.timeout(0.8):
            while wake_ms + FOLLOWUP_FRAMES * FRAME_MS > (len(frames) + len(followup)) * FRAME_MS:
                followup.append(await anext(microphone))
    except (TimeoutError, StopAsyncIteration):
        return None
    frames.extend(pcm for pcm, _ in followup)

    async def verification_audio():
        for pcm in frames:
            yield pcm

    request = voice_support.AudioRunRequest(
        satellite_id=satellite_id, wake_word_phrase=result.wake_word_phrase, wake_word_audio_ms=wake_ms,
    )
    run = await voice_support.async_start_run(hass, request, verification_audio())
    if run is None:
        return None
    try:
        verdict = await run.async_wake_word()
    finally:
        await run.async_close()

    if not isinstance(verdict, voice_support.WakeWordAccepted):
        return None
    if not 0 <= verdict.wake_word_audio_ms <= len(frames) * FRAME_MS:
        return None
    offset = verdict.wake_word_audio_ms * (FRAME_BYTES // FRAME_MS)
    return b"".join(frames)[offset:]
