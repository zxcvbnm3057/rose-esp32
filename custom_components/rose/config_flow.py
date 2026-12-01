"""UI configuration flows for Rose."""
from __future__ import annotations

from contextlib import asynccontextmanager
import re
from uuid import uuid4

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import RoseApiError, RoseClient
from .const import (
    CLIMATE_PROTOCOL_NAMES,
    CONF_BLE_DEVICES,
    CONF_HOST,
    CONF_KEY,
    CONF_PLATFORM_URL,
    CONF_PORT,
    CONF_TOKEN,
    CONF_UARTS,
    DEFAULT_PORT,
    DOMAIN,
    IO_DEVICE_TYPES,
    SUBENTRY_TYPE_BLE,
    SUBENTRY_TYPE_CLIMATE,
    SUBENTRY_TYPE_IO,
    SUBENTRY_TYPE_LIGHT,
    SUBENTRY_TYPE_SENSOR,
    SUBENTRY_TYPE_MICROPHONE,
    SUBENTRY_TYPE_SPEAKER,
    device_kind,
    is_direct,
)
from .direct_client import RoseDirectClient
from .ports import AUDIO_PINS, apply_uart_changes, audio_pin_error, audio_pins, binding_error, pin_choices, uart_ids

CLIMATE_PROTOCOL_CHOICES = {
    protocol: name
    for protocol, name in CLIMATE_PROTOCOL_NAMES.items()
}


async def _validate_platform(hass, url: str) -> None:
    client = RoseClient(async_get_clientsession(hass), url)
    await client.hardware_config()


class RoseConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._connection = {}
        self._hardware = {}
        self._device_id = None
        self._old_entry = None
        self._pending_uarts = {}
        self._remaining_uarts = []

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry):
        return {
            SUBENTRY_TYPE_BLE: RoseBleSubentryFlow,
            SUBENTRY_TYPE_IO: RoseIOFlow,
        }

    async def async_step_user(self, user_input=None):
        return await self._async_connection_step("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        if is_direct(entry):
            self._old_entry = entry
            return await self._async_connection_step("reconfigure", user_input)
        errors = {}
        if user_input is not None:
            url = user_input[CONF_PLATFORM_URL].rstrip("/")
            try:
                await _validate_platform(self.hass, url)
            except RoseApiError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_PLATFORM_URL: url},
                )
        return self.async_show_form(
            step_id="legacy_reconfigure",
            data_schema=vol.Schema(
                {vol.Required(CONF_PLATFORM_URL, default=entry.data[CONF_PLATFORM_URL]): str}
            ),
            errors=errors,
        )

    async def async_step_legacy_reconfigure(self, user_input=None):
        return await self.async_step_reconfigure(user_input)

    @asynccontextmanager
    async def _connected_client(self):
        entry = self._old_entry
        runtime = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {}) if entry else {}
        active = runtime.get("client")
        if active is not None and all(entry.data.get(key) == value for key, value in self._connection.items()):
            yield active
            return
        if active is not None:
            await active.stop()
        client = RoseDirectClient(
            self._connection[CONF_HOST], self._connection[CONF_PORT], self._connection[CONF_TOKEN],
            expected_id=self._device_id,
        )
        try:
            await client.start()
            yield client
        finally:
            await client.stop()
            if active is not None:
                await active.start()

    async def _async_connection_step(self, step_id, user_input):
        current = self._old_entry.data if self._old_entry else {}
        errors = {}
        if user_input is not None:
            self._connection = {
                **user_input,
                CONF_HOST: user_input[CONF_HOST].strip().lower(),
                CONF_TOKEN: user_input.get(CONF_TOKEN) or current.get(CONF_TOKEN, ""),
            }
            self._device_id = None
            if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]*\.?", self._connection[CONF_HOST]):
                errors[CONF_HOST] = "invalid_host"
            elif not re.fullmatch(r"[!-~]{1,64}", self._connection.get(CONF_TOKEN, "")):
                errors[CONF_TOKEN] = "invalid_token"
            else:
                for entry in self._async_current_entries():
                    if entry is not self._old_entry and is_direct(entry) and all(
                        entry.data.get(key) == self._connection[key] for key in (CONF_HOST, CONF_PORT)
                    ):
                        return self.async_abort(reason="already_configured")
                try:
                    async with self._connected_client() as client:
                        self._device_id = await client.identify()
                        self._hardware = await client.hardware_config()
                except RoseApiError:
                    errors["base"] = "cannot_connect"
                else:
                    if self._old_entry and self._old_entry.unique_id != self._device_id:
                        return self.async_abort(reason="wrong_device")
                    await self.async_set_unique_id(self._device_id)
                    if not self._old_entry:
                        self._abort_if_unique_id_configured()
                    return await self.async_step_uart_select()
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({
                vol.Required(CONF_HOST, default=current.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=current.get(CONF_PORT, DEFAULT_PORT)): cv.port,
                (vol.Optional(CONF_TOKEN) if current else vol.Required(CONF_TOKEN)): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }),
            errors=errors,
        )

    def _subentry_data(self, subentry_type):
        if self._old_entry:
            return [s.data for s in self._old_entry.subentries.values() if device_kind(s) == subentry_type]
        return []

    async def async_step_uart_select(self, user_input=None):
        previous = self._old_entry.data.get(CONF_UARTS, {}) if self._old_entry else {}
        choices = {str(uart): f"UART {uart}" for uart in uart_ids(self._hardware)}
        errors = {}
        if user_input is not None:
            selected = set(user_input[CONF_UARTS])
            if any(str(config["uart_id"]) not in selected for config in self._subentry_data(SUBENTRY_TYPE_LIGHT)):
                errors["base"] = "uart_in_use"
            else:
                self._pending_uarts = {}
                self._remaining_uarts = sorted(selected)
                return await self.async_step_uart_bind() if selected else await self._async_save_entry()
        return self.async_show_form(
            step_id="uart_select",
            data_schema=vol.Schema({vol.Required(CONF_UARTS, default=list(previous)): cv.multi_select(choices)}),
            errors=errors,
        )

    async def async_step_uart_bind(self, user_input=None):
        if not self._remaining_uarts:
            return await self.async_step_uart_select()
        uart = self._remaining_uarts[0]
        errors = {}
        if user_input is not None:
            reserved = {
                int(config["gpio"])
                for kind in (SUBENTRY_TYPE_CLIMATE, SUBENTRY_TYPE_SENSOR)
                for config in self._subentry_data(kind)
            }
            if self._old_entry:
                reserved.update(audio_pins(self._old_entry).values())
            proposed = {**self._pending_uarts, uart: user_input}
            if error := binding_error(proposed, self._hardware, reserved):
                errors["base"] = error
            else:
                self._pending_uarts = proposed
                self._remaining_uarts.pop(0)
                return await self.async_step_uart_bind() if self._remaining_uarts else await self._async_save_entry()
        old = self._old_entry.data.get(CONF_UARTS, {}).get(uart, {}) if self._old_entry else {}
        tx_choices = pin_choices(self._hardware, "output")
        rx_choices = pin_choices(self._hardware, "input")
        return self.async_show_form(
            step_id="uart_bind",
            description_placeholders={"uart": uart},
            data_schema=vol.Schema({
                vol.Required("tx_gpio", default=old.get("tx_gpio", next(iter(tx_choices), -1))): vol.In(tx_choices),
                vol.Required("rx_gpio", default=old.get("rx_gpio", next(reversed(rx_choices), -1))): vol.In(rx_choices),
                vol.Required("baudrate", default=old.get("baudrate", 115200)): vol.All(vol.Coerce(int), vol.Range(min=300, max=5000000)),
                vol.Required("data_bits", default=old.get("data_bits", 8)): vol.In({n: str(n) for n in range(5, 9)}),
                vol.Required("parity", default=old.get("parity", 0)): vol.In({0: "None", 1: "Even", 2: "Odd"}),
                vol.Required("stop_bits", default=old.get("stop_bits", 1)): vol.In({1: "1", 2: "2"}),
            }),
            errors=errors,
        )

    async def _async_save_entry(self):
        previous = self._old_entry.data.get(CONF_UARTS, {}) if self._old_entry else {}
        try:
            async with self._connected_client() as client:
                if await client.identify() != self._device_id:
                    return self.async_abort(reason="wrong_device")
                await apply_uart_changes(client, previous, self._pending_uarts)
        except RoseApiError:
            return self.async_abort(reason="apply_failed")
        data = {**self._connection, CONF_UARTS: self._pending_uarts}
        if self._old_entry:
            return self.async_update_reload_and_abort(self._old_entry, data_updates=data)
        return self.async_create_entry(title=self._connection[CONF_HOST], data=data)


