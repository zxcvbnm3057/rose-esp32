"""Exercise the local Rose Assistant wire exchange without a cloud provider."""

import asyncio
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
import importlib
import importlib.util
import io
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
import wave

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
    package = "custom_components.rose_audio_test"
    root = Path(__file__).parents[1] / "custom_components" / "rose"
    stub(package, __path__=[str(root)])
    return importlib.import_module(f"{package}.rose_assistant")


@pytest.mark.parametrize("remote_disconnect", [False, True])
def test_selected_model_handles_playback_or_remote_disconnect(voice, satellite_module, remote_disconnect):
    async def run():
        events = []
        microphone_frame = b"\x05\x00" * 160
        speaker_frames = []
        references = []
        debug = satellite_module.VoiceDebugSession(16000)

        async def status(_request):
            return web.json_response({
                "url": "/api/rose_assistant/ws",
                "models": [{"id": "kitchen", "title": "Kitchen", "provider": "qwen"}],
                "providers": ["qwen"],
            })

        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            events.append(await ws.receive_json())
            await ws.send_json({"type": "ready", "output_rate": 24000, "format": "pcm_s16le"})
            events.append(await ws.receive_bytes())
            if remote_disconnect:
                await ws.close(code=1001)
                return ws
            await ws.send_bytes(b"\x04\x00" * 250)
            await ws.send_json({"type": "assistant_text", "response_id": "reply", "text": "Hello"})
            await ws.send_json({"type": "turn_done", "response_id": "reply", "playback_ack": True})
            events.append((await ws.receive_json(), list(speaker_frames)))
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
        app.router.add_get("/api/rose_assistant/status", status)
        app.router.add_get("/api/rose_assistant/ws", websocket)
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
                    hass, "kitchen", microphone(), writer, on_playback=references.append, debug=debug,
                ), 3)
        finally:
            await runner.cleanup()

        assert events[0] == {"type": "start", "model_id": "kitchen", "input_rate": 16000,
                             "format": "pcm_s16le", "mode": "auto", "playback_ack": True}
        assert events[1] == microphone_frame
        assert debug.audio["input"] == microphone_frame
        assert debug.rates["output"] == 24000
        if remote_disconnect:
            assert len(events) == 2
            return
        response_ack, response_played = events[2]
        ack, played = events[3]
        assert debug.audio["output"] == b"\x04\x00" * 250
        [reply] = debug.snapshot()["text"]
        assert reply["timestamp"] >= debug.snapshot()["input_timestamp"] > 0
        assert reply == {"role": "assistant", "text": "Hello", "partial": False, "timestamp": reply["timestamp"]}
        assert ack == {"type": "playback_finished"}
        assert response_ack == {"type": "playback_finished", "response_id": "reply"}
        assert response_played == played
        assert len(played) == 2
        assert played[0] == b"\x04\x00" * 160
        assert played[1] == b"\x04\x00" * 7 + b"\0\0" * 153
        assert all(len(frame) == 320 for frame in played)
        assert references == played

    asyncio.run(run())


def test_play_queued_test_tone_finishes_without_a_session_end(voice):
    async def run():
        frames = []
        references = []

        async def drain():
            pass

        speaker = voice.SpeakerStream(16000)
        tone = b"\x05\0" * 320
        speaker.push(tone)
        writer = SimpleNamespace(write=frames.append, drain=drain)
        await asyncio.wait_for(speaker.play(writer, references.append, queued_only=True), 1)
        assert frames == references == [tone[:320], tone[320:]]

    asyncio.run(run())


def test_speaker_playback_does_not_add_drain_time_to_frame_interval(voice, monkeypatch):
    async def run():
        now = 10.0
        writes = []
        loop = asyncio.get_running_loop()

        async def drain():
            nonlocal now
            now += 0.003

        async def sleep(delay):
            nonlocal now
            now += delay

        with monkeypatch.context() as timing:
            timing.setattr(loop, "time", lambda: now)
            timing.setattr(voice.asyncio, "sleep", sleep)
            speaker = voice.SpeakerStream(16000)
            speaker.push(b"\x01\x00" * (160 * 100))
            writer = SimpleNamespace(write=lambda _: writes.append(now), drain=drain)
            await speaker.play(writer, queued_only=True)

        assert len(writes) == 100
        assert writes[1] - writes[0] == pytest.approx(0.003)
        assert writes[-1] - writes[-2] == pytest.approx(0.01)
        assert writes[-1] - writes[0] == pytest.approx(0.96)

    asyncio.run(run())


