"""Regression tests for Home Assistant BLE object synchronization."""
import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

MODULE_PATH = Path(__file__).parents[1] / "custom_components" / "rose" / "ble_state.py"
spec = importlib.util.spec_from_file_location("rose_ble_state", MODULE_PATH)
assert spec and spec.loader
rose_ble_state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rose_ble_state)

merge_ble_devices = rose_ble_state.merge_ble_devices


def test_in_range_snapshot_creates_object_without_status_gate():
    result = merge_ble_devices(
        {},
        {},
        [{"mac": "AA-BB-CC-DD-EE-FF", "rssi": -45}],
    )

    assert result == {
        "aa:bb:cc:dd:ee:ff": {
            "home": True,
            "rssi": -45,
            "name": "aa:bb:cc:dd:ee:ff",
        }
    }


def test_named_device_creates_offline_object_without_snapshot():
    result = merge_ble_devices(
        {},
        {"AA:BB:CC:DD:EE:FF": "Phone"},
        [],
    )

    assert result == {
        "aa:bb:cc:dd:ee:ff": {
            "home": False,
            "rssi": None,
            "name": "Phone",
        }
    }


@pytest.mark.parametrize(
    ("event", "direct", "reads"),
    [
        ({"type": "ble_pairing_disabled"}, True, 1),
        ({"type": "ble_status", "pairing_enabled": False}, True, 0),
        ({"type": "ble_pairing_disabled"}, False, 0),
    ],
)
def test_pairing_closed_refreshes_direct_bonds(monkeypatch, event, direct, reads):
    package = ModuleType("rose_ble_test")
    package.__path__ = [str(MODULE_PATH.parent)]
    monkeypatch.setitem(sys.modules, package.__name__, package)

    class FakeCoordinator:
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, hass, **kwargs):
            self.hass = hass
            self.data = {"connected": True, "ble_pairing_enabled": True}

        def async_set_updated_data(self, data):
            self.data = data

        async def async_request_refresh(self):
            self.async_set_updated_data(await self._async_update_data())

    ha_coordinator = ModuleType("homeassistant.helpers.update_coordinator")
    ha_coordinator.DataUpdateCoordinator = FakeCoordinator
    ha_coordinator.UpdateFailed = RuntimeError
    monkeypatch.setitem(sys.modules, ha_coordinator.__name__, ha_coordinator)
    legacy_client = ModuleType("rose_ble_test.client")
    legacy_client.RoseApiError = RuntimeError
    legacy_client.RoseClient = object
    monkeypatch.setitem(sys.modules, legacy_client.__name__, legacy_client)
    from rose_ble_test.coordinator import RoseCoordinator

    bonds = {"aa:bb:cc:dd:ee:ff"}
    client = SimpleNamespace(
        device_status=AsyncMock(return_value={"connected": True, "ble_pairing_enabled": False}),
        ble_device_names=AsyncMock(return_value={}),
        ble_in_range=AsyncMock(return_value=[]),
    )
    read_bonds = AsyncMock(return_value=bonds)
    if direct:
        client.ble_bonds = read_bonds
    coordinator = RoseCoordinator(SimpleNamespace(async_create_task=asyncio.run), client)

    coordinator._handle_ble_event(event)

    assert coordinator.data["ble_pairing_enabled"] is False
    assert read_bonds.await_count == reads
    assert coordinator.data.get("ble_bonds") == (bonds if reads else None)