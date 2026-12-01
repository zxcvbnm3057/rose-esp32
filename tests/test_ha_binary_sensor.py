"""Regression tests for Home Assistant BLE online sensors."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types


class FakeCoordinatorEntity:
    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator

    @property
    def available(self):
        return True


class FakeBinarySensorEntity:
    pass


def load_binary_sensor_module(monkeypatch):
    homeassistant = types.ModuleType("homeassistant")
    components = types.ModuleType("homeassistant.components")
    binary_sensor = types.ModuleType("homeassistant.components.binary_sensor")
    helpers = types.ModuleType("homeassistant.helpers")
    update_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")
    binary_sensor.BinarySensorDeviceClass = types.SimpleNamespace(CONNECTIVITY="connectivity", PRESENCE="presence")
    binary_sensor.BinarySensorEntity = FakeBinarySensorEntity
    update_coordinator.CoordinatorEntity = FakeCoordinatorEntity

    rose_package = types.ModuleType("custom_components.rose")
    rose_package.__path__ = [str(Path(__file__).parents[1] / "custom_components" / "rose")]
    monkeypatch.delitem(sys.modules, "custom_components.rose.const", raising=False)

    modules = {
        "homeassistant": homeassistant,
        "homeassistant.components": components,
        "homeassistant.components.binary_sensor": binary_sensor,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.update_coordinator": update_coordinator,
        "custom_components.rose": rose_package,
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    module_path = Path(__file__).parents[1] / "custom_components" / "rose" / "binary_sensor.py"
    spec = importlib.util.spec_from_file_location("custom_components.rose.binary_sensor", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ble_online_sensor_reflects_presence_and_device(monkeypatch):
    module = load_binary_sensor_module(monkeypatch)
    coordinator = types.SimpleNamespace(
        data={
            "connected": True,
            "ble": {
                "aa:bb:cc:dd:ee:ff": {
                    "home": True,
                    "name": "Phone",
                }
            },
        }
    )

    sensor = module.RoseBleOnlineSensor(coordinator, "aa:bb:cc:dd:ee:ff")

    assert sensor.is_on is True
    assert sensor.available is True
    assert sensor._attr_unique_id == "rose_ble_aabbccddeeff_online"
    assert sensor.device_info["identifiers"] == {("rose", "ble_aa:bb:cc:dd:ee:ff")}
    assert sensor.device_info["name"] == "Phone"

    coordinator.data["ble"]["aa:bb:cc:dd:ee:ff"]["home"] = False
    assert sensor.is_on is False

    coordinator.data["connected"] = False
    assert sensor.available is False


def test_setup_creates_sensors_only_for_selected_ble_devices(monkeypatch):
    module = load_binary_sensor_module(monkeypatch)
    coordinator = types.SimpleNamespace(data={"connected": True, "ble": {}})
    entry = types.SimpleNamespace(
        entry_id="entry",
        subentries={
            "ble-sync": types.SimpleNamespace(
                subentry_type="ble",
                data={"ble_devices": ["aa:bb:cc:dd:ee:ff"]},
            ),
            "light": types.SimpleNamespace(subentry_type="light", data={}),
        },
    )
    hass = types.SimpleNamespace(data={"rose": {"entry": {"coordinator": coordinator}}})
    additions = []

    def add_entities(entities, config_subentry_id=None):
        additions.append((list(entities), config_subentry_id))

    asyncio.run(module.async_setup_entry(hass, entry, add_entities))

    assert len(additions) == 2
    assert isinstance(additions[0][0][0], module.RoseConnectionSensor)
    assert additions[0][1] is None
    assert [entity._mac for entity in additions[1][0]] == ["aa:bb:cc:dd:ee:ff"]
    assert additions[1][1] == "ble-sync"


def test_direct_connection_sensor_belongs_to_board_subentry(monkeypatch):
    module = load_binary_sensor_module(monkeypatch)
    entry = types.SimpleNamespace(
        entry_id="entry", unique_id="esp", title="Living room", data={"host": "rose.local"},
        subentries={"board-id": types.SimpleNamespace(subentry_type="board", data={})},
    )
    coordinator = types.SimpleNamespace(data={"connected": True})
    hass = types.SimpleNamespace(data={"rose": {"entry": {"coordinator": coordinator}}})
    additions = []

    def add_entities(entities, *, config_subentry_id):
        additions.extend((entity, config_subentry_id) for entity in entities)

    asyncio.run(module.async_setup_entry(hass, entry, add_entities))

    [(sensor, subentry_id)] = additions
    assert subentry_id == "board-id"
    assert sensor._attr_unique_id == "esp_rose_platform_connection"
    assert sensor.device_info["identifiers"] == {("rose", "esp_platform")}