@pytest.fixture
def satellite_module(voice, monkeypatch):
    def stub(name, **attributes):
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    class CoordinatorEntity:
        available = True

        def __init__(self, coordinator):
            self.coordinator = coordinator

    class AssistSatelliteEntity(ABC):
        @abstractmethod
        def on_pipeline_event(self, event): ...

        @abstractmethod
        def async_get_configuration(self): ...

        @abstractmethod
        async def async_set_configuration(self, config): ...

    stub("homeassistant.components", wake_word=None)
    stub("homeassistant.components.assist_pipeline", PipelineEvent=object, async_get_pipeline=None)
    stub("homeassistant.components.assist_pipeline.audio_enhancer", MicroVadSpeexEnhancer=lambda *_: SimpleNamespace(
        enhance_chunk=lambda *_: SimpleNamespace(speech_probability=1.0),
    ))
    stub("homeassistant.components.assist_satellite", AssistSatelliteConfiguration=None,
         AssistSatelliteEntity=AssistSatelliteEntity)
    stub("homeassistant.components.assist_satellite.entity", AssistSatelliteState=SimpleNamespace(IDLE="idle", LISTENING="listening"))
    stub("homeassistant.core", callback=lambda function: function)
    stub("homeassistant.exceptions", HomeAssistantError=RuntimeError)
    stub("homeassistant.helpers.update_coordinator", CoordinatorEntity=CoordinatorEntity)
    package = voice.__package__
    root = Path(__file__).parents[1] / "custom_components" / "rose"
    stub(f"{package}.client", RoseApiError=RuntimeError)
    spec = importlib.util.spec_from_file_location(f"{package}.assist_satellite", root / "assist_satellite.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_setup_registers_concrete_satellite(satellite_module):
    module = satellite_module
    entry = SimpleNamespace(
        entry_id="rose-entry", unique_id="esp32", data={"host": "esp32.local"}, options={},
        subentries={"audio": SimpleNamespace(subentry_type="io", data={"device_type": "satellite"})},
    )
    runtime = {"coordinator": object(), "client": object()}
    hass = SimpleNamespace(data={module.DOMAIN: {entry.entry_id: runtime}})
    registered = []

    def add_entities(entities, *, config_subentry_id):
        registered.append((entities, config_subentry_id))

    asyncio.run(module.async_setup_entry(hass, entry, add_entities))

    assert registered == [([runtime["satellite"]], "audio")]
    assert runtime["satellite"]._attr_device_info["configuration_url"] == (
        "homeassistant://rose-recordings?entry_id=rose-entry"
    )


def make_satellite(module):
    satellite = object.__new__(module.RoseSatellite)
    satellite._client = SimpleNamespace(audio_requested=True, audio_ready=True, voice_generation=1)
    satellite._generation = 1
    satellite._runtime = {}
    satellite.coordinator = SimpleNamespace(async_update_listeners=lambda: None)
    satellite._mic_deadline = 0
    satellite._wake_retry_at = 0
    satellite._mic_test_timer = None
    satellite._mic_recording = bytearray()
    satellite._playback_capture = None
    satellite._work_requested = asyncio.Event()
    satellite._speaker_test = asyncio.Lock()
    satellite._manual_conversation = False
    satellite._manual_requested = asyncio.Event()
    satellite._conversation_task = None
    satellite.state = "idle"
    return satellite


def test_microphone_diagnostic_reports_live_level_and_wake_word(satellite_module, monkeypatch):
    module = satellite_module
    verifier = AsyncMock(return_value=None)
    monkeypatch.setattr(module, "async_verify_wake_word", verifier)

    async def run():
        satellite = make_satellite(module)
        satellite.hass = None
        satellite.entity_id = "assist_satellite.kitchen"
        provider_ready = asyncio.Event()

        async def detect(microphone, word_id):
            assert word_id == "jarvis"
            provider_ready.set()
            frame, _ = await anext(microphone)
            assert frame == pcm
            return SimpleNamespace(wake_word_phrase="Hey Jarvis", wake_word_id=word_id, timestamp=0)

        detector = (SimpleNamespace(available=True, async_process_audio_stream=detect), "jarvis")
        satellite._available_detector = lambda: detector
        reader = asyncio.StreamReader()
        pcm = b"\x00\x40" * 160
        await satellite.async_test_microphone()
        stream = asyncio.create_task(satellite._stream(reader, None, None, None, None, detector))
        try:
            await asyncio.wait_for(provider_ready.wait(), 1)
            provider_ready.clear()
            reader.feed_data(pcm)
            await asyncio.wait_for(provider_ready.wait(), 1)
            assert satellite._runtime["microphone_test"] == {
                "level": -6.0, "wake_status": "detected", "wake_word": "Hey Jarvis", "wake_count": 1,
            }
            satellite._update_microphone_test(pcm)
            satellite._end_microphone_test()
            assert satellite._runtime["microphone_recording"] == pcm * 2
            verifier.assert_not_awaited()
        finally:
            satellite._end_microphone_test()
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("pipeline_word", [None, "okay_nabu"])
def test_satellite_selects_hey_jarvis_with_default_wake_provider(satellite_module, monkeypatch, pipeline_word):
    module = satellite_module
    provider = SimpleNamespace(available=True)
    default_id = "wake_word.openwakeword"
    lookup = {default_id: provider}
    pipeline = SimpleNamespace(wake_word_entity=None, wake_word_id=pipeline_word)
    monkeypatch.setattr(module, "async_get_pipeline", lambda _: pipeline)
    monkeypatch.setattr(module, "wake_word", SimpleNamespace(
        async_default_entity=lambda _: default_id,
        async_get_wake_word_detection_entity=lambda _, entity_id: lookup.get(entity_id),
    ))
    satellite = make_satellite(module)
    satellite.hass = None
    satellite._configured = True
    satellite._client.audio_on = False
    assert satellite._wake_detector() == (provider, "hey_jarvis")
    assert satellite.available
    satellite._client.audio_requested = False
    assert not satellite.available
    pipeline.wake_word_entity = "wake_word.missing"
    assert satellite._wake_detector() is None


def test_microphone_test_clears_temporary_unavailable_status(satellite_module):
    async def run():
        satellite = make_satellite(satellite_module)
        satellite._available_detector = lambda: None
        await satellite.async_test_microphone()
        assert satellite._runtime["microphone_test"]["wake_status"] == "engine_unavailable"
        satellite._update_microphone_test(bytes(320))
        satellite._end_microphone_test()
        assert satellite._runtime["microphone_test"] == {"wake_status": "idle"}

    asyncio.run(run())


def test_microphone_recording_requires_admin_and_serves_wav(satellite_module, monkeypatch):
    http = ModuleType("homeassistant.components.http")
    http.HomeAssistantView = object
    http_const = ModuleType("homeassistant.components.http.const")
    http_const.KEY_HASS = "hass"
    http_const.KEY_HASS_USER = "user"
    monkeypatch.setitem(sys.modules, http.__name__, http)
    monkeypatch.setitem(sys.modules, http_const.__name__, http_const)
    module = importlib.import_module(f"{satellite_module.__package__}.microphone_recording")
    pcm = b"\x10\x00" * 160
    app = {"hass": SimpleNamespace(data={module.DOMAIN: {"board": {"microphone_recording": pcm}}})}

    class Request(dict):
        pass

    request = Request(user=SimpleNamespace(is_admin=False))
    request.app = app
    view = module.MicrophoneRecordingView()
    with pytest.raises(web.HTTPForbidden):
        asyncio.run(view.get(request, "board"))
    request["user"].is_admin = True
    with pytest.raises(web.HTTPNotFound):
        asyncio.run(view.get(request, "unknown"))
    response = asyncio.run(view.get(request, "board"))
    assert response.content_type == "audio/wav"
    assert response.headers["Cache-Control"] == "no-store"
    with wave.open(io.BytesIO(response.body)) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 16000)
        assert audio.readframes(audio.getnframes()) == pcm

    satellites = [make_satellite(satellite_module), make_satellite(satellite_module)]
    captures = []
    for index, satellite in enumerate(satellites):
        capture = satellite_module.VoiceDebugSession(16000)
        capture.recording("input", pcm)
        capture.event({"type": "user_text_partial", "item_id": "turn", "text": "turn"})
        user_timestamp = capture.snapshot()["text"][0]["timestamp"]
        capture.event({"type": "user_text", "item_id": "turn", "text": "turn on"})
        capture.event({"type": "assistant_text", "response_id": "answer", "text": "Done"})
        captures.append(capture)
        satellite._runtime.update(satellite=satellite, microphone_recording=pcm, voice_debug=capture,
                                  voice_wake={"phrase": "Hey Jarvis", "status": "confirmed"})
        app["hass"].data[module.DOMAIN][str(index)] = satellite._runtime
        assert capture.snapshot()["tracks"]["input"]["bitrate"] == len(pcm) * 8
        assert [item["text"] for item in capture.snapshot()["text"]] == ["turn on", "Done"]
        assert 0 < capture.snapshot()["input_timestamp"] <= user_timestamp
        assert capture.snapshot()["text"][0]["timestamp"] == user_timestamp

    request["user"].is_admin = False
    with pytest.raises(web.HTTPForbidden):
        asyncio.run(view.delete(request))
    assert all(capture.audio["input"] for capture in captures)
    request["user"].is_admin = True
    assert asyncio.run(view.delete(request)).status == 204
    for satellite, capture in zip(satellites, captures):
        assert satellite._runtime == {"satellite": satellite}
        capture.recording("input", pcm)
        capture.event({"type": "user_text", "item_id": "turn", "text": "still talking"})
        assert not capture.audio["input"] and not capture.text
        assert capture.active

    target = satellites[0]
    target.async_play_debug_audio = AsyncMock()
    filename = io.BytesIO()
    with wave.open(filename, "wb") as audio:
        audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        audio.writeframes(pcm)

    async def upload(_size):
        yield filename.getvalue()

    request.content = SimpleNamespace(iter_chunked=upload)
    playback = module.VoiceDebugPlaybackView()
    request["user"].is_admin = False
    with pytest.raises(web.HTTPForbidden):
        asyncio.run(playback.post(request, "0"))
    target.async_play_debug_audio.assert_not_awaited()
    request["user"].is_admin = True
    assert asyncio.run(playback.post(request, "0")).status == 204
    target.async_play_debug_audio.assert_awaited_once_with(pcm, 24000)


