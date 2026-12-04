"""System endpoints: device status, ping, heartbeat, sync, thread."""
import base64
import asyncio
import io
import time
import wave
import socket
from fastapi import APIRouter, HTTPException, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from typing import Literal
from ..config import get_capabilities
from ..services import bridge_service
from ..security import is_allowed
from ..models.schemas import ApiResponse, SyncConfirmRequest, ThreadPassthroughRequest
from .errors import check_connected, check_bridge_ok

router = APIRouter(tags=["system"])
_audio_test_lock = asyncio.Lock()


@router.websocket("/audio/live")
@router.websocket("/audio/wake-record")
async def audio_live(ws: WebSocket):
    wake_record = ws.url.path.endswith("/wake-record")
    if not is_allowed(ws.client.host if ws.client else None, "ROSE_CONSOLE_ALLOWLIST"):
        await ws.close(code=1008)
        return
    await ws.accept()
    if _audio_test_lock.locked():
        await ws.close(code=1013, reason="Audio is busy")
        return
    async with _audio_test_lock:
        writer = None
        started = False
        tasks = []
        controller = bridge_service.get_client().server
        generation = controller.generation
        try:
            check_connected()
            peer = controller.client_address
            if peer is None:
                raise RuntimeError("ESP32 control connection changed")
            reader, writer = await asyncio.wait_for(asyncio.open_connection(peer[0], controller.port + 1), 4)
            writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            writer.write(f"ROSE/AUDIO/1 {controller._token}\n".encode("ascii"))
            await writer.drain()
            reply = await asyncio.wait_for(reader.readline(), 3)
            if reply != f"ROSE/AUDIO/1 {controller.device_id}\n".encode("ascii") or generation != controller.generation:
                raise RuntimeError("Audio channel identity check failed")
            if wake_record and bridge_service.wake_test_active():
                raise RuntimeError("请先停止当前唤醒测试")
            if wake_record:
                await bridge_service.set_wake_test(True, record=True)
            else:
                await bridge_service.set_live_audio(True)
            started = True
            await ws.send_json({"type": "ready"})

            async def capture():
                while True:
                    frame = await asyncio.wait_for(reader.readexactly(321 if wake_record else 320), 3)
                    if wake_record and frame[0] == 2:
                        return
                    if wake_record and frame[0] == 1:
                        phrase = frame[1:].split(b"\0", 1)[0].decode("utf-8", errors="replace")
                        await ws.send_json({"type": "wake", "phrase": phrase, "timestamp": time.time()})
                    elif wake_record and frame[0] != 0:
                        raise RuntimeError("无效的唤醒录音帧")
                    else:
                        await ws.send_bytes(frame[1:] if wake_record else frame)

            async def playback():
                while True:
                    if wake_record:
                        if await ws.receive_text() == "stop":
                            await bridge_service.set_wake_test(False)
                            return
                        raise RuntimeError("无效的唤醒录音指令")
                    data = await ws.receive_bytes()
                    if len(data) != 320:
                        raise RuntimeError("Expected 320 bytes of PCM per frame")
                    writer.write(data)
                    await asyncio.wait_for(writer.drain(), 1)

            tasks = [asyncio.create_task(capture()), asyncio.create_task(playback())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if wake_record:
                if tasks[1] in done:
                    await asyncio.wait_for(tasks[0], 4)
                else:
                    await asyncio.wait_for(tasks[1], 4)
                started = False
                await ws.close()
        except WebSocketDisconnect:
            pass
        except (HTTPException, OSError, RuntimeError, EOFError) as exc:
            message = str(exc) or "实时音频连接超时"
            try:
                await ws.send_json({"type": "error", "message": message})
                await ws.close(code=1011)
            except (WebSocketDisconnect, RuntimeError):
                pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                if started and controller.generation == generation and bridge_service.is_connected():
                    if wake_record:
                        await bridge_service.set_wake_test(False)
                    else:
                        await bridge_service.set_live_audio(False)
            except RuntimeError:
                import logging
                logging.getLogger(__name__).exception("Could not stop ESP32 audio")
            finally:
                if writer is not None:
                    writer.close()


class AudioTestPins(BaseModel):
    rx_bclk: int = Field(ge=0, le=23)
    rx_ws: int = Field(ge=0, le=23)
    rx_data: int = Field(ge=0, le=23)
    tx_bclk: int = Field(ge=0, le=23)
    tx_ws: int = Field(ge=0, le=23)
    tx_data: int = Field(ge=0, le=23)
    rx_slot: Literal["left", "right"] = "left"


class AudioRecording(BaseModel):
    seconds: int = Field(ge=1, le=10)


class WakeTest(BaseModel):
    enabled: bool


@router.get("/audio/wake-test")
async def get_wake_test():
    return {"active": bridge_service.wake_test_active()}


@router.put("/audio/wake-test")
async def set_wake_test(req: WakeTest):
    await _run_audio(bridge_service.set_wake_test, req.enabled)
    return await get_wake_test()


@router.get("/audio/binding")
async def get_audio_binding():
    pins = bridge_service.audio_binding()
    return {
        "pins": dict(zip(AudioTestPins.model_fields, pins[:6])) if pins else None,
        "rx_slot": "right" if pins and pins[6:] == b"\x01" else "left",
    }


async def _run_audio(operation, *args):
    if _audio_test_lock.locked():
        raise HTTPException(status_code=409, detail="音频正在使用，请先停止当前操作")
    async with _audio_test_lock:
        check_connected()
        try:
            return await operation(*args)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/audio/binding")
async def set_audio_binding(req: AudioTestPins):
    pins = bytes(req.model_dump(exclude={"rx_slot"}).values())
    if len(set(pins)) != len(pins):
        raise HTTPException(status_code=400, detail="I²S 引脚必须互不相同")
    await _run_audio(bridge_service.bind_audio, pins + (b"\x01" if req.rx_slot == "right" else b""))
    return await get_audio_binding()


@router.delete("/audio/binding")
async def clear_audio_binding():
    await _run_audio(bridge_service.bind_audio, b"")
    return await get_audio_binding()


@router.post("/audio/test-tone")
async def audio_test_tone():
    await _run_audio(bridge_service.run_audio_debug, 0)
    return ApiResponse(success=True, data={"accepted": True}, timestamp=time.time())


@router.post("/audio/record")
async def audio_record(req: AudioRecording):
    pcm = await _run_audio(bridge_service.run_audio_debug, req.seconds)
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return Response(output.getvalue(), media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.get("/device/status")
async def get_device_status():
    connected = bridge_service.is_connected()
    return ApiResponse(success=True, data={
        "connected": connected,
        "io_snapshot": {"gpios": [], "uarts": [], "ble": {"pairing_enabled": False, "scan_enabled": False, "device_count": 0}},
    }, timestamp=time.time())


@router.post("/system/ping")
async def system_ping():
    check_connected()
    ok = await bridge_service.ping()
    check_bridge_ok(ok, "Ping failed")
    return ApiResponse(success=True, data={"pong": ok}, timestamp=time.time())


@router.post("/system/heartbeat")
async def system_heartbeat():
    check_connected()
    state = await bridge_service.heartbeat()
    check_bridge_ok(state, "Heartbeat failed")
    return ApiResponse(success=True, data={"connection_state": state}, timestamp=time.time())


@router.post("/system/sync")
async def system_sync():
    check_connected()
    session = await bridge_service.sync_request()
    check_bridge_ok(session, "Sync request failed")
    return ApiResponse(success=True, data={"session_version": session}, timestamp=time.time())


@router.post("/system/sync/confirm")
async def system_sync_confirm(req: SyncConfirmRequest = None):
    check_connected()
    ok = await bridge_service.sync_confirm(req.correlation_id, req.stage)
    check_bridge_ok(ok, "Sync confirm failed")
    return ApiResponse(success=True, data={"correlation_id": req.correlation_id}, timestamp=time.time())


@router.post("/thread/passthrough")
async def thread_passthrough(req: ThreadPassthroughRequest = None):
    if not get_capabilities().get("thread", False):
        raise HTTPException(status_code=501, detail="Thread not supported on this hardware")
    check_connected()
    try:
        payload_bytes = base64.b64decode(req.payload)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 payload")
    ok = await bridge_service.thread_passthrough(req.device_id, payload_bytes, req.correlation_id)
    check_bridge_ok(ok, "Thread passthrough failed")
    return ApiResponse(success=True, data={"device_id": req.device_id}, timestamp=time.time())