class RoseSubentryFlow(config_entries.ConfigSubentryFlow):
    def _get_entry(self):
        return self.hass.config_entries.async_get_known_entry(self.handler[0])

    def _runtime(self):
        return self.hass.data.get(DOMAIN, {}).get(self.handler[0], {})


class RoseBleSubentryFlow(RoseSubentryFlow):
    def _existing_subentry(self):
        return next(
            (
                subentry
                for subentry in self._get_entry().subentries.values()
                if subentry.subentry_type == SUBENTRY_TYPE_BLE
            ),
            None,
        )

    async def _async_step_sync(self, step, user_input, subentry):
        entry = self._get_entry()
        selected = list((subentry.data if subentry else entry.options).get(CONF_BLE_DEVICES, []))
        errors = {}

        client = self._runtime().get("client")
        if client is None:
            return self.async_abort(reason="cannot_connect")
        try:
            known_devices = await client.ble_device_names()
        except RoseApiError:
            known_devices = {}
            errors["base"] = "cannot_connect"

        direct = is_direct(entry)
        available = {
            mac: f"{name} ({mac})" if name != mac else mac
            for mac, name in known_devices.items()
            if direct or mac not in selected
        }
        if direct:
            for mac in selected:
                available.setdefault(mac, mac)

        if user_input is not None and not errors:
            added = list(user_input.get(CONF_BLE_DEVICES, []))
            if set(added) - available.keys():
                errors[CONF_BLE_DEVICES] = "device_unavailable"
            elif not added and subentry is None and not selected:
                errors[CONF_BLE_DEVICES] = "no_devices_selected"
            else:
                data = {CONF_BLE_DEVICES: added if direct else [*selected, *added]}
                if subentry is not None:
                    return self.async_update_and_abort(entry, subentry, data=data)
                return self.async_create_entry(title="BLE devices", data=data, unique_id="ble_devices")

        selected_labels = [
            f"{known_devices.get(mac, mac)} ({mac})"
            for mac in selected
        ]
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_BLE_DEVICES, default=selected if direct else []): cv.multi_select(available),
                }
            ),
            errors=errors,
            description_placeholders={
                "selected_devices": ", ".join(selected_labels) or "None",
            },
        )

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            return await self.async_step_ble_select()
        return self.async_show_form(step_id="user", data_schema=vol.Schema({}))

    async def async_step_ble_select(self, user_input=None):
        return await self._async_step_sync("ble_select", user_input, self._existing_subentry())

    async def async_step_reconfigure(self, user_input=None):
        return await self._async_step_sync("reconfigure", user_input, self._get_reconfigure_subentry())