@pytest.mark.parametrize("action, method", [
    ("microphone", "async_test_microphone"),
    ("speaker", "async_test_speaker"),
    ("conversation", "async_start_manual_conversation"),
    ("stop", "async_stop_conversation"),
])
def test_voice_panel_dispatches_satellite_action(satellite_module, monkeypatch, action, method):
    http = ModuleType("homeassistant.components.http")
    http.HomeAssistantView = object
    keys = ModuleType("homeassistant.components.http.const")
    keys.KEY_HASS = "hass"
    keys.KEY_HASS_USER = "user"
    monkeypatch.setitem(sys.modules, http.__name__, http)
    monkeypatch.setitem(sys.modules, keys.__name__, keys)
    name = f"{satellite_module.__package__}.microphone_recording"
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module(name)
    operation = AsyncMock()
    runtime = {
        "satellite": SimpleNamespace(**{method: operation}),
        "client": SimpleNamespace(audio_ready=action != "stop", audio_requested=True, uses_live_audio=True),
    }
    request = type("Request", (dict,), {})(user=SimpleNamespace(is_admin=False))
    request.app = {"hass": SimpleNamespace(data={module.DOMAIN: {"board": runtime}})}
    view = module.VoiceControlView()
    with pytest.raises(web.HTTPForbidden):
        asyncio.run(view.post(request, "board", action))
    operation.assert_not_awaited()
    request["user"].is_admin = True
    assert asyncio.run(view.post(request, "board", action)).status == 204
    operation.assert_awaited_once_with()


