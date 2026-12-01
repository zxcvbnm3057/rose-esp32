"""Regression tests for the BLE and IO subentry wizards."""
import asyncio
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol


@pytest.fixture
def rose_flow(monkeypatch):
    class Flow:
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__()

        def async_show_form(self, **result):
            return result

        def async_create_entry(self, **result):
            return result

        def async_abort(self, **result):
            return result

        def async_update_and_abort(self, entry, subentry, **result):
            return {**result, "subentry_id": subentry.subentry_id}

        def _get_reconfigure_subentry(self):
            return self._get_entry().subentries[self.context["subentry_id"]]

    class Select:
        def __init__(self, config):
            self.config = config

        def __call__(self, value):
            return vol.In(self.config["options"])(value)

    def stub(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    entries = stub("homeassistant.config_entries", ConfigFlow=Flow, ConfigSubentryFlow=Flow)
    stub("homeassistant", config_entries=entries, __path__=[])
    stub("homeassistant.const", CONF_NAME="name")
    stub("homeassistant.core", callback=lambda func: func)
    cv = stub("homeassistant.helpers.config_validation", string=str, multi_select=lambda choices: [vol.In(choices)])
    stub("homeassistant.helpers", config_validation=cv, __path__=[])
    stub("homeassistant.helpers.aiohttp_client", async_get_clientsession=None)
    stub("homeassistant.helpers.selector", SelectSelector=Select, SelectSelectorConfig=dict,
         SelectSelectorMode=SimpleNamespace(LIST="list"), TextSelector=None, TextSelectorConfig=None,
         TextSelectorType=None)
    stub("custom_components.rose", __path__=[str(Path(__file__).parents[1] / "custom_components" / "rose")])
    stub("custom_components.rose.client", RoseApiError=RuntimeError, RoseClient=None)
    stub("custom_components.rose.direct_client", RoseDirectClient=None)
    for name in ("const", "config_flow", "ports"):
        monkeypatch.delitem(sys.modules, f"custom_components.rose.{name}", raising=False)
    module = importlib.import_module("custom_components.rose.config_flow")
    yield module
    for name in ("const", "config_flow", "ports"):
        sys.modules.pop(f"custom_components.rose.{name}", None)


def make_flow(module, kind, data=None, subentries=None):
    entry = SimpleNamespace(entry_id="board", data=data or {"host": "rose.local"},
                            subentries=subentries or {}, options={})
    client = SimpleNamespace(ble_device_names=AsyncMock(return_value={"aa:bb": "Phone"}),
                             configure_audio=AsyncMock(), configure_uart=AsyncMock(), unbind_uart=AsyncMock(),
                             configure_signal_gpio=AsyncMock())
    hardware = {"pins": [{"gpio": pin, "capabilities": {"input": True, "output": pin != 6, "signal": True}}
                         for pin in (4, 5, 6, 7, 8, 9)], "capabilities": {"uart_count": 2}}
    flow = module.RoseConfigFlow.async_get_supported_subentry_types(entry)[kind]()
    flow.handler = (entry.entry_id, kind)
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(async_get_known_entry=lambda _: entry),
                                data={"rose": {"board": {"client": client, "hardware": hardware,
                                                          "uart_bindings": {}, "signal_gpios": set()}}})
    return flow, client


def test_uart_configures_pins_in_wizard_and_validates_device_details(rose_flow):
    flow, client = make_flow(rose_flow, "io")

    async def run():
        protocol = await flow.async_step_user()
        selector = protocol["data_schema"].schema["bus"]
        assert selector.config["mode"] == "list"
        assert set(selector.config["options"]) == {"uart", "infrared", "i2s", "single_wire"}
        pins = await flow.async_step_user({"bus": "uart"})
        assert pins["step_id"] == "pins"
        assert pins["data_schema"].schema["uart_id"].container == {1: "UART 1"}
        device = await flow.async_step_pins(pins["data_schema"]({"uart_id": 1, "tx_gpio": 4, "rx_gpio": 5}))
        assert device["step_id"] == "device"
        data = device["data_schema"]({"name": "Desk", "on": "01", "off": "invalid"})
        assert (await flow.async_step_device(data))["errors"] == {"off": "invalid_hex"}
        client.configure_uart.assert_not_awaited()
        result = await flow.async_step_device(data | {"off": "00"})
        client.configure_uart.assert_awaited_once_with(1, tx_gpio=4, rx_gpio=5, baudrate=115200, data_bits=8, parity=0, stop_bits=1)
        assert result["data"]["uart_id"] == 1
        assert result["data"]["device_type"] == "light"
        assert result["unique_id"] == f"light_{result['data']['key']}"

    asyncio.run(run())


