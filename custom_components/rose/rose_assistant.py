"""Client for the local Rose Assistant integration."""
from __future__ import annotations

import asyncio
import audioop
import json
import logging
from collections.abc import Callable

from aiohttp import ClientConnectionError, ClientError, WSMsgType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from yarl import URL

PCM_RATE = 16000
FRAME_BYTES = 320
FRAME_SECONDS = 0.01
PLAYBACK_LEAD_SECONDS = 0.03
CONF_VOICE_MODEL = "voice_model"
CONF_NOISE_SUPPRESSION = "voice_noise_suppression"
CONF_ECHO_CANCELLATION = "voice_echo_cancellation"
LOGGER = logging.getLogger(__name__)
API_PATH = "/api/rose_assistant"


class VoiceStreamError(RuntimeError):
    """Rose Assistant is unavailable or rejected the session."""


def _base_url(hass) -> URL:
    try:
        return URL(get_url(hass, allow_external=False, allow_cloud=False))
    except NoURLAvailableError as exc:
        raise VoiceStreamError("Configure a Home Assistant internal URL for Rose Assistant") from exc


async def async_voice_models(hass):
    try:
        async with asyncio.timeout(5):
            async with async_get_clientsession(hass).get(
                _base_url(hass).with_path(f"{API_PATH}/status"), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise VoiceStreamError(f"Rose Assistant model discovery returned HTTP {response.status}")
                status = await response.json()
                return {model["id"]: model["title"] for model in status["models"]}
    except (ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError) as exc:
        raise VoiceStreamError("Could not discover Rose Assistant models") from exc


def _event(message):
    if message.type != WSMsgType.TEXT:
        raise VoiceStreamError(f"Expected a Rose Assistant event, received {message.type.name}")
    try:
        event = json.loads(message.data)
    except ValueError as exc:
        raise VoiceStreamError("Invalid Rose Assistant event JSON") from exc
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise VoiceStreamError("Invalid Rose Assistant event")
    if event["type"] == "error":
        raise VoiceStreamError(f"Rose Assistant error: {event.get('code', 'unknown')}")
    return event


class SpeakerStream:
    """Resample and pace model audio to the Rose board's 10 ms frames."""

    def __init__(self, output_rate):
        self._rate = output_rate
        self._state = None
        self._partial = bytearray()
        self._frames: asyncio.Queue[bytes | str | None] = asyncio.Queue(maxsize=3000)
        self._drained = asyncio.Event()

    def push(self, pcm):
        if len(pcm) % 2:
            raise VoiceStreamError("Rose Assistant sent incomplete PCM samples")
        pcm, self._state = audioop.ratecv(pcm, 2, 1, self._rate, PCM_RATE, self._state)
        self._partial.extend(pcm)
        end = len(self._partial) // FRAME_BYTES * FRAME_BYTES
        for offset in range(0, end, FRAME_BYTES):
            self._enqueue(bytes(self._partial[offset:offset + FRAME_BYTES]))
        del self._partial[:end]

    def _enqueue(self, frame):
        try:
            self._frames.put_nowait(frame)
        except asyncio.QueueFull as exc:
            raise VoiceStreamError("Rose Assistant speaker buffer is full") from exc

    def flush(self):
        if self._partial:
            self._enqueue(bytes(self._partial).ljust(FRAME_BYTES, b"\0"))
            self._partial.clear()

    def clear(self):
        self._state = None
        self._partial.clear()
        while not self._frames.empty():
            self._frames.get_nowait()

    def mark_response_end(self, response_id):
        self.flush()
        self._enqueue(response_id)

    async def finish(self):
        self.flush()
        self._enqueue(None)
        await self._drained.wait()

    async def play(self, writer, on_playback: Callable[[bytes], None] | None = None, *, queued_only=False,
                   on_response_played=None):
        clock = asyncio.get_running_loop().time
        next_frame = clock() - PLAYBACK_LEAD_SECONDS
        while not queued_only or not self._frames.empty():
            frame = await self._frames.get()
            if frame is None:
                break
            if isinstance(frame, str):
                # The board has no playback ACK. Allow its I2S DMA to drain.
                await asyncio.sleep(0.1)
                await on_response_played(frame)
                continue
            now = clock()
            # Keep a short lead for jitter without sending an unbounded catch-up burst.
            next_frame = max(next_frame, now - PLAYBACK_LEAD_SECONDS)
            if next_frame > now:
                await asyncio.sleep(next_frame - now)
            writer.write(frame)
            if on_playback is not None:
                on_playback(frame)
            await asyncio.wait_for(writer.drain(), 2)
            next_frame += FRAME_SECONDS
        # Allow the board time to drain its I2S DMA after the last paced frame.
        await asyncio.sleep(0.1)
        self._drained.set()


async def async_voice_session(hass, model_id, microphone, writer, *, on_playback=None, debug=None):
    url = _base_url(hass).with_path(f"{API_PATH}/ws")
    try:
        async with asyncio.timeout(1830):
            async with async_get_clientsession(hass).ws_connect(url, heartbeat=20) as ws:
                await ws.send_json({
                    "type": "start", "model_id": model_id, "input_rate": PCM_RATE,
                    "format": "pcm_s16le", "mode": "auto", "playback_ack": True,
                })
                ready = _event(await ws.receive(timeout=30))
                rate = ready.get("output_rate")
                if (ready["type"] != "ready" or ready.get("format") != "pcm_s16le"
                        or type(rate) is not int or not 8000 <= rate <= 96000):
                    raise VoiceStreamError("Invalid Rose Assistant ready event")
                if debug is not None:
                    debug.rates["output"] = rate
                await _relay(ws, microphone, SpeakerStream(rate), writer, on_playback, debug)
    except (ClientError, OSError, TimeoutError) as exc:
        raise VoiceStreamError(f"Rose Assistant connection failed: {exc!s}") from exc


async def _relay(ws, microphone, speaker, writer, on_playback, debug):
    async def upload():
        async for frame in microphone:
            try:
                await ws.send_bytes(frame)
            except (ClientConnectionError, ConnectionResetError):
                await ws.close()
                return
            if debug is not None:
                debug.recording("input", frame)

    upload_task = asyncio.create_task(upload())

    async def download():
        async for message in ws:
            if message.type == WSMsgType.ERROR:
                LOGGER.debug("Rose Assistant connection ended: %s", ws.exception())
                return
            if message.type == WSMsgType.BINARY:
                speaker.push(message.data)
                if debug is not None:
                    debug.recording("output", message.data)
                continue
            event = _event(message)
            if debug is not None:
                debug.event(event)
            if event["type"] == "clear_audio":
                speaker.clear()
            elif event["type"] == "turn_done":
                if event.get("playback_ack") and isinstance(event.get("response_id"), str):
                    speaker.mark_response_end(event["response_id"])
                else:
                    speaker.flush()
            elif event["type"] == "session_idle":
                return
            elif event["type"] == "session_ending":
                upload_task.cancel()
            elif event["type"] == "session_ended":
                upload_task.cancel()
                await speaker.finish()
                await ws.send_json({"type": "playback_finished"})
                return

    async def response_played(response_id):
        await ws.send_json({"type": "playback_finished", "response_id": response_id})

    download_task = asyncio.create_task(download())
    playback_task = asyncio.create_task(speaker.play(writer, on_playback, on_response_played=response_played))
    tasks = (upload_task, download_task, playback_task)
    try:
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if not task.cancelled():
                    task.result()
            if download_task in done:
                return
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