def test_stopping_model_session_finishes_conversation_without_cancelling_router(satellite_module, monkeypatch):
    module = satellite_module

    async def run():
        satellite = make_satellite(module)
        satellite.hass = None
        satellite._model_id = "model"
        satellite._set_state = lambda state: setattr(satellite, "state", state)
        satellite.tts_response_finished = lambda: satellite._set_state("idle")
        connected = asyncio.Event()
        disconnected = asyncio.Event()

        async def session(*args, **kwargs):
            connected.set()
            try:
                await asyncio.Future()
            finally:
                disconnected.set()

        monkeypatch.setattr(module, "async_voice_session", session)
        satellite._manual_conversation = True
        satellite._manual_requested.set()
        assert satellite.conversation_pending_or_active
        await satellite.async_stop_conversation()
        assert not satellite._manual_requested.is_set()
        assert not satellite.conversation_pending_or_active

        router = asyncio.create_task(satellite._conversation(module.MicrophoneFrames(), None, None))
        try:
            await asyncio.wait_for(connected.wait(), 1)
            assert satellite.conversation_pending_or_active
            await satellite.async_stop_conversation()
            await asyncio.wait_for(router, 1)
            assert disconnected.is_set()
            assert not satellite.conversation_pending_or_active
            assert satellite.state == "idle"
            assert not satellite._runtime["voice_debug"].active
        finally:
            router.cancel()
            await asyncio.gather(router, return_exceptions=True)

    asyncio.run(run())