def test_i2s_creates_one_satellite_with_both_audio_directions(rose_flow):
    flow, client = make_flow(rose_flow, "io")

    async def run():
        form = await flow.async_step_user({"bus": "i2s"})
        pins = {"rx_bclk": 4, "rx_ws": 5, "rx_data": 6, "tx_bclk": 7, "tx_ws": 8, "tx_data": 9}
        assert 6 not in form["data_schema"].schema["tx_data"].container
        assert (await flow.async_step_pins(pins | {"tx_data": 5}))["errors"] == {"base": "pin_conflict"}
        device = await flow.async_step_pins(pins)
        assert device["step_id"] == "device"
        client.configure_audio.assert_not_awaited()
        result = await flow.async_step_device(device["data_schema"]({}))
        client.configure_audio.assert_awaited_once_with(pins)
        assert result["unique_id"] == "satellite"

    asyncio.run(run())


def test_reconfigure_keeps_original_device_key_and_reserves_other_pins(rose_flow):
    existing = SimpleNamespace(subentry_id="ac", subentry_type="io", data={
        "bus": "infrared", "device_type": "climate", "key": "living_room", "gpio": 4,
        "name": "Air conditioner", "protocol": "tcl",
    })
    other = SimpleNamespace(subentry_id="sensor", subentry_type="io", data={
        "bus": "single_wire", "device_type": "sensor", "key": "sensor", "gpio": 5,
    })
    flow, _ = make_flow(rose_flow, "io", subentries={"ac": existing, "sensor": other})
    flow.context = {"subentry_id": "ac"}

    async def run():
        pins = await flow.async_step_reconfigure()
        assert pins["data_schema"]({}) == {"gpio": 4}
        assert (await flow.async_step_pins({"gpio": 5}))["errors"] == {"base": "invalid_pin"}
        device = await flow.async_step_pins({"gpio": 7})
        result = await flow.async_step_device(device["data_schema"]({"name": "Living room AC"}))
        assert result["subentry_id"] == "ac"
        assert result["data"]["key"] == "living_room"
        assert result["data"]["gpio"] == 7

    asyncio.run(run())


def test_legacy_ble_add_still_updates_tracking_selection(rose_flow):
    existing = SimpleNamespace(subentry_id="ble", subentry_type="ble", data={"ble_devices": ["cc:dd"]})
    flow, client = make_flow(rose_flow, "ble", {"platform_url": "http://rose.local"}, subentries={"ble": existing})

    async def run():
        assert (await flow.async_step_user())["step_id"] == "user"
        client.ble_device_names.assert_not_awaited()
        assert (await flow.async_step_user({}))["step_id"] == "ble_select"
        assert await flow.async_step_ble_select({"ble_devices": ["aa:bb"]}) == {
            "subentry_id": "ble", "data": {"ble_devices": ["cc:dd", "aa:bb"]},
        }

    asyncio.run(run())


def test_direct_ble_refresh_uses_bonds_not_discovery(rose_flow):
    flow, client = make_flow(rose_flow, "ble")
    coordinator = SimpleNamespace(data={}, last_update_success=True)
    coordinator.async_refresh = AsyncMock()
    flow._runtime()["coordinator"] = coordinator

    async def run():
        assert (await flow.async_step_user())["step_id"] == "bond_sync"
        assert await flow.async_step_bond_sync({}) == {"reason": "bonds_unavailable"}
        coordinator.data = {"ble_bonds": set()}
        assert await flow.async_step_bond_sync({}) == {"reason": "bonds_synced"}
        client.ble_device_names.assert_not_awaited()

    asyncio.run(run())
