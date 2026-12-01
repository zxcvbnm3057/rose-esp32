"""Regression tests for Rose config subentry device grouping."""
import importlib.util
from pathlib import Path
import sys
import types

import pytest


def load_device_groups(monkeypatch):
    rose_package = types.ModuleType("custom_components.rose")
    rose_package.__path__ = [str(Path(__file__).parents[1] / "custom_components" / "rose")]
    monkeypatch.delitem(sys.modules, "custom_components.rose.const", raising=False)
    monkeypatch.setitem(sys.modules, "custom_components.rose", rose_package)

    module_path = Path(__file__).parents[1] / "custom_components" / "rose" / "device_groups.py"
    spec = importlib.util.spec_from_file_location("custom_components.rose.device_groups", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_subentries_create_distinct_device_groups(monkeypatch):
    module = load_device_groups(monkeypatch)
    entry = types.SimpleNamespace(
        subentries={
            "climate-sub": types.SimpleNamespace(
                subentry_type="climate",
                data={"key": "living_room", "name": "Living room AC", "protocol": "tcl"},
            ),
            "light-sub": types.SimpleNamespace(
                subentry_type="io",
                data={"device_type": "light", "key": "desk", "name": "Desk light"},
            ),
            "ble-sub": types.SimpleNamespace(
                subentry_type="ble",
                data={"ble_devices": ["aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"]},
            ),
        }
    )

    specs = module.device_group_specs(
        entry,
        {"aa:bb:cc:dd:ee:ff": {"name": "Phone"}},
    )

    assert [(spec["subentry_id"], spec["identifier"]) for spec in specs] == [
        ("climate-sub", ("rose", "climate_living_room")),
        ("light-sub", ("rose", "light_desk")),
        ("ble-sub", ("rose", "ble_aa:bb:cc:dd:ee:ff")),
        ("ble-sub", ("rose", "ble_11:22:33:44:55:66")),
    ]
    assert all(spec["identifier"] != ("rose", "platform") for spec in specs)
    assert specs[2]["connection"] == ("bluetooth", "aa:bb:cc:dd:ee:ff")
    assert specs[2]["name"] == "Phone"


def test_registry_specs_do_not_require_device_entry_subentry_attribute(monkeypatch):
    module = load_device_groups(monkeypatch)

    class Ha2026DeviceEntry:
        def __init__(self, device_id):
            self.id = device_id

    class Registry:
        def __init__(self):
            self.calls = []

        def async_get_or_create(self, **kwargs):
            self.calls.append(kwargs)
            return Ha2026DeviceEntry(f"device-{len(self.calls)}")

    registry = Registry()
    entry = types.SimpleNamespace(
        entry_id="entry",
        subentries={
            "light-sub": types.SimpleNamespace(
                subentry_type="light",
                data={"key": "desk", "name": "Desk light"},
            )
        },
    )

    module.prepare_device_registry(registry, entry, {})

    assert len(registry.calls) == 2
    assert registry.calls[0]["identifiers"] == {("rose", "platform")}
    assert "config_subentry_id" not in registry.calls[0]
    assert registry.calls[1]["config_subentry_id"] == "light-sub"
    assert registry.calls[1]["via_device"] == ("rose", "platform")


def test_direct_boards_do_not_merge_same_ble_peer(monkeypatch):
    module = load_device_groups(monkeypatch)
    entries = [types.SimpleNamespace(data={"host": "rose.local"}, unique_id=mac, subentries={
        "ble": types.SimpleNamespace(subentry_type="ble", data={"ble_devices": ["aa:bb:cc:dd:ee:ff"]}),
    }) for mac in ("001122334455", "001122334466")]
    first, second = [module.device_group_specs(entry, {})[0] for entry in entries]
    assert first["identifier"] != second["identifier"]
    assert "connection" not in first and "connection" not in second


def test_direct_ble_controller_is_registered_without_paired_devices(monkeypatch):
    module = load_device_groups(monkeypatch)
    calls = []
    registry = types.SimpleNamespace(async_get_or_create=lambda **kwargs: calls.append(kwargs))
    entry = types.SimpleNamespace(
        entry_id="entry", unique_id="board", title="Living room ESP32", data={"host": "rose.local"},
        subentries={"ble-id": types.SimpleNamespace(subentry_id="ble-id", subentry_type="ble", data={"ble_devices": []})},
    )

    module.prepare_device_registry(registry, entry, {})

    board, controller = calls
    assert board["identifiers"] == {("rose", "board_platform")}
    assert "config_subentry_id" not in board
    assert controller["identifiers"] == {("rose", "board_bluetooth_controller")}
    assert controller["config_subentry_id"] == "ble-id"
    assert controller["via_device"] == ("rose", "board_platform")


@pytest.mark.parametrize("modern", [False, True])
def test_existing_board_moves_to_subentry_without_changing_device_id(monkeypatch, modern):
    module = load_device_groups(monkeypatch)
    entry = types.SimpleNamespace(
        entry_id="entry", unique_id="esp", title="Living room", data={"host": "rose.local"},
        subentries={
            "board-id": types.SimpleNamespace(subentry_type="board", data={}),
            "ble-id": types.SimpleNamespace(subentry_id="ble-id", subentry_type="ble", data={}),
        },
    )
    device = types.SimpleNamespace(id="existing-device")
    moves, registrations = [], []
    registry = types.SimpleNamespace(
        async_update_device=lambda device_id, **kwargs: moves.append((device_id, kwargs)),
        async_get_or_create=lambda **kwargs: registrations.append(kwargs),
    )
    if modern:
        device.config_subentry_id = None

        def lookup(identifier, *, config_entry_id):
            assert identifier == ("rose", "esp_platform") and config_entry_id == "entry"
            return device

        registry.async_get_device_by_identifier = lookup
        expected = {"new_config_subentry_id": "board-id"}
    else:
        device.config_entries_subentries = {"entry": {None}}
        registry.async_get_device = lambda **kwargs: device
        expected = {
            "add_config_entry_id": "entry", "add_config_subentry_id": "board-id",
            "remove_config_entry_id": "entry", "remove_config_subentry_id": None,
        }

    module.prepare_device_registry(registry, entry, {})

    assert moves == [("existing-device", expected)]
    assert registrations[0]["identifiers"] == {("rose", "esp_platform")}
    assert registrations[0]["config_subentry_id"] == "board-id"
    assert registrations[1]["config_subentry_id"] == "ble-id"