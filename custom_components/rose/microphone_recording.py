"""Authenticated access to the latest microphone test for each board."""

import io
import wave
import audioop

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.const import KEY_HASS, KEY_HASS_USER
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .client import RoseApiError
from .realtime_voice import PCM_RATE, VoiceStreamError

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_PLAYBACK_SECONDS = 20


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
            return self.json({
                "title": runtime["entry"].title, "wake": runtime.get("voice_wake"),
                "wake_test": runtime.get("microphone_test", {}),
                "microphone": bool(runtime.get("microphone_recording")),
                "session": debug.snapshot() if debug else None,
            }, headers={"Cache-Control": "no-store"})
        if track is None:
            pcm = runtime.get("microphone_recording")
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
