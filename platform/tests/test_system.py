"""Test system endpoints — works with both mock and real device."""
import base64
import io
from unittest.mock import AsyncMock
import wave
import pytest

from src.security import networks_for
from src.services import bridge_service


@pytest.mark.anyio
async def test_healthz_ignores_api_allowlist_for_loopback(client, monkeypatch):
    monkeypatch.setenv("ROSE_API_ALLOWLIST", "192.168.137.200/32")
    networks_for.cache_clear()
    res = await client.get("/healthz")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_device_status(client, mock_bridge):
    res = await client.get("/api/v1/device/status")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert isinstance(data["data"]["connected"], bool)


@pytest.mark.anyio
async def test_audio_record_returns_playable_wav_without_releasing_binding(client, mock_bridge, monkeypatch):
    pins = bytes((0, 1, 7, 11, 2, 10))
    pcm = b"\x01\x02" * 16000
    monkeypatch.setattr(bridge_service, "_audio_pins", pins)
    operation = AsyncMock(return_value=pcm)
    monkeypatch.setattr(bridge_service, "run_audio_debug", operation)

    response = await client.post("/api/v1/audio/record", json={"seconds": 1})

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    operation.assert_awaited_once_with(1)
    with wave.open(io.BytesIO(response.content), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        assert wav.readframes(16000) == pcm
    assert bridge_service.audio_binding() == pins


@pytest.mark.anyio
async def test_wake_test_reports_confirmed_start_and_stop(client, mock_bridge, monkeypatch):
    active = False

    async def set_active(enabled):
        nonlocal active
        active = enabled

    operation = AsyncMock(side_effect=set_active)
    monkeypatch.setattr(bridge_service, "set_wake_test", operation)
    monkeypatch.setattr(bridge_service, "wake_test_active", lambda: active)

    for enabled in (True, False):
        response = await client.put("/api/v1/audio/wake-test", json={"enabled": enabled})
        assert response.status_code == 200
        assert response.json() == {"active": enabled}
    assert operation.await_count == 2


def test_recordings_use_separate_receive_buffers(monkeypatch):
    pins = bytes((0, 1, 7, 11, 2, 10))
    monkeypatch.setattr(bridge_service, "_audio_pins", pins)
    monkeypatch.setattr(bridge_service, "_audio_generation", 1)
    from types import SimpleNamespace

    monkeypatch.setattr(bridge_service, "get_client", lambda: SimpleNamespace(server=SimpleNamespace(generation=1)))
    commands = iter((20, 21))

    def send(opcode, payload, action):
        cmd_id = next(commands)
        command = cmd_id.to_bytes(2, "little")
        for frame in range(100):
            data = command + frame.to_bytes(2, "little") + bytes([cmd_id]) * 320
            bridge_service._audio_record_event(bridge_service.EVENT_AUDIO_RECORD_DATA, data)
        bridge_service._audio_record_event(bridge_service.EVENT_AUDIO_RECORD_END, command + b"\x00")
        return cmd_id

    monkeypatch.setattr(bridge_service, "_audio_command", send)
    assert bridge_service._run_audio_debug(1) == bytes([20]) * 32000
    assert bridge_service._run_audio_debug(1) == bytes([21]) * 32000
    assert bridge_service.audio_binding() == pins


@pytest.mark.anyio
async def test_ping(client, mock_bridge, is_real):
    res = await client.post("/api/v1/system/ping")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True


@pytest.mark.anyio
async def test_heartbeat(client, mock_bridge):
    res = await client.post("/api/v1/system/heartbeat")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True


@pytest.mark.anyio
async def test_sync(client, mock_bridge, is_real):
    res = await client.post("/api/v1/system/sync")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert "session_version" in data["data"]


@pytest.mark.anyio
async def test_sync_confirm(client, mock_bridge, is_real):
    res = await client.post("/api/v1/system/sync/confirm", json={
        "correlation_id": 42, "stage": 0,
    })
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True


@pytest.mark.anyio
async def test_thread_not_supported(client, mock_bridge, is_real):
    payload = base64.b64encode(b"test").decode()
    res = await client.post("/api/v1/thread/passthrough", json={
        "device_id": 1, "payload": payload,
    })
    # Without Thread device online: 502 (bridge error) is expected in real mode
    assert res.status_code in (200, 502)
