"""Per-board voice satellite settings."""

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .const import satellite_subentry_id
from .rose_assistant import CONF_ECHO_CANCELLATION, CONF_NOISE_SUPPRESSION, CONF_VOICE_MODEL, VoiceStreamError, async_voice_models


class RoseVoiceOptions(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        if satellite_subentry_id(self.config_entry) is None:
            return self.async_abort(reason="no_satellite")

        current = self.config_entry.options
        errors = {}
        try:
            models = await async_voice_models(self.hass)
        except VoiceStreamError:
            models = {}
            errors["base"] = "voice_service_unavailable"

        model_id = current.get(CONF_VOICE_MODEL)
        if user_input is not None:
            selected = user_input.get(CONF_VOICE_MODEL)
            if selected and selected not in models and (not errors or selected != model_id):
                errors[CONF_VOICE_MODEL] = "model_unavailable"
            else:
                return self.async_create_entry(title="", data=current | user_input)

        if model_id and model_id not in models:
            models[model_id] = model_id
        schema = {
            vol.Required(CONF_NOISE_SUPPRESSION, default=current.get(CONF_NOISE_SUPPRESSION, False)): bool,
            vol.Required(CONF_ECHO_CANCELLATION, default=current.get(CONF_ECHO_CANCELLATION, False)): bool,
        }
        if models:
            field = vol.Optional(CONF_VOICE_MODEL, default=model_id) if model_id else vol.Required(CONF_VOICE_MODEL)
            schema[field] = SelectSelector(SelectSelectorConfig(
                options=[{"value": key, "label": title} for key, title in models.items()],
                mode=SelectSelectorMode.DROPDOWN,
            ))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema), errors=errors)
