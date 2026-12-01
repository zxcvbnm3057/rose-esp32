"""Test playback for configured Rose speakers."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import RoseApiError
from .const import DOMAIN, is_direct, satellite_device_info, satellite_subentry_id, scoped_id
from .ports import audio_pins


async def async_setup_entry(hass, entry, async_add_entities):
    if not is_direct(entry):
        return
    runtime = hass.data[DOMAIN][entry.entry_id]
    if (subentry_id := satellite_subentry_id(entry)) and "tx_data" in audio_pins(entry):
        async_add_entities([RoseSpeakerTest(runtime, entry)], config_subentry_id=subentry_id)


class RoseSpeakerTest(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "speaker_test"

    def __init__(self, runtime, entry):
        super().__init__(runtime["coordinator"])
        self._client = runtime["client"]
        self._attr_unique_id = scoped_id(entry, "rose_speaker_test")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._client.audio_ready and self._client.audio_on

    async def async_press(self):
        try:
            await self._client.play_audio_test()
        except RoseApiError as exc:
            raise HomeAssistantError(str(exc)) from exc
