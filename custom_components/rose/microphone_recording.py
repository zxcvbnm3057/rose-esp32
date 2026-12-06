"""Authenticated access to the latest microphone test for each board."""

import asyncio
import io
import wave
import audioop
from time import time

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.const import KEY_HASS, KEY_HASS_USER
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .client import RoseApiError
from .rose_assistant import CONF_ECHO_CANCELLATION, CONF_NOISE_SUPPRESSION, FRAME_BYTES, PCM_RATE, VoiceStreamError
from .wake_verification import FRAME_MS, WakeVerificationError, async_detect_wake_word, async_verify_wake_word

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_PLAYBACK_SECONDS = 20
BROWSER_CAPTURE_BYTES = 5 * PCM_RATE * 2


class MicrophoneRecordingView(HomeAssistantView):
    url = "/api/rose/microphone_recordings"
    extra_urls = [f"{url}/{{entry_id}}", f"{url}/{{entry_id}}/{{track}}"]
    name = "api:rose:microphone_recordings"
    requires_auth = True

    async def delete(self, request, entry_id=None, track=None):
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        if entry_id is not None or track is not None:
            raise web.HTTPMethodNotAllowed("DELETE", ("GET",))
        for runtime in request.app[KEY_HASS].data.get(DOMAIN, {}).values():
            if (satellite := runtime.get("satellite")) is not None:
                satellite.async_clear_voice_debug()
        return web.Response(status=204)

    async def get(self, request, entry_id=None, track=None):
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        entries = request.app[KEY_HASS].data.get(DOMAIN, {})
        if entry_id is None:
            return self.json([
                {"id": key, "title": runtime["entry"].title}
                for key, runtime in entries.items() if "satellite" in runtime
            ], headers={"Cache-Control": "no-store"})

        runtime = entries.get(entry_id, {})
        debug = runtime.get("voice_debug")
        rate = PCM_RATE
        if track == "status" and "satellite" in runtime:
            client = runtime["client"]
            satellite = runtime["satellite"]
            return self.json({
                "title": runtime["entry"].title, "wake": runtime.get("voice_wake"),
                "wake_test": runtime.get("microphone_test", {}),
                "microphone": bool(runtime.get("microphone_recording")),
                "session": debug.snapshot() if debug else None,
                "audio_ready": client.audio_ready and client.audio_requested,
                "duplex": client.uses_live_audio,
                "conversation_pending_or_active": satellite.conversation_pending_or_active,
                "echo_cancellation": satellite.echo_cancellation_enabled,
                "noise_suppression": satellite.noise_suppression_enabled,
                "audio_processing_busy": satellite.audio_processing_busy,
                "playback_recording": bool(runtime.get("playback_recording")),
            }, headers={"Cache-Control": "no-store"})
        if track is None:
            pcm = runtime.get("microphone_recording")
        elif track in ("playback_raw", "playback_processed") and (recording := runtime.get("playback_recording")):
            pcm = recording[track == "playback_processed"]
        elif debug and track in debug.audio and request.query.get("session") == debug.id:
            pcm = debug.audio[track]
            rate = debug.rates.get(track, PCM_RATE)
        else:
            raise web.HTTPNotFound
        if not pcm:
            raise web.HTTPNotFound
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            audio.writeframes(pcm)
        return web.Response(body=buffer.getvalue(), content_type="audio/wav",
                            headers={"Cache-Control": "no-store"})


class VoiceControlView(HomeAssistantView):
    url = "/api/rose/voice_control/{entry_id}/{action}"
    name = "api:rose:voice_control"
    requires_auth = True

    async def post(self, request, entry_id, action):
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        runtime = request.app[KEY_HASS].data.get(DOMAIN, {}).get(entry_id, {})
        if (satellite := runtime.get("satellite")) is None:
            raise web.HTTPNotFound
        client = runtime["client"]
        if action == "processing":
            try:
                options = await request.json()
            except ValueError:
                return self.json_message("Invalid audio processing settings", status_code=400)
            keys = (CONF_ECHO_CANCELLATION, CONF_NOISE_SUPPRESSION)
            if not isinstance(options, dict) or set(options) != set(keys) or any(type(options[key]) is not bool for key in keys):
                return self.json_message("Invalid audio processing settings", status_code=400)
            if satellite.audio_processing_busy:
                return self.json_message("Finish the current audio operation first", status_code=409)
            hass = request.app[KEY_HASS]
            entry = runtime["entry"]
            hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
            return web.Response(status=204)
        if action != "stop" and not (client.audio_ready and client.audio_requested):
            return self.json_message("Turn on Audio and connect the ESP32 first", status_code=409)
        if action == "speaker":
            operation = satellite.async_test_speaker if client.uses_live_audio else client.play_audio_test
        elif action == "microphone" and client.uses_live_audio:
            operation = satellite.async_test_microphone
        elif action == "conversation" and client.uses_live_audio:
            operation = satellite.async_start_manual_conversation
        elif action == "stop":
            operation = satellite.async_stop_conversation
        else:
            raise web.HTTPNotFound
        try:
            await operation()
        except (HomeAssistantError, RoseApiError, OSError, TimeoutError) as exc:
            return self.json_message(str(exc) or type(exc).__name__, status_code=409)
        return web.Response(status=204)


