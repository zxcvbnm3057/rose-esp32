"""Async facade over the bundled Rose TCP bridge."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from functools import partial
import json
import logging
from pathlib import Path
import socket

from .client import RoseApiError
from .transport import protocol as wire
from .transport.client import IoTAgentClient
from .transport.connector import IoTAgentConnector

LOGGER = logging.getLogger(__name__)


class _LiveAudioSession:
    """Own the board audio socket and its control commands for a single session.

    This is a plain async context manager rather than an ``asynccontextmanager``
    generator so the socket is always closed by the task that opened it.  A
    generator finalised by the event loop during shutdown could be closed while
    it was still running ("aclose(): asynchronous generator is already running").
    """

    def __init__(self, client, token):
        self._client = client
        self._token = token
        self._generation = None
        self._writer = None
        self._started = False

    async def __aenter__(self):
        try:
            return await self._open()
        except BaseException:
            with suppress(BaseException):
                await self._close()
            raise

    async def __aexit__(self, exc_type, exc, traceback):
        await self._close()
        return False

    async def _open(self):
        client = self._client
        self._generation = generation = client.voice_generation
        if not client.audio_ready or client._transport.port == 65535:
            raise RoseApiError("ESP32 live audio is not ready")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(client._transport.host, client._transport.port + 1, limit=4096), 4,
        )
        self._writer = writer
        async with asyncio.timeout(3):
            writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            writer.write(f"ROSE/AUDIO/1 {self._token}\n".encode("ascii"))
            await writer.drain()
            expected = f"ROSE/AUDIO/1 {client._transport.device_id}\n".encode("ascii")
            if await reader.readline() != expected or generation != client.voice_generation:
                raise RoseApiError("ESP32 live audio identity check failed")
        # Keep control commands ordered if the satellite is unloaded during startup.
        self._started = True
        start_task = asyncio.create_task(client._ack(client._client.commands.audio_command, 0x77, b"\x0d"))
        try:
            await asyncio.shield(start_task)
        except asyncio.CancelledError:
            await asyncio.gather(start_task, return_exceptions=True)
            raise
        client.audio_on = True
        return reader, writer

    async def _close(self):
        writer, self._writer = self._writer, None
        self._client.audio_on = False
        try:
            if self._started and self._generation == self._client.voice_generation and self._client.audio_ready:
                try:
                    async with asyncio.timeout(2):
                        await self._client._ack(self._client._client.commands.audio_command, 0x77, b"\x0e")
                except RoseApiError as exc:
                    LOGGER.warning("Could not stop ESP32 live audio: %s", exc)
                except (OSError, TimeoutError) as exc:
                    LOGGER.debug("ESP32 live audio stop did not complete: %s", exc)
                except RuntimeError as exc:
                    # The loop executor is already gone while Home Assistant shuts down.
                    LOGGER.debug("Skipped stopping ESP32 live audio: %s", exc)
        finally:
            self._started = False
            if writer is not None:
                writer.close()


class RoseDirectClient:
    def __init__(self, host, port, token, expected_id=None):
        self._transport = IoTAgentConnector(host, port, token, expected_id)
        self._client = IoTAgentClient(transport=self._transport)
        self._lock = asyncio.Lock()
        self._known = set()
        self._pairing = False
        self._queue = asyncio.Queue(maxsize=128)
        self._loop = asyncio.get_running_loop()
        self._audio_requested = False
        self.audio_on = False
        self._transport.set_event_callback(self._receive_frame)
        for opcode, name in (
            (wire.EVENT_BLE_DEVICE_IN_RANGE, "ble_device_in_range"),
            (wire.EVENT_BLE_DEVICE_OUT_OF_RANGE, "ble_device_out_of_range"),
            (wire.EVENT_BLE_RSSI, "ble_rssi"),
            (wire.EVENT_BLE_PAIRING_ENABLED, "ble_pairing_enabled"),
            (wire.EVENT_BLE_PAIRING_DISABLED, "ble_pairing_disabled"),
            (wire.EVENT_BLE_STATUS, "ble_status"),
        ):
            self._client.events.register_callback(opcode, partial(self._forward, name))

    @staticmethod
    def _mac(raw):
        return raw[::-1].hex(":")

    def _receive_frame(self, frame):
        payload = frame.payload
        if payload and payload[0] in (0x73, 0x74, 0x75):
            return
        self._client.events.handle_event(frame)

    @property
    def voice_generation(self):
        return self._transport.generation

    def _forward(self, name, event):
        self._loop.call_soon_threadsafe(self._enqueue, self._transport.generation, name, event)

    def _enqueue(self, generation, name, event):
        if not self._transport.is_connected() or generation != self._transport.generation:
            return
        data = {"type": name}
        if hasattr(event, "device_mac"):
            data["mac"] = self._mac(event.device_mac)
            self._known.add(data["mac"])
        if hasattr(event, "rssi"):
            data["rssi"] = event.rssi
        if name == "ble_pairing_enabled":
            self._pairing = True
            data.update(pin_code=event.pin_code.decode("ascii"), timeout_s=event.timeout_s)
        elif name == "ble_pairing_disabled":
            self._pairing = False
        elif name == "ble_status":
            self._pairing = bool(event.pairing_enabled)
            data["pairing_enabled"] = self._pairing
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait((generation, data))

    async def _call(self, operation, *args, **kwargs):
        async with self._lock:
            return await asyncio.to_thread(operation, *args, **kwargs)

    async def start(self):
        try:
            await self._call(self._client.start)
        except ValueError as exc:
            raise RoseApiError(str(exc)) from exc

    async def stop(self):
        await self._call(self._client.stop)
        self._pairing = False
        while not self._queue.empty():
            self._queue.get_nowait()

    async def identify(self):
        for _ in range(40):
            if self._transport.is_connected() and self._transport.device_id:
                return self._transport.device_id
            await asyncio.sleep(0.1)
        raise RoseApiError("ESP32 did not complete the handshake")

    async def hardware_config(self):
        path = Path(__file__).with_name("hardware_config.json")
        return json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))

    async def device_status(self):
        return {"connected": self._transport.is_connected(), "ble_pairing_enabled": self._pairing}

    async def ble_in_range(self):
        devices = await self._call(self._client.get_ble_in_range)
        if devices is None:
            raise RoseApiError("Could not read ESP32 BLE presence state")
        snapshot = [{**device, "mac": self._mac(device["mac"])} for device in devices]
        self._known.update(device["mac"] for device in snapshot)
        return snapshot

    async def ble_device_names(self):
        return {mac: mac for mac in sorted(self._known)}

    async def ble_bonds(self):
        devices = await self._call(self._client.get_ble_bonds)
        if devices is None:
            raise RoseApiError("ESP32 did not return its BLE bonds; check firmware version and connection")
        return {self._mac(device["mac"]) for device in devices}

    async def ble_unpair(self, mac):
        await self._ack(self._client.commands.ble_delete_bond, bytes.fromhex(mac.replace(":", ""))[::-1])
        self._known.discard(mac)

    async def websocket_messages(self):
        connected = None
        generation = None
        while True:
            current = self._transport.is_connected()
            current_generation = self._transport.generation
            if current != connected or (current and generation != current_generation):
                if connected and current:
                    self._pairing = False
                    yield {"type": "connection_change", "connected": False}
                connected = current
                generation = current_generation
                if not current:
                    self._pairing = False
                    while not self._queue.empty():
                        self._queue.get_nowait()
                if current:
                    if getattr(self, "_audio_pins", None) and not self.audio_ready:
                        await self.configure_audio(self._audio_pins)
                    if self._audio_requested and not self.audio_on and not self.uses_live_audio:
                        await self.set_audio_enabled(True)
                yield {"type": "connection_change", "connected": current}
                if current:
                    await self._call(self._client.request_sync)
            try:
                event_generation, event = await asyncio.wait_for(self._queue.get(), timeout=0.5)
            except TimeoutError:
                continue
            if connected and event_generation == generation and self._transport.is_connected():
                yield event

    async def _ack(self, method, *args, not_bound_ok=False):
        def send():
            cmd_id = method(*args)
            if cmd_id is not None:
                response = self._client.events.wait_for_response(cmd_id)
                if self._client._check_ack(response):
                    return
                if not_bound_ok and self._client.last_error == wire.IOT_ERR_NOT_BOUND:
                    return
                if self._client.last_error is not None:
                    raise RoseApiError(f"ESP32 rejected the command (error {self._client.last_error})")
            raise RoseApiError("ESP32 did not confirm the command")

        await self._call(send)

    async def configure_signal_gpio(self, gpio):
        await self._ack(self._client.commands.gpio_config, gpio, wire.GPIO_MODE_SIGNAL, 0, 0)

    async def unbind_signal_gpio(self, gpio):
        await self._ack(self._client.commands.port_unbind, wire.RESOURCE_GPIO, gpio, not_bound_ok=True)

    async def configure_audio(self, pins):
        from .ports import AUDIO_PINS

        payload = bytes(pins.get(key, 255) for key in AUDIO_PINS) if pins else b""
        await self._ack(self._client.commands.audio_command, 0x70, payload)
        self._audio_pins = dict(pins)
        self.audio_generation = self._transport.generation if pins else None
        self.audio_on = False
        if not pins:
            self._audio_requested = False

    async def set_audio_enabled(self, enabled):
        await self._ack(self._client.commands.audio_command, 0x71, bytes([enabled]))
        self.audio_on = enabled
        self._audio_requested = enabled

    @property
    def uses_live_audio(self):
        from .ports import AUDIO_PINS

        return set(AUDIO_PINS) <= getattr(self, "_audio_pins", {}).keys()

    @property
    def audio_requested(self):
        return self._audio_requested

    def request_live_audio(self, enabled):
        self._audio_requested = enabled

    def live_audio(self, token):
        """Open a duplex audio stream that the caller owns for one ``async with`` block."""
        return _LiveAudioSession(self, token)

    @property
    def audio_connected(self):
        return self._transport.is_connected()

    @property
    def audio_ready(self):
        return self.audio_connected and getattr(self, "audio_generation", None) == self._transport.generation

    async def play_audio_test(self):
        await self._ack(self._client.commands.audio_command, 0x72)

    async def play_audio_test_once(self):
        await self._ack(self._client.commands.audio_command, 0x77, b"\x00")

    async def configure_uart(self, uart_id, baudrate, tx_gpio, rx_gpio, data_bits, parity, stop_bits):
        await self._ack(self._client.commands.uart_config, uart_id, baudrate, data_bits, parity, stop_bits, tx_gpio, rx_gpio)

    async def unbind_uart(self, uart_id):
        await self._ack(self._client.commands.port_unbind, wire.RESOURCE_UART, uart_id, not_bound_ok=True)

    async def uart_send(self, uart_id, hex_command):
        await self._ack(self._client.commands.uart_send, uart_id, bytes.fromhex(hex_command))
        return {}

    async def signal_tx(self, gpio, signal, carrier_hz, duty_cycle, repeat=1, repeat_gap_us=0):
        edges = [(edge["level"], edge["duration_us"]) for edge in signal]
        if not await self._call(self._client.send_signal, gpio, edges, 0, carrier_hz, duty_cycle, repeat, repeat_gap_us):
            raise RoseApiError("ESP32 did not confirm signal transmission")
        return {}

    async def signal_exchange(self, gpio, signal, rx_total_us, rx_max_edges):
        edges = [(edge["level"], edge["duration_us"]) for edge in signal]
        captured = await self._call(
            self._client.exchange_signals, gpio, edges, rx_total_us=rx_total_us, rx_max_edges=rx_max_edges,
        )
        if captured is None:
            raise RoseApiError("ESP32 signal capture failed")
        return [{"level": level, "duration_us": duration} for level, duration in captured]

    async def ble_enable_pairing(self, timeout_s):
        pin = await self._call(self._client.enable_ble_pairing, timeout_s)
        if pin is None:
            raise RoseApiError("ESP32 did not enable BLE pairing")
        return {"pin_code": pin.decode("ascii"), "timeout_s": timeout_s}

    async def ble_disable_pairing(self):
        await self._ack(self._client.commands.ble_disable_pairing)
