"""Extended TCL air-conditioner switches for Rose."""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.components.climate.const import HVACMode
from homeassistant.const import STATE_OFF
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import RoseApiError
from .ports import audio_pins
from .const import (
    DOMAIN,
    SUBENTRY_TYPE_CLIMATE,
    ble_controller_device_info,
    ble_subentry,
    climate_protocol_name,
    configured_subentries,
    gateway_identifier,
    is_direct,
    satellite_device_info,
    satellite_subentry_id,
    scoped_id,
)

LOGGER = logging.getLogger(__name__)

CLIMATE_CAPABILITIES = {
    "tcl": {"econo", "health", "turbo", "light", "aux_heat"},
}

SWITCHES = {
    "econo": "econo",
    "health": "health",
    "turbo": "turbo",
    "light": "light",
    "aux_heat": "aux_heat",
    "sleep": "sleep",
}

OPTION_MODES = {
    "econo": {HVACMode.COOL},
    "turbo": {HVACMode.COOL, HVACMode.HEAT},
    "aux_heat": {HVACMode.HEAT},
}


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN][entry.entry_id]
    if is_direct(entry):
        async_add_entities(
            [RosePairingSwitch(runtime["coordinator"], entry)],
            config_subentry_id=ble_subentry(entry).subentry_id,
        )
        if (subentry_id := satellite_subentry_id(entry)) and (pins := audio_pins(entry)):
            async_add_entities([RoseAudioSwitch(runtime, entry, pins)], config_subentry_id=subentry_id)
    for subentry_id, key, config in configured_subentries(entry, SUBENTRY_TYPE_CLIMATE):
        async_add_entities(
            [
                RoseClimateSwitch(runtime, key, config, option, name, entry)
                for option, name in SWITCHES.items()
            ],
            config_subentry_id=subentry_id,
        )


class RoseClimateSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_assumed_state = True

    def __init__(self, runtime: dict, key: str, config: dict, option: str, translation_key: str, entry=None) -> None:
        self._entry = entry
        self._runtime = runtime
        self._key = key
        self._option = option
        self._attr_translation_key = translation_key
        self._attr_unique_id = scoped_id(entry, f"rose_climate_{key}_{option}")
        self._device_name = config.get("name", key.replace("_", " ").title())
        self._model = climate_protocol_name(config)
        protocol = config.get("protocol", "tcl")
        self._supported = option in CLIMATE_CAPABILITIES.get(protocol, set())

    @property
    def _climate(self):
        return self._runtime.get("climate_entities", {}).get(self._key)

    @property
    def is_on(self):
        climate = self._climate
        return bool(climate and climate.extra_state_attributes.get(self._option))

    @property
    def available(self):
        if not self._supported or self._climate is None:
            return False
        allowed_modes = OPTION_MODES.get(self._option)
        return allowed_modes is None or self._climate.hvac_mode in allowed_modes

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, scoped_id(self._entry, f"climate_{self._key}"))},
            "name": self._device_name,
            "manufacturer": "Rose",
            "model": self._model,
            "via_device": gateway_identifier(self._entry),
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._climate is not None:
            self.async_on_remove(self._climate.add_control_listener(self.async_write_ha_state))

    async def _set(self, enabled: bool) -> None:
        if not self._supported:
            return
        await self._climate.async_send_extended(**{self._option: enabled})
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._set(True)

    async def async_turn_off(self, **kwargs):
        await self._set(False)


class RoseAudioSwitch(CoordinatorEntity, SwitchEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "audio_enabled"

    def __init__(self, runtime, entry, pins):
        super().__init__(runtime["coordinator"])
        self._client = runtime["client"]
        self._pins = pins
        self._attr_unique_id = scoped_id(entry, "rose_audio_enabled")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._client.audio_connected

    @property
    def is_on(self):
        if self._client.uses_live_audio:
            return self._client.audio_requested
        return self._client.audio_ready and self._client.audio_on

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state != STATE_OFF:
            try:
                await self._set_audio(True)
            except HomeAssistantError as exc:
                LOGGER.warning("Could not start ESP32 wake-word listening: %s", exc)

    async def _set_audio(self, enabled):
        if self._client.uses_live_audio:
            self._client.request_live_audio(enabled)
            self.coordinator.async_update_listeners()
            return
        try:
            if enabled and not self._client.audio_ready:
                await self._client.configure_audio(self._pins)
            await self._client.set_audio_enabled(enabled)
        except RoseApiError as exc:
            raise HomeAssistantError(str(exc)) from exc
        self.coordinator.async_update_listeners()

    async def async_turn_on(self, **kwargs):
        await self._set_audio(True)

    async def async_turn_off(self, **kwargs):
        await self._set_audio(False)


class RosePairingSwitch(CoordinatorEntity, SwitchEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "ble_pairing"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = scoped_id(entry, "rose_ble_pairing")
        self._attr_device_info = ble_controller_device_info(entry)

    @property
    def available(self):
        return super().available and bool((self.coordinator.data or {}).get("connected"))

    @property
    def is_on(self):
        return bool((self.coordinator.data or {}).get("ble_pairing_enabled"))

    async def async_turn_on(self, **kwargs):
        try:
            await self.coordinator.client.ble_enable_pairing(60)
        except RoseApiError as exc:
            raise HomeAssistantError(str(exc)) from exc

    async def async_turn_off(self, **kwargs):
        try:
            await self.coordinator.client.ble_disable_pairing()
        except RoseApiError as exc:
            raise HomeAssistantError(str(exc)) from exc