class BrowserWakeTestView(HomeAssistantView):
    url = "/api/rose/browser_wake_test/{entry_id}"
    name = "api:rose:browser_wake_test"
    requires_auth = True

    async def post(self, request, entry_id):
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        hass = request.app[KEY_HASS]
        satellite = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("satellite")
        if satellite is None:
            raise web.HTTPNotFound

        pcm = bytearray()
        async for chunk in request.content.iter_chunked(8192):
            pcm.extend(chunk)
            if len(pcm) > BROWSER_CAPTURE_BYTES:
                raise web.HTTPRequestEntityTooLarge(max_size=BROWSER_CAPTURE_BYTES, actual_size=len(pcm))
        if not pcm or len(pcm) % FRAME_BYTES:
            return self.json_message("Expected complete 16 kHz mono PCM frames", status_code=400)

        try:
            detector = satellite._wake_detector()
            if detector is None:
                return self.json_message("Wake word engine unavailable", status_code=503)

            async def frames():
                for offset in range(0, len(pcm), FRAME_BYTES):
                    yield bytes(pcm[offset:offset + FRAME_BYTES]), offset // FRAME_BYTES * FRAME_MS
                # Let Wyoming return its last candidate before the input iterator ends.
                padding = bytes(FRAME_BYTES)
                for index in range(40):
                    await asyncio.sleep(FRAME_MS / 1000)
                    yield padding, (len(pcm) // FRAME_BYTES + index) * FRAME_MS

            async with asyncio.timeout(10):
                microphone = frames()
                result, gate = await async_detect_wake_word(*detector, microphone, asyncio.Event())
                if result is None:
                    return self.json({"status": "not_detected"}, headers={"Cache-Control": "no-store"})
                detected_at = time()
                try:
                    await async_verify_wake_word(
                        hass, None, result, gate.history, microphone,
                        detection_end=gate.detection_end(result.timestamp),
                    )
                except WakeVerificationError as exc:
                    status = exc.code
                else:
                    status = "confirmed"
            return self.json({"status": status,
                              "phrase": result.wake_word_phrase or result.wake_word_id, "timestamp": detected_at},
                             headers={"Cache-Control": "no-store"})
        except (HomeAssistantError, VoiceStreamError, OSError, TimeoutError) as exc:
            return self.json_message(str(exc) or "Wake word test timed out", status_code=503)


class VoiceDebugPlaybackView(HomeAssistantView):
    url = "/api/rose/voice_debug_playback/{entry_id}"
    name = "api:rose:voice_debug_playback"
    requires_auth = True

    async def post(self, request, entry_id):
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        runtime = request.app[KEY_HASS].data.get(DOMAIN, {}).get(entry_id, {})
        if (satellite := runtime.get("satellite")) is None:
            raise web.HTTPNotFound
        upload = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            upload.extend(chunk)
            if len(upload) > MAX_UPLOAD_BYTES:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_UPLOAD_BYTES, actual_size=len(upload))
        try:
            with wave.open(io.BytesIO(upload), "rb") as audio:
                rate = audio.getframerate()
                channels = audio.getnchannels()
                frames = audio.getnframes()
                if not (audio.getsampwidth() == 2 and channels in (1, 2) and 8000 <= rate <= 96000
                        and 0 < frames <= rate * MAX_PLAYBACK_SECONDS):
                    raise ValueError("Use a 16-bit mono or stereo PCM WAV of up to 20 seconds (8–96 kHz)")
                pcm = audio.readframes(frames)
                if len(pcm) != frames * channels * 2:
                    raise ValueError("The WAV is truncated")
            if channels == 2:
                pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
        except (wave.Error, EOFError, ValueError) as exc:
            return self.json_message(f"Invalid WAV: {exc}", status_code=400)
        try:
            await satellite.async_play_debug_audio(pcm, rate)
        except (HomeAssistantError, RoseApiError, VoiceStreamError, OSError, TimeoutError) as exc:
            return self.json_message(str(exc) or type(exc).__name__, status_code=409)
        return web.Response(status=204)