def test_debug_playback_records_raw_and_processed_microphone_audio(satellite_module, monkeypatch):
    module = satellite_module

    async def run():
        satellite = make_satellite(module)
        satellite._opening_audio = satellite._removing = False
        satellite._echo_cancellation = satellite._noise_suppression = True
        satellite._live_speaker = None
        satellite._entry = SimpleNamespace(data={module.CONF_TOKEN: "test-token"})
        raw = b"\x03\0" * 160
        speaker_reference = []
        echo = SimpleNamespace(record_playback=speaker_reference.append, process_capture=lambda _: b"\x02\0" * 160)
        monkeypatch.setattr(module, "EchoCanceller", lambda: echo)
        monkeypatch.setattr(module, "MicroVadSpeexEnhancer", lambda *_: SimpleNamespace(
            enhance_chunk=lambda frame, _timestamp: SimpleNamespace(audio=bytes(320)) if frame == b"\x02\0" * 160 else None,
        ))
        reader = asyncio.StreamReader()
        writer = SimpleNamespace(write=lambda _: reader.feed_data(raw), drain=AsyncMock())

        @asynccontextmanager
        async def live_audio(_token):
            yield reader, writer

        satellite._client.live_audio = live_audio
        await satellite.async_play_debug_audio(raw, 16000)
        assert speaker_reference == [raw]
        assert satellite._runtime["playback_recording"] == (raw, bytes(320))
        satellite.async_clear_voice_debug()
        assert "playback_recording" not in satellite._runtime

    asyncio.run(run())


