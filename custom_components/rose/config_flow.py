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
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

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
    SUBENTRY_TYPE_BLE,
    SUBENTRY_TYPE_CLIMATE,
    SUBENTRY_TYPE_LIGHT,
    SUBENTRY_TYPE_SENSOR,
    SUBENTRY_TYPE_MICROPHONE,
    SUBENTRY_TYPE_SPEAKER,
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
            **({SUBENTRY_TYPE_MICROPHONE: RoseMicrophoneFlow, SUBENTRY_TYPE_SPEAKER: RoseSpeakerFlow} if is_direct(config_entry) else {}),
            SUBENTRY_TYPE_BLE: RoseBleSubentryFlow,
            SUBENTRY_TYPE_CLIMATE: RoseClimateSubentryFlow,
            SUBENTRY_TYPE_LIGHT: RoseLightSubentryFlow,
            SUBENTRY_TYPE_SENSOR: RoseSensorSubentryFlow,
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
            return [s.data for s in self._old_entry.subentries.values() if s.subentry_type == subentry_type]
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


class RoseAudioFlow(config_entries.ConfigSubentryFlow):
    kind = SUBENTRY_TYPE_MICROPHONE

    async def _form(self, step, user_input=None, subentry=None):
        entry = self._get_entry()
        runtime = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        if not runtime:
            return self.async_abort(reason="cannot_connect")
        hardware = runtime["hardware"]
        others = audio_pins(entry, subentry.subentry_id if subentry else None)
        occupied = set(others.values())
        occupied.update(pin for config in entry.data.get(CONF_UARTS, {}).values() for pin in (config["tx_gpio"], config["rx_gpio"]))
        occupied.update(s.data["gpio"] for s in entry.subentries.values() if "gpio" in s.data)
        keys = AUDIO_PINS[:3] if self.kind == SUBENTRY_TYPE_MICROPHONE else AUDIO_PINS[3:]
        errors = {}
        if user_input is not None:
            if error := audio_pin_error(user_input, hardware, occupied):
                errors["base"] = error
            else:
                try:
                    await runtime["client"].configure_audio({**others, **user_input})
                except RoseApiError:
                    errors["base"] = "cannot_apply"
                else:
                    runtime["audio_configured"] = True
                    if subentry:
                        return self.async_update_and_abort(entry, subentry, data=user_input)
                    return self.async_create_entry(title="I2S microphone" if self.kind == SUBENTRY_TYPE_MICROPHONE else "I2S speaker", data=user_input, unique_id=self.kind)
        schema = {}
        for key in keys:
            choices = pin_choices(hardware, "input" if key == "rx_data" else "output")
            choices = {pin: label for pin, label in choices.items() if pin not in occupied}
            field = vol.Required(key, default=subentry.data[key]) if subentry else vol.Required(key)
            schema[field] = vol.In(choices)
        return self.async_show_form(step_id=step, data_schema=vol.Schema(schema), errors=errors)

    async def async_step_user(self, user_input=None):
        if any(s.subentry_type == self.kind for s in self._get_entry().subentries.values()):
            return self.async_abort(reason="already_configured")
        return await self._form("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._form("reconfigure", user_input, self._get_reconfigure_subentry())


class RoseMicrophoneFlow(RoseAudioFlow):
    pass


class RoseSpeakerFlow(RoseAudioFlow):
    kind = SUBENTRY_TYPE_SPEAKER


class RoseBleSubentryFlow(config_entries.ConfigSubentryFlow):
    def _existing_subentry(self):
        return next(
            (
                subentry
                for subentry in self._get_entry().subentries.values()
                if subentry.subentry_type == SUBENTRY_TYPE_BLE
            ),
            None,
        )

    async def _async_step_sync(self, user_input=None, subentry=None):
        entry = self._get_entry()
        selected = list((subentry.data if subentry else entry.options).get(CONF_BLE_DEVICES, []))
        errors = {}

        runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        client = runtime.get("client")
        try:
            known_devices = await client.ble_device_names() if client else {}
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
            data = {CONF_BLE_DEVICES: added if direct else [*selected, *[mac for mac in added if mac not in selected]]}
            if subentry is not None:
                return self.async_update_and_abort(entry, subentry, data=data)
            return self.async_create_entry(title="BLE devices", data=data, unique_id="ble_devices")

        selected_labels = [
            f"{known_devices.get(mac, mac)} ({mac})"
            for mac in selected
        ]
        return self.async_show_form(
            step_id="user" if subentry is None else "reconfigure",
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
        return await self._async_step_sync(user_input, self._existing_subentry())

    async def async_step_reconfigure(self, user_input=None):
        return await self._async_step_sync(user_input, self._get_reconfigure_subentry())


class RoseDeviceSubentryFlow(config_entries.ConfigSubentryFlow):
    def _hardware(self) -> dict:
        runtime = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        hardware = runtime.get("hardware", {})
        return hardware if isinstance(hardware, dict) else {}

    @staticmethod
    def _choices(values, current, label) -> dict[int, str]:
        choices = {int(value): label(int(value)) for value in values}
        if current is not None:
            current_value = int(current)
            choices.setdefault(current_value, label(current_value))
        return choices

    def _signal_gpio_choices(self, current=None) -> dict[int, str]:
        pins = self._hardware().get("pins", [])
        gpios = [
            pin["gpio"]
            for pin in pins
            if isinstance(pin, dict)
            and isinstance(pin.get("gpio"), int)
            and pin["gpio"] >= 0
            and not pin.get("reserved", False)
            and isinstance(pin.get("capabilities"), dict)
            and pin["capabilities"].get("signal", False)
        ]
        if not gpios and not is_direct(self._get_entry()):
            gpios = list(range(31))
        return self._choices(gpios, current, lambda gpio: f"GPIO {gpio}")

    def _uart_choices(self, current=None) -> dict[int, str]:
        if is_direct(self._get_entry()):
            return self._choices(self._get_entry().data.get(CONF_UARTS, {}), None, lambda uart: f"UART {uart}")
        capabilities = self._hardware().get("capabilities", {})
        uart_count = capabilities.get("uart_count", 0) if isinstance(capabilities, dict) else 0
        uart_ids = range(max(0, int(uart_count))) if uart_count else range(3)
        return self._choices(uart_ids, current, lambda uart_id: f"UART {uart_id}")

    def _gpio_in_use(self, gpio, excluded=None) -> bool:
        entry = self._get_entry()
        if not is_direct(entry):
            return False
        return gpio in audio_pins(entry).values() or any(
            gpio in (config["tx_gpio"], config["rx_gpio"]) for config in entry.data.get(CONF_UARTS, {}).values()
        ) or any(
            subentry is not excluded and subentry.data.get("gpio") == gpio
            for subentry in entry.subentries.values()
        )

    def _climate_settings_schema(self, current: dict, include_name: bool = False) -> vol.Schema:
        current_gpio = current.get("gpio", 4)
        current_repeat = current.get("repeat", 1)
        schema = {}
        if include_name:
            schema[vol.Required(CONF_NAME, default=current.get(CONF_NAME, ""))] = cv.string
        schema.update({
            vol.Required("gpio", default=current_gpio): vol.In(
                self._signal_gpio_choices(current_gpio)
            ),
            vol.Required("temperature", default=current.get("temperature", 26)): vol.All(
                vol.Coerce(float), vol.Range(min=16, max=31)
            ),
            vol.Required("repeat", default=current_repeat): vol.In(
                self._choices(range(1, 101), current_repeat, str)
            ),
            vol.Required("repeat_gap_us", default=current.get("repeat_gap_us", 0)): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=100000)
            ),
        })
        return vol.Schema(schema)

    def _light_schema(self, current: dict, include_key: bool) -> vol.Schema:
        schema = {}
        if include_key:
            schema[vol.Required(CONF_KEY, default="")] = cv.string
        choices = self._uart_choices(current.get("uart_id"))
        current_uart_id = current.get("uart_id", next(iter(choices), 1))
        schema.update(
            {
                vol.Required(CONF_NAME, default=current.get(CONF_NAME, "")): cv.string,
                vol.Required("uart_id", default=current_uart_id): vol.In(
                    choices
                ),
                vol.Required("on", default=current.get("on", "")): cv.string,
                vol.Required("off", default=current.get("off", "")): cv.string,
            }
        )
        return vol.Schema(schema)

    def _key_error(self, key: str) -> str | None:
        try:
            cv.slug(key)
        except vol.Invalid:
            return "invalid_key"
        if any(
            subentry.data.get(CONF_KEY) == key
            for subentry in self._get_entry().subentries.values()
        ):
            return "key_already_in_use"
        return None


