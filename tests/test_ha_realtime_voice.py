"""Exercise the local Realtime Voice wire exchange without a cloud provider."""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from aiohttp import ClientSession, web
import numpy as np
import pytest


@pytest.fixture
def voice(monkeypatch):
    def stub(name, **attributes):
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    stub("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: hass.session)
    stub("homeassistant.helpers.network", NoURLAvailableError=RuntimeError, get_url=lambda hass, **_: hass.url)
    path = Path(__file__).parents[1] / "custom_components" / "rose" / "realtime_voice.py"
    spec = importlib.util.spec_from_file_location("rose_realtime_voice_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_selected_model_receives_pcm_and_playback_finishes_before_ack(voice):
    async def run():
        events = []
        microphone_frame = b"\x05\x00" * 160
        speaker_frames = []
        references = []

        async def status(_request):
            return web.json_response({"models": [{"id": "kitchen", "title": "Kitchen"}]})

        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            events.append(await ws.receive_json())
            await ws.send_json({"type": "ready", "output_rate": 24000, "format": "pcm_s16le"})
            events.append(await ws.receive_bytes())
            await ws.send_bytes(b"\x04\x00" * 250)
            await ws.send_json({"type": "session_ending"})
            await ws.send_json({"type": "session_ended"})
            events.append((await ws.receive_json(), list(speaker_frames)))
            return ws

        async def microphone():
            yield microphone_frame
            await asyncio.Event().wait()

        async def drain():
            pass

        app = web.Application()
        app.router.add_get("/api/realtime_voice/status", status)
        app.router.add_get("/api/realtime_voice/ws", websocket)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            async with ClientSession() as session:
                hass = SimpleNamespace(session=session, url=f"http://127.0.0.1:{runner.addresses[0][1]}")
                assert await voice.async_voice_models(hass) == {"kitchen": "Kitchen"}
                writer = SimpleNamespace(write=speaker_frames.append, drain=drain)
                await asyncio.wait_for(voice.async_voice_session(
                    hass, "kitchen", microphone(), writer, on_playback=references.append,
                ), 3)
        finally:
            await runner.cleanup()

        assert events[0] == {"type": "start", "model_id": "kitchen", "input_rate": 16000,
                             "format": "pcm_s16le", "mode": "vad"}
        assert events[1] == microphone_frame
        ack, played = events[2]
        assert ack == {"type": "playback_finished"}
        assert len(played) == 2
        assert played[0] == b"\x04\x00" * 160
        assert played[1] == b"\x04\x00" * 7 + b"\0\0" * 153
        assert all(len(frame) == 320 for frame in played)
        assert references == played

    asyncio.run(run())


@pytest.mark.parametrize("delay_samples", [400, 3200])
def test_echo_cancellation_reduces_delayed_playback_and_preserves_near_end(delay_samples):
    path = Path(__file__).parents[1] / "custom_components" / "rose" / "echo_cancellation.py"
    spec = importlib.util.spec_from_file_location("rose_echo_cancellation_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    rng = np.random.default_rng(42)
    playback = rng.integers(-8000, 8000, 80000)
    near_end = rng.integers(-1100, 1100, len(playback))
    echoed = np.convolve(playback, [0.55, 0, 0, -0.17])
    echoed = np.pad(echoed, (delay_samples, 0))[:len(playback)]
    microphone = near_end + echoed
    cancel = module.EchoCanceller()
    local_frame = near_end[:160].astype("<i2").tobytes()
    assert cancel.process_capture(local_frame) == local_frame

    cleaned = []
    for start in range(0, len(playback), 160):
        chunk = slice(start, start + 160)
        cancel.record_playback(playback[chunk].astype("<i2").tobytes())
        pcm = cancel.process_capture(microphone[chunk].astype("<i2").tobytes())
        cleaned.append(np.frombuffer(pcm, dtype="<i2"))

    residual = (np.concatenate(cleaned) - near_end)[-16000:]
    assert np.mean(residual ** 2) < np.mean(echoed[-16000:] ** 2) / 10