@pytest.mark.parametrize("verified", [False, True])
def test_browser_wake_test_runs_hey_jarvis_and_reports_verification(satellite_module, monkeypatch, verified):
    http = ModuleType("homeassistant.components.http")
    http.HomeAssistantView = type("View", (), {"json": staticmethod(web.json_response)})
    http_const = ModuleType("homeassistant.components.http.const")
    http_const.KEY_HASS = "hass"
    http_const.KEY_HASS_USER = "user"
    monkeypatch.setitem(sys.modules, http.__name__, http)
    monkeypatch.setitem(sys.modules, http_const.__name__, http_const)
    name = f"{satellite_module.__package__}.microphone_recording"
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module(name)
    pcm = b"\x10\x00" * 160

    async def detect(audio, word_id):
        assert word_id == "hey_jarvis"
        assert await anext(audio) == (pcm, 0)
        return SimpleNamespace(wake_word_phrase="Hey Jarvis", timestamp=0)

    async def verify(_hass, satellite_id, result, history, microphone, *, detection_end):
        assert satellite_id is None
        assert result.wake_word_phrase == "Hey Jarvis"
        assert list(history) == [(pcm, 0)]
        assert detection_end == 10
        assert await anext(microphone) == (pcm, 10)
        if not verified:
            raise module.WakeVerificationError("rejected", "verifier rejected the sample")
        return b""

    async def upload(_size):
        yield pcm * 2

    detector = SimpleNamespace(available=True, async_process_audio_stream=detect)
    satellite = SimpleNamespace(_wake_detector=lambda: (detector, "hey_jarvis"))
    hass = SimpleNamespace(data={module.DOMAIN: {"board": {"satellite": satellite}}})
    request = type("Request", (dict,), {})(user=SimpleNamespace(is_admin=False))
    request.app = {"hass": hass}
    request.content = SimpleNamespace(iter_chunked=upload)
    monkeypatch.setattr(module, "async_verify_wake_word", verify)
    view = module.BrowserWakeTestView()
    with pytest.raises(web.HTTPForbidden):
        asyncio.run(view.post(request, "board"))
    request["user"].is_admin = True
    response = asyncio.run(view.post(request, "board"))
    assert response.status == 200
    result = json.loads(response.body)
    assert result.pop("timestamp") > 0
    assert result == {
        "status": "confirmed" if verified else "rejected", "phrase": "Hey Jarvis",
    }