class RoseIOFlow(RoseSubentryFlow):
    _i2s_fields = ("bclk_gpio", "ws_gpio", "data_gpio")

    def __init__(self):
        self._bus = None
        self._pins = {}
        self._editing = None

    def _hardware(self) -> dict:
        return self._runtime().get("hardware", {})

    @property
    def _current(self):
        return self._editing.data if self._editing else {}

    def _occupied(self):
        entry = self._get_entry()
        if not is_direct(entry):
            return set()
        excluded_id = self._editing.subentry_id if self._editing else None
        return set(audio_pins(entry, excluded_id).values()) | {
            config[field]
            for config in entry.data.get(CONF_UARTS, {}).values()
            for field in ("tx_gpio", "rx_gpio")
        } | {
            subentry.data["gpio"]
            for subentry in entry.subentries.values()
            if subentry is not self._editing and "gpio" in subentry.data
        }

    def _device_types(self):
        if self._editing:
            return [device_kind(self._editing)]
        if self._bus != "i2s":
            return IO_DEVICE_TYPES[self._bus]
        configured = {device_kind(item) for item in self._get_entry().subentries.values()}
        return [kind for kind in IO_DEVICE_TYPES["i2s"] if kind not in configured]

    @staticmethod
    def _radio(options, translation_key):
        return SelectSelector(SelectSelectorConfig(
            options=list(options), mode=SelectSelectorMode.LIST, translation_key=translation_key,
        ))

    def _uart_choices(self):
        entry = self._get_entry()
        if is_direct(entry):
            return {
                int(port): f"UART {port} (TX GPIO {config['tx_gpio']}, RX GPIO {config['rx_gpio']})"
                for port, config in entry.data.get(CONF_UARTS, {}).items()
            }
        return {port: f"UART {port}" for port in uart_ids(self._hardware()) or range(3)}

    async def async_step_user(self, user_input=None):
        if not self._runtime():
            return self.async_abort(reason="cannot_connect")
        direct = is_direct(self._get_entry())
        buses = [bus for bus in IO_DEVICE_TYPES if direct or bus != "i2s"]
        errors = {}
        if user_input is not None:
            self._bus = user_input["bus"]
            if self._bus == "uart" and not self._uart_choices():
                errors["bus"] = "no_uart"
            elif not self._device_types():
                errors["bus"] = "already_configured"
            else:
                return await self.async_step_pins()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("bus"): self._radio(buses, "bus")}),
            errors=errors,
        )

    def _pin_fields(self):
        hardware = self._hardware()
        if self._bus == "uart":
            return {"uart_id": self._uart_choices()}
        if self._bus == "i2s":
            outputs = pin_choices(hardware, "output")
            # Until the device type is chosen, either audio data direction is valid.
            data_pins = outputs | pin_choices(hardware, "input")
            return {"bclk_gpio": outputs, "ws_gpio": outputs, "data_gpio": data_pins}
        choices = pin_choices(hardware, "signal")
        if not choices and not is_direct(self._get_entry()):
            choices = {pin: f"GPIO {pin}" for pin in range(31)}
        return {"gpio": choices}

    async def async_step_pins(self, user_input=None, error=None):
        fields = self._pin_fields()
        if self._bus != "uart":
            occupied = self._occupied()
            fields = {
                field: {pin: label for pin, label in choices.items() if pin not in occupied}
                for field, choices in fields.items()
            }
        if any(not choices for choices in fields.values()):
            return self.async_abort(reason="no_pins")
        if user_input is not None:
            if any(user_input[field] not in choices for field, choices in fields.items()):
                error = "invalid_pin"
            elif len(set(user_input.values())) != len(user_input):
                error = "pin_conflict"
            else:
                self._pins = dict(user_input)
                return await self.async_step_device()
        schema = {}
        for field, choices in fields.items():
            default = self._pins.get(field, self._current.get(field))
            marker = vol.Required(field, default=default) if default in choices else vol.Required(field)
            schema[marker] = vol.In(choices)
        return self.async_show_form(
            step_id="pins", data_schema=vol.Schema(schema), errors={"base": error} if error else {},
        )

    def _device_schema(self, types):
        current = self._current
        schema = {vol.Required("device_type", default=types[0]): self._radio(types, "device_type")}
        if self._bus == "i2s":
            return vol.Schema(schema)
        schema[vol.Required(CONF_NAME, default=current.get(CONF_NAME, "DHT11" if self._bus == "single_wire" else ""))] = vol.All(cv.string, str.strip, vol.Length(min=1))
        if self._bus == "infrared":
            schema.update({
                vol.Required("protocol", default=current.get("protocol", "tcl")): vol.In(CLIMATE_PROTOCOL_CHOICES),
                vol.Required("temperature", default=current.get("temperature", 26)): vol.All(vol.Coerce(float), vol.Range(min=16, max=31)),
                vol.Required("repeat", default=current.get("repeat", 1)): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
                vol.Required("repeat_gap_us", default=current.get("repeat_gap_us", 0)): vol.All(vol.Coerce(int), vol.Range(min=0, max=100000)),
            })
        elif self._bus == "uart":
            for command in ("on", "off"):
                schema[vol.Required(command, default=current.get(command, ""))] = cv.string
        return vol.Schema(schema)

    async def async_step_device(self, user_input=None):
        types = self._device_types()
        if not types:
            return self.async_abort(reason="already_configured")
        errors = {}
        if user_input is not None:
            kind = user_input["device_type"]
            if kind not in types:
                errors["device_type"] = "already_configured"
            elif self._bus == "i2s":
                return await self._save_audio(kind)
            elif self._bus == "uart" and self._pins["uart_id"] not in self._uart_choices():
                return await self.async_step_pins(error="invalid_pin")
            elif self._bus != "uart" and self._pins["gpio"] in self._occupied():
                return await self.async_step_pins(error="pin_conflict")
            else:
                if self._bus == "uart":
                    for command in ("on", "off"):
                        try:
                            if not bytes.fromhex(user_input[command]):
                                raise ValueError
                        except ValueError:
                            errors[command] = "invalid_hex"
                if not errors:
                    data = self._pins | user_input
                    if kind == SUBENTRY_TYPE_SENSOR:
                        data["model"] = "dht11"
                    key = self._current[CONF_KEY] if self._editing else uuid4().hex
                    return self._save(data[CONF_NAME], data | {CONF_KEY: key}, f"{kind}_{key}")
        return self.async_show_form(step_id="device", data_schema=self._device_schema(types), errors=errors)

    async def _save_audio(self, kind):
        runtime = self._runtime()
        if not runtime:
            return self.async_abort(reason="cannot_connect")
        microphone = kind == SUBENTRY_TYPE_MICROPHONE
        keys = AUDIO_PINS[:3] if microphone else AUDIO_PINS[3:]
        pins = {key: self._pins[field] for key, field in zip(keys, self._i2s_fields)}
        if error := audio_pin_error(pins, self._hardware(), self._occupied()):
            return await self.async_step_pins(error=error)
        excluded_id = self._editing.subentry_id if self._editing else None
        try:
            await runtime["client"].configure_audio(audio_pins(self._get_entry(), excluded_id) | pins)
        except RoseApiError:
            return await self.async_step_pins(error="cannot_apply")
        runtime["audio_configured"] = True
        title = "I2S microphone" if microphone else "I2S speaker"
        return self._save(title, pins | {"device_type": kind}, kind)

    def _save(self, title, data, unique_id):
        data = data | {"bus": self._bus}
        if self._editing:
            return self.async_update_and_abort(self._get_entry(), self._editing, title=title, data=data)
        return self.async_create_entry(title=title, data=data, unique_id=unique_id)

    async def async_step_reconfigure(self, user_input=None):
        if not self._runtime():
            return self.async_abort(reason="cannot_connect")
        self._editing = self._get_reconfigure_subentry()
        self._bus = self._current["bus"]
        if self._bus == "i2s":
            keys = AUDIO_PINS[:3] if device_kind(self._editing) == SUBENTRY_TYPE_MICROPHONE else AUDIO_PINS[3:]
            self._pins = {field: self._current[key] for field, key in zip(self._i2s_fields, keys)}
        return await self.async_step_pins()

