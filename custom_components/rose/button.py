"""Test playback for configured Rose speakers."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import RoseApiError
from .const import DOMAIN, SUBENTRY_TYPE_SPEAKER, device_kind, gateway_identifier, is_direct, scoped_id


async def async_setup_entry(hass, entry, async_add_entities):
    if not is_direct(entry):
        return
    runtime = hass.data[DOMAIN][entry.entry_id]
    for subentry_id, subentry in entry.subentries.items():
        if device_kind(subentry) == SUBENTRY_TYPE_SPEAKER:
            async_add_entities([RoseSpeakerTest(runtime, entry)], config_subentry_id=subentry_id)


class RoseSpeakerTest(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "speaker_test"

    def __init__(self, runtime, entry):
        super().__init__(runtime["coordinator"])
        self._client = runtime["client"]
        self._attr_unique_id = scoped_id(entry, "rose_speaker_test")
        self._attr_device_info = {"identifiers": {gateway_identifier(entry)}}

    @property
    def available(self):
        return super().available and self._client.audio_ready and self._client.audio_on

    async def async_press(self):
        try:
            await self._client.play_audio_test()
        except RoseApiError as exc:
            raise HomeAssistantError(str(exc)) from exc