class RoseClimateSubentryFlow(RoseDeviceSubentryFlow):
    def __init__(self) -> None:
        self._pending: dict | None = None

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            if error := self._key_error(user_input[CONF_KEY]):
                errors[CONF_KEY] = error
            else:
                self._pending = dict(user_input)
                return await self.async_step_protocol()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_KEY, default=""): cv.string,
                    vol.Required(CONF_NAME, default=""): cv.string,
                    vol.Required("protocol", default="tcl"): vol.In(CLIMATE_PROTOCOL_CHOICES),
                }
            ),
            errors=errors,
        )

    async def async_step_protocol(self, user_input=None):
        if self._pending is None:
            return await self.async_step_user()
        errors = {}
        if user_input is not None and self._gpio_in_use(user_input["gpio"]):
            errors["gpio"] = "pin_conflict"
        elif user_input is not None:
            data = {**self._pending, **user_input}
            return self.async_create_entry(
                title=data[CONF_NAME],
                data=data,
                unique_id=f"climate_{data[CONF_KEY]}",
            )
        return self.async_show_form(
            step_id="protocol",
            data_schema=self._climate_settings_schema({}),
            errors=errors,
            description_placeholders={
                "protocol": CLIMATE_PROTOCOL_CHOICES[self._pending["protocol"]]
            },
        )

    async def async_step_reconfigure(self, user_input=None):
        subentry = self._get_reconfigure_subentry()
        current = dict(subentry.data)
        errors = {}
        if user_input is not None and self._gpio_in_use(user_input["gpio"], subentry):
            errors["gpio"] = "pin_conflict"
        elif user_input is not None:
            data = {CONF_KEY: current[CONF_KEY], **user_input}
            return self.async_update_and_abort(
                self._get_entry(), subentry, title=data[CONF_NAME], data=data
            )
        schema = self._climate_settings_schema(current, include_name=True).extend(
            {vol.Required("protocol", default=current.get("protocol", "tcl")): vol.In(CLIMATE_PROTOCOL_CHOICES)}
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)


