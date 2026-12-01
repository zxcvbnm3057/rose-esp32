"""Validate and apply the UART bindings owned by an ESP32 entry."""
from __future__ import annotations

import logging

from .const import CONF_UARTS, DEVICE_TYPE_SATELLITE, SUBENTRY_TYPE_LIGHT, SUBENTRY_TYPE_MICROPHONE, SUBENTRY_TYPE_SPEAKER, device_kind

LOGGER = logging.getLogger(__name__)

AUDIO_PINS = ("rx_bclk", "rx_ws", "rx_data", "tx_bclk", "tx_ws", "tx_data")
UART_FIELDS = ("tx_gpio", "rx_gpio", "baudrate", "data_bits", "parity", "stop_bits")


def audio_pin_error(config, hardware, occupied):
    pins = list(config.values())
    if len(set(pins)) != len(pins) or set(pins) & set(occupied):
        return "pin_conflict"
    if any(pin not in pin_choices(hardware, "input" if key == "rx_data" else "output") for key, pin in config.items()):
        return "invalid_pin"
    return None


def audio_pins(entry, excluded=None):
    return {
        key: value for subentry_id, subentry in entry.subentries.items()
        if subentry_id != excluded and device_kind(subentry) in (DEVICE_TYPE_SATELLITE, SUBENTRY_TYPE_MICROPHONE, SUBENTRY_TYPE_SPEAKER)
        for key, value in subentry.data.items() if key in AUDIO_PINS
    }


def uart_bindings(entry):
    bindings = dict(entry.data.get(CONF_UARTS, {}))
    for subentry in entry.subentries.values():
        if device_kind(subentry) == SUBENTRY_TYPE_LIGHT and all(field in subentry.data for field in UART_FIELDS):
            bindings[str(subentry.data["uart_id"])] = {field: subentry.data[field] for field in UART_FIELDS}
    return bindings


def pin_choices(hardware: dict, capability: str) -> dict[int, str]:
    return {
        pin["gpio"]: f"GPIO {pin['gpio']}"
        for pin in hardware.get("pins", [])
        if pin["gpio"] >= 0 and not pin.get("reserved") and pin.get("capabilities", {}).get(capability)
    }


def uart_ids(hardware: dict) -> range:
    return range(hardware.get("capabilities", {}).get("uart_count", 0))


def binding_error(bindings: dict, hardware: dict, reserved: set[int]) -> str | None:
    tx_choices, rx_choices = pin_choices(hardware, "output"), pin_choices(hardware, "input")
    used = set(reserved)
    for uart, config in bindings.items():
        tx, rx = config["tx_gpio"], config["rx_gpio"]
        if int(uart) not in uart_ids(hardware) or tx not in tx_choices or rx not in rx_choices:
            return "invalid_pin"
        if tx == rx or used.intersection((tx, rx)):
            return "pin_conflict"
        used.update((tx, rx))
    return None


async def apply_uart_changes(client, previous: dict, desired: dict) -> None:
    from .client import RoseApiError

    changed = sorted(key for key in previous.keys() | desired.keys() if previous.get(key) != desired.get(key))
    removed = []
    attempted = []
    try:
        for key in changed:
            if key in previous:
                await client.unbind_uart(int(key))
                removed.append(key)
        for key in changed:
            if key in desired:
                attempted.append(key)
                await client.configure_uart(int(key), **desired[key])
    except RoseApiError:
        for key in reversed(attempted):
            try:
                await client.unbind_uart(int(key))
            except RoseApiError:
                LOGGER.warning("Could not release UART %s during rollback", key)
        for key in removed:
            try:
                await client.configure_uart(int(key), **previous[key])
            except RoseApiError:
                LOGGER.warning("Could not restore UART %s during rollback", key)
        raise
