"""Audio test buttons for Rose satellites."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import RoseApiError
from .const import DOMAIN, is_direct, satellite_device_info, satellite_subentry_id, scoped_id
from .ports import AUDIO_PINS, audio_pins


async def async_setup_entry(hass, entry, async_add_entities):
    if not is_direct(entry):
        return
    runtime = hass.data[DOMAIN][entry.entry_id]
    pins = audio_pins(entry)
    if not (subentry_id := satellite_subentry_id(entry)):
        return
    buttons = []
    if "tx_data" in pins:
        buttons.append(RoseSpeakerTest(runtime, entry))
    if set(AUDIO_PINS) <= pins.keys():
        buttons.extend((RoseMicrophoneTest(runtime, entry), RoseStartConversation(runtime, entry)))
    if buttons:
        async_add_entities(buttons, config_subentry_id=subentry_id)


class RoseAudioTest(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, runtime, entry):
        super().__init__(runtime["coordinator"])
        self._runtime = runtime
        self._client = runtime["client"]
        self._attr_unique_id = scoped_id(entry, f"rose_{self._attr_translation_key}")
        self._attr_device_info = satellite_device_info(entry)

    @property
    def available(self):
        return super().available and self._client.audio_connected and self._client.audio_requested

    def _satellite(self):
        if (satellite := self._runtime.get("satellite")) is None:
            raise HomeAssistantError("The ESP32 audio satellite is not ready")
        return satellite


class RoseSpeakerTest(RoseAudioTest):
    _attr_translation_key = "speaker_test"

    async def async_press(self):
        if self._client.uses_live_audio:
            await self._satellite().async_test_speaker()
            return
        try:
            await self._client.play_audio_test()
        except RoseApiError as exc:
            raise HomeAssistantError(str(exc)) from exc


class RoseMicrophoneTest(RoseAudioTest):
    _attr_translation_key = "microphone_test"

    async def async_press(self):
        await self._satellite().async_test_microphone()


class RoseStartConversation(RoseAudioTest):
    _attr_translation_key = "start_voice_conversation"

    async def async_press(self):
        await self._satellite().async_start_manual_conversation()
