"""Regression tests for board-scoped audio pin assignments."""
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace


def load_ports(monkeypatch):
    package = ModuleType("custom_components.rose")
    package.__path__ = [str(Path(__file__).parents[1] / "custom_components" / "rose")]
    client = ModuleType("custom_components.rose.client")
    client.RoseApiError = RuntimeError
    monkeypatch.setitem(sys.modules, package.__name__, package)
    monkeypatch.setitem(sys.modules, client.__name__, client)
    path = Path(__file__).parents[1] / "custom_components" / "rose" / "ports.py"
    spec = importlib.util.spec_from_file_location("custom_components.rose.ports", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_audio_pins_are_scoped_and_allow_one_direction(monkeypatch):
    ports = load_ports(monkeypatch)
    microphone = {"rx_bclk": 4, "rx_ws": 5, "rx_data": 6}
    speaker = {"tx_bclk": 7, "tx_ws": 8, "tx_data": 9}
    entry = SimpleNamespace(subentries={
        "mic": SimpleNamespace(subentry_type="microphone", data=microphone),
        "speaker": SimpleNamespace(subentry_type="io", data={**speaker, "device_type": "speaker"}),
        "other": SimpleNamespace(subentry_type="sensor", data={"gpio": 10}),
    })
    assert ports.audio_pins(entry) == microphone | speaker
    assert ports.audio_pins(entry, "mic") == speaker
    assert not ports.audio_pins(SimpleNamespace(subentries={}))


def test_audio_rejects_shared_pins_and_invalid_output(monkeypatch):
    ports = load_ports(monkeypatch)
    hardware = {"pins": [
        {"gpio": pin, "capabilities": {"input": True, "output": pin != 6}}
        for pin in (4, 5, 6)
    ]}
    mic = {"rx_bclk": 4, "rx_ws": 5, "rx_data": 6}
    assert ports.audio_pin_error(mic, hardware, set()) is None
    assert ports.audio_pin_error(mic, hardware, {5}) == "pin_conflict"
    assert ports.audio_pin_error({**mic, "rx_ws": 4}, hardware, set()) == "pin_conflict"
    assert ports.audio_pin_error({"tx_bclk": 4, "tx_ws": 5, "tx_data": 6}, hardware, set()) == "invalid_pin"