class RoseLightSubentryFlow(RoseDeviceSubentryFlow):
    async def async_step_user(self, user_input=None):
        if not self._uart_choices():
            return self.async_abort(reason="no_uart")
        if user_input is not None and is_direct(self._get_entry()):
            user_input = {"key": uuid4().hex, **user_input}
        errors = {}
        if user_input is not None:
            if error := self._key_error(user_input[CONF_KEY]):
                errors[CONF_KEY] = error
            else:
                try:
                    self._validate_commands(user_input)
                except ValueError:
                    errors["base"] = "invalid_hex"
                else:
                    return self.async_create_entry(
                        title=user_input[CONF_NAME],
                        data=user_input,
                        unique_id=f"light_{user_input[CONF_KEY]}",
                    )
        return self.async_show_form(
            step_id="user",
            data_schema=self._light_schema({}, include_key=not is_direct(self._get_entry())),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input=None):
        subentry = self._get_reconfigure_subentry()
        current = dict(subentry.data)
        errors = {}
        if user_input is not None:
            try:
                self._validate_commands(user_input)
            except ValueError:
                errors["base"] = "invalid_hex"
            else:
                data = {CONF_KEY: current[CONF_KEY], **user_input}
                return self.async_update_and_abort(
                    self._get_entry(), subentry, title=data[CONF_NAME], data=data
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._light_schema(current, include_key=False),
            errors=errors,
        )

    @staticmethod
    def _validate_commands(config):
        if any(not bytes.fromhex(config[key]) for key in ("on", "off")):
            raise ValueError("Empty UART command")


class RoseSensorSubentryFlow(RoseDeviceSubentryFlow):
    def _schema(self, current: dict) -> vol.Schema:
        current_gpio = current.get("gpio", 18)
        return vol.Schema(
            {
                vol.Required(CONF_NAME, default=current.get(CONF_NAME, "DHT11")): cv.string,
                vol.Required("model", default=current.get("model", "dht11")): vol.In(
                    {"dht11": "DHT11"}
                ),
                vol.Required("gpio", default=current_gpio): vol.In(
                    self._signal_gpio_choices(current_gpio)
                ),
            }
        )

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            key = f"{user_input['model']}_gpio{user_input['gpio']}"
            if self._gpio_in_use(user_input["gpio"]):
                errors["gpio"] = "pin_conflict"
            elif error := self._key_error(key):
                errors["base"] = error
            else:
                data = {CONF_KEY: key, **user_input}
                return self.async_create_entry(
                    title=data[CONF_NAME],
                    data=data,
                    unique_id=f"sensor_{key}",
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self._schema({}),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input=None):
        subentry = self._get_reconfigure_subentry()
        current = dict(subentry.data)
        errors = {}
        if user_input is not None and self._gpio_in_use(user_input["gpio"], subentry):
            errors["gpio"] = "pin_conflict"
        elif user_input is not None:
            data = {CONF_KEY: current[CONF_KEY], **user_input}
            return self.async_update_and_abort(
                self._get_entry(), subentry, title=data[CONF_NAME], data=data
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._schema(current),
            errors=errors,
        )

