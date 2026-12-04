"""Signal-backed Rose sensor entities."""
from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfTemperature
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .client import RoseApiError
from .binary_sensor import RoseBleOnlineSensor
from .const import (
    CONF_BLE_DEVICES, DOMAIN, SUBENTRY_TYPE_BLE, SUBENTRY_TYPE_SENSOR, configured_subentries,
    ble_controller_device_info, ble_subentry, gateway_identifier, is_direct, scoped_id,
    satellite_device_info, satellite_subentry_id,
)
from .ports import AUDIO_PINS, audio_pins
from .protocols.dht11 import DHT11_START_SIGNAL, Dht11DecodeError, decode_dht11_signal

LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    if is_direct(entry):
        if (satellite_id := satellite_subentry_id(entry)) and set(AUDIO_PINS) <= audio_pins(entry).keys():
            async_add_entities(
                [RoseAudioDiagnostic(runtime, entry, key) for key in ("microphone_level", "wake_word_test")],
                config_subentry_id=satellite_id,
            )
        async_add_entities(
            [RosePairingPin(runtime["coordinator"], entry)],
            config_subentry_id=ble_subentry(entry).subentry_id,
        )
        for subentry_id, subentry in entry.subentries.items():
            if subentry.subentry_type == SUBENTRY_TYPE_BLE:
                async_add_entities(
                    [RoseBleRssi(runtime["coordinator"], entry, mac) for mac in subentry.data.get(CONF_BLE_DEVICES, [])],
                    config_subentry_id=subentry_id,
                )
    for subentry_id, key, config in configured_subentries(entry, SUBENTRY_TYPE_SENSOR):
        if config.get("model") != "dht11":
            continue
        coordinator = RoseDht11Coordinator(hass, runtime["client"], config)
        async_add_entities(
            [
                RoseDht11Sensor(coordinator, key, config, "temperature", entry),
                RoseDht11Sensor(coordinator, key, config, "humidity", entry),
            ],
            config_subentry_id=subentry_id,
        )
        entry.async_create_background_task(
            hass,
            coordinator.async_request_refresh(),
            f"Refresh Rose DHT11 GPIO {config['gpio']}",
        )


class RoseAudioDiagnostic(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime, entry, key):
        super().__init__(runtime["coordinator"])
        self._runtime = runtime
        self._attr_translation_key = key
        self._attr_unique_id = scoped_id(entry, f"rose_{key}")
        self._attr_device_info = satellite_device_info(entry)
        if key == "microphone_level":
            self._attr_native_unit_of_measurement = "dBFS"
        else:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["idle", "listening", "detected", "engine_unavailable", "no_detection", "no_audio"]

    @property
    def native_value(self):
        test = self._runtime.get("microphone_test", {})
        if self.translation_key == "microphone_level":
            return test.get("level")
        return test.get("wake_status", "idle")

    @property
    def extra_state_attributes(self):
        if self.translation_key != "wake_word_test":
            return None
        test = self._runtime.get("microphone_test", {})
        return {key: test[key] for key in ("wake_word", "wake_count") if key in test}


class RoseDht11Coordinator(DataUpdateCoordinator[dict[str, float]]):
    def __init__(self, hass, client, config: dict) -> None:
        super().__init__(
            hass,
            logger=LOGGER,
            name=f"Rose DHT11 GPIO {config['gpio']}",
            update_interval=timedelta(seconds=10),
        )
        self._client = client
        self._gpio = int(config["gpio"])

    async def _async_update_data(self) -> dict[str, float]:
        try:
            edges = await self._client.signal_exchange(
                self._gpio,
                DHT11_START_SIGNAL,
                rx_total_us=10_000,
                rx_max_edges=100,
            )
            temperature, humidity = decode_dht11_signal(edges)
        except (RoseApiError, Dht11DecodeError, KeyError, TypeError, ValueError) as exc:
            raise UpdateFailed(str(exc)) from exc
        return {"temperature": temperature, "humidity": humidity}


class RoseDht11Sensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, key: str, config: dict, measurement: str, entry=None) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._key = key
        self._config = config
        self._measurement = measurement
        self._attr_translation_key = measurement
        self._attr_unique_id = scoped_id(entry, f"rose_sensor_{key}_{measurement}")
        if measurement == "temperature":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        else:
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        return self.coordinator.data.get(self._measurement) if self.coordinator.data else None

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, scoped_id(self._entry, f"sensor_{self._key}"))},
            "name": self._config.get("name", "DHT11"),
            "manufacturer": "Rose",
            "model": "DHT11",
            "via_device": gateway_identifier(self._entry),
        }


class RosePairingPin(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "ble_pairing_pin"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = scoped_id(entry, "rose_ble_pairing_pin")
        self._attr_device_info = ble_controller_device_info(entry)

    @property
    def native_value(self):
        return self.coordinator.pairing_pin

    @property
    def available(self):
        return super().available and bool((self.coordinator.data or {}).get("connected"))


class RoseBleRssi(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "ble_rssi"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = "dBm"
    _attr_state_class = SensorStateClass.MEASUREMENT
    device_info = RoseBleOnlineSensor.device_info

    def __init__(self, coordinator, entry, mac):
        super().__init__(coordinator)
        self._entry = entry
        self._mac = mac
        self._attr_unique_id = scoped_id(entry, f"rose_ble_{mac.replace(':', '')}_rssi")

    @property
    def available(self):
        data = self.coordinator.data or {}
        return super().available and bool(data.get("connected")) and data.get("presence_ready", True)

    @property
    def native_value(self):
        state = (self.coordinator.data or {}).get("ble", {}).get(self._mac, {})
        return state.get("rssi") if state.get("home") else None