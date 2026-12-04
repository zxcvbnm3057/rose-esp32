"""Authenticated access to the latest microphone test for each board."""

import io
import wave

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.const import KEY_HASS, KEY_HASS_USER

from .const import DOMAIN
from .realtime_voice import PCM_RATE


class MicrophoneRecordingView(HomeAssistantView):
    url = "/api/rose/microphone_recordings"
    extra_urls = [f"{url}/{{entry_id}}"]
    name = "api:rose:microphone_recordings"
    requires_auth = True

    async def get(self, request, entry_id=None):
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        entries = request.app[KEY_HASS].data.get(DOMAIN, {})
        if entry_id is None:
            return self.json([
                {"id": key, "title": runtime["entry"].title}
                for key, runtime in entries.items() if runtime.get("microphone_recording")
            ], headers={"Cache-Control": "no-store"})

        pcm = entries.get(entry_id, {}).get("microphone_recording")
        if not pcm:
            raise web.HTTPNotFound
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setparams((1, 2, PCM_RATE, 0, "NONE", "not compressed"))
            audio.writeframes(pcm)
        return web.Response(body=buffer.getvalue(), content_type="audio/wav",
                            headers={"Cache-Control": "no-store"})
