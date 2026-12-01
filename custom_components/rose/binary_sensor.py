"""Rose connectivity sensors."""
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_BLE_DEVICES, DOMAIN, SUBENTRY_TYPE_BLE, board_subentry_id, gateway_identifier, is_direct, satellite_device_info, satellite_subentry_id, scoped_id
from .ports import audio_pins


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        [RoseConnectionSensor(coordinator, entry)],
        config_subentry_id=board_subentry_id(entry) if is_direct(entry) else None,
    )
    if is_direct(entry) and (satellite_id := satellite_subentry_id(entry)) and "rx_data" in audio_pins(entry):
        client = hass.data[DOMAIN][entry.entry_id]["client"]
        async_add_entities([RoseMicrophoneActive(coordinator, entry, client)], config_subentry_id=satellite_id)
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_TYPE_BLE:
            continue
        async_add_entities(
            [
                RoseBleOnlineSensor(coordinator, mac, entry)
                for mac in subentry.data.get(CONF_BLE_DEVICES, [])
            ],
            config_subentry_id=subentry_id,
        )


class RoseMicrophoneActive(CoordinatorEntity, BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "microphone_active"

    def __init__(self, coordinator, entry, client):
        super().__init__(coordinator)
        self._client = client
        self._attr_unique_id = scoped_id(entry, "rose_microphone_active")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._client.audio_ready

    @property
    def is_on(self):
        return self._client.audio_ready and self._client.audio_on


class RoseConnectionSensor(CoordinatorEntity, BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "ESP32 connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_unique_id = "rose_platform_connection"

    def __init__(self, coordinator, entry=None):
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = scoped_id(entry, self._attr_unique_id)

    @property
    def is_on(self):
        return bool(self.coordinator.data and self.coordinator.data.get("connected"))

    @property
    def device_info(self):
        return {"identifiers": {gateway_identifier(self._entry)}, "name": self._entry.title if is_direct(self._entry) else "Rose Platform", "manufacturer": "Rose"}


class RoseBleOnlineSensor(CoordinatorEntity, BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator, mac: str, entry=None) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._mac = mac
        self._attr_unique_id = scoped_id(entry, f"rose_ble_{mac.replace(':', '')}_online")
        if is_direct(entry):
            self._attr_name = "At home"
            self._attr_device_class = BinarySensorDeviceClass.PRESENCE

    @property
    def is_on(self):
        state = (self.coordinator.data or {}).get("ble", {}).get(self._mac, {})
        return bool(state.get("home"))

    @property
    def available(self):
        data = self.coordinator.data or {}
        return super().available and bool(data.get("connected")) and data.get("presence_ready", True)

    @property
    def device_info(self):
        state = (self.coordinator.data or {}).get("ble", {}).get(self._mac, {})
        return {
            "identifiers": {(DOMAIN, scoped_id(self._entry, f"ble_{self._mac}"))},
            **({} if is_direct(self._entry) else {"connections": {("bluetooth", self._mac)}}),
            "name": state.get("name", self._mac),
            "manufacturer": "Rose",
            "model": "BLE presence device",
            "via_device": gateway_identifier(self._entry),
        }