def test_manual_conversation_opens_audio_only_for_the_session(satellite_module):
    async def run():
        satellite = make_satellite(satellite_module)
        satellite._available_detector = lambda: None
        satellite._update_worker = lambda: None
        satellite._manual_conversation = satellite._opening_audio = False
        satellite._live_speaker = None
        satellite._model_id = "kitchen"
        satellite._noise_suppression = satellite._echo_cancellation = False
        satellite.entity_id = "assist_satellite.kitchen"
        satellite._entry = SimpleNamespace(data={satellite_module.CONF_TOKEN: "local-test-token"})
        satellite.tts_response_finished = lambda: None
        events = []
        closed = asyncio.Event()

        @asynccontextmanager
        async def live_audio(_token):
            events.append("open")
            reader = asyncio.StreamReader()
            try:
                yield reader, None
            finally:
                events.append("close")
                closed.set()

        async def conversation(microphone, _writer, _on_playback):
            events.append("conversation")

        satellite._client.live_audio = live_audio
        satellite._conversation = conversation
        worker = asyncio.create_task(satellite._listen())
        try:
            await asyncio.sleep(0)
            assert events == []
            await satellite.async_start_manual_conversation()
            await asyncio.wait_for(closed.wait(), 1)
            assert events == ["open", "conversation", "close"]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_manual_conversation_interrupts_and_resumes_standby(satellite_module):
    async def run():
        satellite = make_satellite(satellite_module)
        satellite._update_worker = lambda: None
        satellite._model_id = "kitchen"
        started = asyncio.Queue()
        cancelled = asyncio.Event()
        called = asyncio.Event()
        microphone = satellite_module.MicrophoneFrames()
        writer = object()

        async def detect(_audio, _word_id):
            started.put_nowait(None)
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        detector = (SimpleNamespace(available=True, async_process_audio_stream=detect), "jarvis")
        satellite._available_detector = lambda: detector

        async def conversation(audio, speaker, _on_playback):
            assert cancelled.is_set()
            assert audio is microphone and speaker is writer
            called.set()

        satellite._conversation = conversation
        router = asyncio.create_task(satellite._detect_and_relay(microphone, writer, None, detector))
        try:
            await asyncio.wait_for(started.get(), 1)
            await satellite.async_start_manual_conversation()
            await asyncio.wait_for(called.wait(), 1)
            await asyncio.wait_for(started.get(), 1)
        finally:
            router.cancel()
            await asyncio.gather(router, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("status", ["unavailable", "rejected", "timed_out", "confirmed"])
def test_idle_satellite_wake_requires_confirmation(satellite_module, monkeypatch, status):
    module = satellite_module

    async def run():
        satellite = make_satellite(module)
        satellite.hass = None
        satellite.entity_id = "assist_satellite.kitchen"
        satellite._model_id = "kitchen"
        microphone = module.MicrophoneFrames()
        listening = asyncio.Queue()
        wake_pcm, command_pcm = b"\x01\x00" * 160, b"\x02\x00" * 160

        async def detect(audio, _word_id):
            listening.put_nowait(None)
            assert await anext(audio) == (wake_pcm, 0)
            assert await anext(audio) == (command_pcm, 10)
            return SimpleNamespace(wake_word_phrase="Hey Jarvis", timestamp=0, queued_audio=[(command_pcm, 10)])

        detector = (SimpleNamespace(available=True, async_process_audio_stream=detect), "hey_jarvis")
        satellite._available_detector = lambda: detector
        verifying = AsyncMock(return_value=b"verified")
        if status != "confirmed":
            verifying.side_effect = module.WakeVerificationError(status)
        monkeypatch.setattr(module, "async_verify_wake_word", verifying)
        satellite._conversation = AsyncMock()
        writer = object()
        router = asyncio.create_task(satellite._detect_and_relay(microphone, writer, None, detector))
        try:
            await asyncio.wait_for(listening.get(), 1)
            microphone.put_nowait((wake_pcm, 0))
            microphone.put_nowait((command_pcm, 10))
            await asyncio.wait_for(listening.get(), 1)
            assert satellite._runtime["voice_wake"]["timestamp"] > 0
            assert satellite._runtime["voice_wake"]["status"] == status
            verifying.assert_awaited_once()
            if status != "confirmed":
                satellite._conversation.assert_not_awaited()
            else:
                satellite._conversation.assert_awaited_once_with(microphone, writer, None, b"verified")
        finally:
            router.cancel()
            await asyncio.gather(router, return_exceptions=True)

    asyncio.run(run())


def test_vad_keeps_speech_onset_and_is_independent_per_satellite(satellite_module):
    wake_module = importlib.import_module(f"{satellite_module.__package__}.wake_verification")
    first = wake_module.WakeAudio()
    second = wake_module.WakeAudio()
    frame = b"\x01\x00" * 160
    assert first.feed((frame, 10), 0.0) == ()
    assert first.feed((frame, 20), 0.9) == ((frame, 10), (frame, 20))
    assert second.feed((frame, 20), 0.0) == ()
    assert first.feed((frame, 30), 0.0) == ((frame, 30),)
    first.sent(10)
    first.sent(40)
    assert first.detection_end(10) == 50


@pytest.mark.parametrize("status, tail_frames", [("confirmed", 40), ("confirmed", 12), ("rejected", 40),
                                                  ("timed_out", 40), ("no_verdict", 40)])
def test_verification_keeps_reference_audio_when_detection_arrives_late(satellite_module, monkeypatch, status, tail_frames):
    module = importlib.import_module(f"{satellite_module.__package__}.wake_verification")

    class WakeWordAccepted:
        wake_word_audio_ms = 2000

    class WakeWordRejected:
        reason = "confusable"

    async def run():
        pcm = b"\x01\x00" * 160
        command = b"\x02\x00" * 160
        gate = module.WakeAudio()
        for timestamp in range(0, 2200 + tail_frames * 10, 10):
            gate.feed((pcm if timestamp < 2200 else command, timestamp), 1.0)
            gate.sent(timestamp)

        async def start(_hass, request, audio):
            assert request.satellite_id == "assist_satellite.kitchen"
            assert request.wake_word_phrase == "Hey Jarvis"
            assert request.wake_word_audio_ms == 2000
            assert [frame async for frame in audio] == [pcm] * 200 + [command] * tail_frames
            return verification

        verification = SimpleNamespace(
            async_wake_word=AsyncMock(return_value={"confirmed": WakeWordAccepted(), "rejected": WakeWordRejected()}.get(status)),
            async_close=AsyncMock(),
            wake_word_timed_out=status == "timed_out",
        )
        monkeypatch.setattr(module, "voice_support", SimpleNamespace(
            AudioRunRequest=SimpleNamespace, WakeWordAccepted=WakeWordAccepted, WakeWordRejected=WakeWordRejected,
            async_verifies_wake_word=lambda *_: True, async_start_run=start,
        ))
        result = SimpleNamespace(wake_word_phrase="Hey Jarvis", queued_audio=None)
        async def remaining_audio():
            for frame in ():
                yield frame

        args = (None, "assist_satellite.kitchen", result, gate.history, remaining_audio())
        detection_end = gate.detection_end(2190)
        assert detection_end == 2200
        if status == "confirmed":
            assert await module.async_verify_wake_word(*args, detection_end=detection_end) == command * tail_frames
        else:
            with pytest.raises(module.WakeVerificationError) as error:
                await module.async_verify_wake_word(*args, detection_end=detection_end)
            assert error.value.code == status
        verification.async_close.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("start_fails", [False, True])
def test_live_audio_sends_board_stop_before_closing(satellite_module, monkeypatch, start_fails):
    module = importlib.import_module(f"{satellite_module.__package__}.direct_client")

    async def run():
        events = []
        client = object.__new__(module.RoseDirectClient)
        client._transport = SimpleNamespace(host="esp32.local", port=8080, device_id="abc",
                                            generation=1, is_connected=lambda: True)
        client.audio_generation = 1
        client._client = SimpleNamespace(commands=SimpleNamespace(audio_command=object()))

        async def ack(_command, opcode, payload):
            events.append((opcode, payload))
            if start_fails and payload == b"\x0d":
                raise module.RoseApiError("Start acknowledgement timed out")

        client._ack = ack
        reader = SimpleNamespace(readline=AsyncMock(return_value=b"ROSE/AUDIO/1 abc\n"))
        writer = SimpleNamespace(write=lambda _: None, drain=AsyncMock(),
                                 get_extra_info=lambda _: SimpleNamespace(setsockopt=lambda *_: None),
                                 close=lambda: events.append("socket closed"))
        monkeypatch.setattr(module.asyncio, "open_connection", AsyncMock(return_value=(reader, writer)))

        if start_fails:
            with pytest.raises(module.RoseApiError, match="acknowledgement"):
                async with client.live_audio("local-test-token"):
                    pytest.fail("An unacknowledged stream cannot be used")
        else:
            async with client.live_audio("local-test-token"):
                assert client.audio_on
        assert events == [(0x77, b"\x0d"), (0x77, b"\x0e"), "socket closed"]
        assert not client.audio_on

    asyncio.run(run())


def test_live_audio_teardown_tolerates_a_dead_bridge(satellite_module, monkeypatch):
    module = importlib.import_module(f"{satellite_module.__package__}.direct_client")

    async def run():
        events = []
        client = object.__new__(module.RoseDirectClient)
        client._transport = SimpleNamespace(host="esp32.local", port=8080, device_id="abc",
                                            generation=1, is_connected=lambda: True)
        client.audio_generation = 1
        client._client = SimpleNamespace(commands=SimpleNamespace(audio_command=object()))

        async def ack(_command, opcode, payload):
            events.append((opcode, payload))
            if payload == b"\x0e":
                # The board link can disappear while Home Assistant is shutting down.
                raise ConnectionResetError("Connection lost")

        client._ack = ack
        reader = SimpleNamespace(readline=AsyncMock(return_value=b"ROSE/AUDIO/1 abc\n"))
        writer = SimpleNamespace(write=lambda _: None, drain=AsyncMock(),
                                 get_extra_info=lambda _: SimpleNamespace(setsockopt=lambda *_: None),
                                 close=lambda: events.append("socket closed"))
        monkeypatch.setattr(module.asyncio, "open_connection", AsyncMock(return_value=(reader, writer)))

        async with client.live_audio("local-test-token"):
            assert client.audio_on

        assert events == [(0x77, b"\x0d"), (0x77, b"\x0e"), "socket closed"]
        assert not client.audio_on

    asyncio.run(run())


def test_audio_worker_stays_stopped_while_home_assistant_shuts_down(satellite_module):
    async def run():
        satellite = make_satellite(satellite_module)
        satellite._configured = True
        satellite._task = None
        satellite._entry = None
        satellite.hass = SimpleNamespace(is_running=False)

        await asyncio.wait_for(satellite._listen(), 1)
        satellite._update_worker()
        assert satellite._task is None

        cancelled = asyncio.create_task(asyncio.sleep(0))
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        satellite._task = cancelled
        satellite._worker_done(cancelled)
        assert satellite._task is None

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
