"""State coordinator for Rose platform connectivity."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ble_state import merge_ble_devices, normalize_mac
from .client import RoseApiError, RoseClient
from .const import EVENT_BLE_PRESENCE

LOGGER = logging.getLogger(__name__)
WS_RECONNECT_MAX_DELAY = 30


def next_reconnect_delay(current: int) -> int:
    return min(current * 2, WS_RECONNECT_MAX_DELAY)


def connection_changed(data: dict | None, connected: bool) -> dict:
    updated = dict(data or {})
    updated["connected"] = connected
    if not connected:
        updated["ble"] = {
            mac: {**state, "home": False, "rssi": None}
            for mac, state in updated.get("ble", {}).items()
        }
    return updated


class RoseCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass, client: RoseClient) -> None:
        super().__init__(hass, logger=LOGGER, name="Rose", update_interval=timedelta(seconds=15))
        self.client = client
        self._ws_task: asyncio.Task | None = None
        self._received_ble_snapshot = False
        self.pairing_pin = None
        self._pairing_timer = None

    async def _async_update_data(self) -> dict:
        try:
            status = await self.client.device_status()
        except RoseApiError as exc:
            raise UpdateFailed(str(exc)) from exc

        previous = (self.data or {}).get("ble", {})
        try:
            names = await self.client.ble_device_names()
        except RoseApiError:
            names = {}

        if not status.get("connected"):
            self._clear_pairing_pin()
            return {**status, "ble": previous, "presence_ready": False}
        if hasattr(self.client, "ble_bonds"):
            try:
                status["ble_bonds"] = await self.client.ble_bonds()
            except RoseApiError as exc:
                LOGGER.debug("Could not synchronize ESP32 pairing records: %s", exc)
        try:
            snapshot = await self.client.ble_in_range()
        except RoseApiError:
            return {**status, "ble": previous, "presence_ready": False}
        ble = merge_ble_devices(previous, names, snapshot)
        return {**status, "ble": ble, "presence_ready": True}

    async def async_start_websocket(self) -> None:
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = self.hass.async_create_background_task(
                self._websocket_loop(), "rose_ble_websocket"
            )

    async def async_stop_websocket(self) -> None:
        self._clear_pairing_pin()
        if self._ws_task is not None:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
            self._ws_task = None

    async def _websocket_loop(self) -> None:
        reconnect_delay = 1
        while True:
            try:
                async for event in self.client.websocket_messages():
                    reconnect_delay = 1
                    self._handle_ble_event(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.debug("Rose WebSocket disconnected: %s", exc)
            await self.async_request_refresh()
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = next_reconnect_delay(reconnect_delay)

    def _handle_ble_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type in ("ble_pairing_enabled", "ble_pairing_disabled", "ble_status"):
            enabled = bool(event.get("pairing_enabled")) if event_type == "ble_status" else event_type == "ble_pairing_enabled"
            if not enabled or event_type == "ble_pairing_enabled":
                self._clear_pairing_pin()
            if event_type == "ble_pairing_enabled":
                pin = event.get("pin_code", "")
                if isinstance(pin, str) and len(pin) == 6 and pin.isascii() and pin.isdigit():
                    self.pairing_pin = pin
                    self._pairing_timer = asyncio.get_running_loop().call_later(
                        event.get("timeout_s", 60), self._expire_pairing,
                    )
            self.async_set_updated_data({**(self.data or {}), "ble_pairing_enabled": enabled})
            if event_type == "ble_pairing_disabled" and hasattr(self.client, "ble_bonds"):
                self.hass.async_create_task(self.async_request_refresh())
            return
        if event_type == "connection_change":
            connected = bool(event.get("connected"))
            if connected != bool((self.data or {}).get("connected")):
                self._received_ble_snapshot = False
                self._clear_pairing_pin()
                self.async_set_updated_data({**connection_changed(self.data, connected), "presence_ready": False, "ble_pairing_enabled": False})
            self.hass.async_create_task(self.async_request_refresh())
            return
        if event_type == "ble_in_range_list":
            devices = {
                normalize_mac(device["mac"]): device
                for device in event.get("devices", [])
            }
            known_macs = set((self.data or {}).get("ble", {})) | set(devices)
            for mac in known_macs:
                self._set_ble_state(
                    mac,
                    mac in devices,
                    devices.get(mac, {}).get("rssi"),
                    self._received_ble_snapshot,
                )
            self._received_ble_snapshot = True
            return
        if event_type not in ("ble_device_in_range", "ble_device_out_of_range", "ble_rssi"):
            return
        mac = normalize_mac(str(event.get("mac", "")))
        if not mac:
            return
        previous = (self.data or {}).get("ble", {}).get(mac, {})
        home = event_type != "ble_device_out_of_range" if event_type != "ble_rssi" else bool(previous.get("home"))
        rssi = event.get("rssi", previous.get("rssi")) if home else None
        self._set_ble_state(mac, home, rssi, event_type != "ble_rssi")

    def _clear_pairing_pin(self):
        if self._pairing_timer is not None:
            self._pairing_timer.cancel()
            self._pairing_timer = None
        self.pairing_pin = None

    def _expire_pairing(self):
        self._clear_pairing_pin()
        self.async_set_updated_data({**(self.data or {}), "ble_pairing_enabled": False})

    def _set_ble_state(self, mac: str, home: bool, rssi: int | None, fire_event: bool) -> None:
        data = dict(self.data or {})
        ble = {key: dict(value) for key, value in data.get("ble", {}).items()}
        previous_home = bool(ble.get(mac, {}).get("home"))
        ble[mac] = {
            "home": home,
            "rssi": rssi,
            "name": ble.get(mac, {}).get("name", mac),
        }
        data["ble"] = ble
        self.async_set_updated_data(data)
        if fire_event and home != previous_home and data.get("presence_ready", True):
            self.hass.bus.async_fire(
                EVENT_BLE_PRESENCE,
                {
                    "name": ble[mac]["name"],
                    "mac": mac,
                    "home": home,
                    "rssi": rssi,
                },
            )
