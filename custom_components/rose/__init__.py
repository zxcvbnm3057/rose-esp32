"""Rose Home Assistant integration."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import logging
from types import MappingProxyType

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.panel_custom import async_register_panel
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .client import RoseApiError, RoseClient
from .const import (
    CONF_BLE_DEVICES,
    CONF_HOST,
    CONF_PLATFORM_URL,
    CONF_PORT,
    CONF_TOKEN,
    CONF_UARTS,
    DEVICE_TYPE_SATELLITE,
    DOMAIN,
    IO_DEVICE_TYPES,
    RECORDINGS_PANEL,
    entry_platforms,
    SUBENTRY_TYPE_BLE,
    SUBENTRY_TYPE_BOARD,
    SUBENTRY_TYPE_CLIMATE,
    SUBENTRY_TYPE_IO,
    SUBENTRY_TYPE_LIGHT,
    SUBENTRY_TYPE_MICROPHONE,
    SUBENTRY_TYPE_SPEAKER,
    SUBENTRY_TYPE_SENSOR,
    ble_subentry,
    board_subentry_id,
    device_kind,
    gateway_identifier,
    is_direct,
    scoped_id,
)
from .coordinator import RoseCoordinator
from .device_groups import prepare_device_registry
from .direct_client import RoseDirectClient
from .microphone_recording import BrowserWakeTestView, MicrophoneRecordingView, VoiceControlView, VoiceDebugPlaybackView
from .ports import apply_uart_changes, audio_pins, uart_bindings

LOGGER = logging.getLogger(__name__)

FRONTEND_URL = "/rose_frontend"
FRONTEND_PATH = Path(__file__).parent / "www"
FRONTEND_CARD_PATH = FRONTEND_PATH / "rose-climate-remote-card.js"
RECORDINGS_MODULE_PATH = FRONTEND_PATH / "rose-recordings.js"
FRONTEND_MODULE_URL = (
    f"{FRONTEND_URL}/{FRONTEND_CARD_PATH.name}?v={FRONTEND_CARD_PATH.stat().st_mtime_ns}"
)


def _prepare_device_registry(hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
    device_registry = dr.async_get(hass)
    ble_states = (coordinator.data or {}).get("ble", {})
    prepare_device_registry(device_registry, entry, ble_states)


def _ensure_ble_subentry(hass, entry):
    subentry = ble_subentry(entry)
    if subentry is None:
        subentry = ConfigSubentry(
            data=MappingProxyType({CONF_BLE_DEVICES: list(entry.options.get(CONF_BLE_DEVICES, ()))}),
            subentry_type=SUBENTRY_TYPE_BLE, title="BLE devices", unique_id="ble_devices",
        )
        hass.config_entries.async_add_subentry(entry, subentry)
    return subentry


def _sync_ble_bonds(hass, entry, bonds, *, remove_missing=True):
    """Mirror a confirmed ESP32 bond snapshot; presence does not affect membership."""
    subentry = _ensure_ble_subentry(hass, entry)
    previous = set(subentry.data.get(CONF_BLE_DEVICES, ()))
    if bonds == previous:
        return
    data = MappingProxyType({**subentry.data, CONF_BLE_DEVICES: sorted(bonds)})
    hass.config_entries.async_update_subentry(entry, subentry, data=data)
    if remove_missing:
        registry = dr.async_get(hass)
        for mac in previous - bonds:
            device = registry.async_get_device(identifiers={(DOMAIN, scoped_id(entry, f"ble_{mac}"))})
            if device is not None:
                registry.async_remove_device(device.id)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    await hass.http.async_register_static_paths(
        [StaticPathConfig(FRONTEND_URL, str(FRONTEND_PATH), cache_headers=False)]
    )
    add_extra_js_url(hass, FRONTEND_MODULE_URL)
    hass.http.register_view(MicrophoneRecordingView)
    hass.http.register_view(VoiceDebugPlaybackView)
    hass.http.register_view(BrowserWakeTestView)
    hass.http.register_view(VoiceControlView)
    await async_register_panel(
        hass, RECORDINGS_PANEL, "rose-recordings",
        module_url=f"{FRONTEND_URL}/{RECORDINGS_MODULE_PATH.name}?v={RECORDINGS_MODULE_PATH.stat().st_mtime_ns}",
        require_admin=True,
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.version != 1:
        return False
    if entry.minor_version >= 3:
        return True

    buses = {kind: bus for bus, kinds in IO_DEVICE_TYPES.items() for kind in kinds}
    buses.update({SUBENTRY_TYPE_MICROPHONE: "i2s", SUBENTRY_TYPE_SPEAKER: "i2s"})
    subentries = {
        subentry_id: replace(
            subentry,
            subentry_type=SUBENTRY_TYPE_IO,
            data=MappingProxyType({**subentry.data, "device_type": kind, "bus": buses[kind]}),
        ) if (kind := subentry.subentry_type) in buses else subentry
        for subentry_id, subentry in entry.subentries.items()
    }
    data = dict(entry.data)
    if is_direct(entry):
        legacy_uarts = data.pop(CONF_UARTS, {})
        for subentry_id, subentry in subentries.items():
            if device_kind(subentry) == SUBENTRY_TYPE_LIGHT:
                binding = legacy_uarts.get(str(subentry.data["uart_id"]), {})
                subentries[subentry_id] = replace(subentry, data=MappingProxyType(binding | subentry.data))
        audio = [(key, item) for key, item in subentries.items()
                 if device_kind(item) in (SUBENTRY_TYPE_MICROPHONE, SUBENTRY_TYPE_SPEAKER)]
        if audio:
            keep_id, keep = audio[0]
            merged = {key: value for _, item in audio for key, value in item.data.items()}
            subentries[keep_id] = replace(keep, title="Assist satellite", unique_id=DEVICE_TYPE_SATELLITE,
                data=MappingProxyType(merged | {"device_type": DEVICE_TYPE_SATELLITE, "bus": "i2s"}))
            for key, _ in audio[1:]:
                del subentries[key]
    hass.config_entries._async_update_entry(entry, data=data, subentries=subentries, minor_version=3)  # noqa: SLF001
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    direct = is_direct(entry)
    if direct:
        if board_subentry_id(entry) is None:
            hass.config_entries.async_add_subentry(entry, ConfigSubentry(
                data=MappingProxyType({}), subentry_type=SUBENTRY_TYPE_BOARD,
                title="ESP32", unique_id="board",
            ))
        _ensure_ble_subentry(hass, entry)
        client = RoseDirectClient(
            entry.data[CONF_HOST], entry.data[CONF_PORT], entry.data[CONF_TOKEN],
            expected_id=entry.unique_id,
        )
    else:
        client = RoseClient(async_get_clientsession(hass), entry.data[CONF_PLATFORM_URL])
    try:
        bindings = uart_bindings(entry) if direct else {}
        signal_gpios = set()
        if direct:
            await client.start()
            await client.identify()
            await apply_uart_changes(client, {}, bindings)
            for subentry in entry.subentries.values():
                if device_kind(subentry) in (SUBENTRY_TYPE_CLIMATE, SUBENTRY_TYPE_SENSOR):
                    gpio = int(subentry.data["gpio"])
                    await client.configure_signal_gpio(gpio)
                    signal_gpios.add(gpio)
        pins = audio_pins(entry) if direct else {}
        if pins:
            await client.configure_audio(pins)
        hardware = await client.hardware_config()
        coordinator = RoseCoordinator(hass, client)
        await coordinator.async_config_entry_first_refresh()
    except RoseApiError as exc:
        if direct:
            await client.stop()
        raise ConfigEntryNotReady(str(exc)) from exc
    except BaseException:
        if direct:
            await client.stop()
        raise
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
        "hardware": hardware,
        "entry": entry,
        "audio_configured": bool(pins),
        "uart_bindings": bindings,
        "signal_gpios": signal_gpios,
        "platforms": entry_platforms(entry),
        "climate_entities": {},
    }
    if not direct and CONF_BLE_DEVICES not in entry.options and not any(
        subentry.subentry_type == SUBENTRY_TYPE_BLE
        for subentry in entry.subentries.values()
    ):
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        existing_macs = []
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
            if entity.domain != "device_tracker" or entity.device_id is None:
                continue
            device = device_registry.async_get(entity.device_id)
            if device is None:
                continue
            existing_macs.extend(
                identifier.removeprefix("ble_")
                for domain, identifier in device.identifiers
                if domain == DOMAIN and identifier.startswith("ble_")
            )
        if existing_macs:
            hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_BLE_DEVICES: sorted(set(existing_macs))},
            )
    legacy_ble_devices = entry.options.get(CONF_BLE_DEVICES, [])
    if not direct and legacy_ble_devices and not any(
        subentry.subentry_type == SUBENTRY_TYPE_BLE
        for subentry in entry.subentries.values()
    ):
        ble_subentry = ConfigSubentry(
            data=MappingProxyType({CONF_BLE_DEVICES: list(legacy_ble_devices)}),
            subentry_type=SUBENTRY_TYPE_BLE,
            title="BLE devices",
            unique_id="ble_devices",
        )
        hass.config_entries.async_add_subentry(
            entry,
            ble_subentry,
        )
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        selected_unique_ids = {
            f"rose_ble_{mac.replace(':', '')}"
            for mac in legacy_ble_devices
        }
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
            if entity.unique_id not in selected_unique_ids:
                continue
            entity_registry.async_update_entity(
                entity.entity_id,
                config_entry_id=entry.entry_id,
                config_subentry_id=ble_subentry.subentry_id,
            )
        options = dict(entry.options)
        options.pop(CONF_BLE_DEVICES, None)
        hass.config_entries.async_update_entry(entry, options=options)
    if direct and "ble_bonds" in coordinator.data:
        _sync_ble_bonds(hass, entry, coordinator.data["ble_bonds"])
    _prepare_device_registry(hass, entry, coordinator)
    if direct:
        registry = er.async_get(hass)
        for key in ("speaker_test", "microphone_test", "start_voice_conversation"):
            entity_id = registry.async_get_entity_id("button", DOMAIN, scoped_id(entry, f"rose_{key}"))
            if entity_id is not None:
                registry.async_remove(entity_id)
    if direct and not pins:
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("switch", DOMAIN, scoped_id(entry, "rose_audio_enabled"))
        if entity_id is not None:
            registry.async_remove(entity_id)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    if direct:
        def sync_bonds():
            if "ble_bonds" in coordinator.data:
                _sync_ble_bonds(hass, entry, coordinator.data["ble_bonds"])

        entry.async_on_unload(coordinator.async_add_listener(sync_bonds))
    await hass.config_entries.async_forward_entry_setups(entry, hass.data[DOMAIN][entry.entry_id]["platforms"])
    await coordinator.async_start_websocket()

    if not hass.services.has_service(DOMAIN, "send_tcl"):
        async def async_send_tcl(call: ServiceCall) -> None:
            target = call.data["climate"]
            matches = []
            for runtime in hass.data.get(DOMAIN, {}).values():
                for key, entity in runtime.get("climate_entities", {}).items():
                    if target in (key, entity.entity_id):
                        matches.append(entity)
            if len(matches) != 1:
                raise HomeAssistantError(f"Expected exactly one Rose climate for {target}; use its entity ID")
            await matches[0].async_send_extended(
                econo=call.data.get("econo"),
                health=call.data.get("health"),
                turbo=call.data.get("turbo"),
                light=call.data.get("light"),
                timer_minutes=call.data.get("timer_minutes"),
                aux_heat=call.data.get("aux_heat"),
            )

        hass.services.async_register(
            DOMAIN,
            "send_tcl",
            async_send_tcl,
            schema=vol.Schema(
                {
                    vol.Required("climate"): vol.Any(cv.slug, cv.entity_id),
                    vol.Optional("econo"): cv.boolean,
                    vol.Optional("health"): cv.boolean,
                    vol.Optional("turbo"): cv.boolean,
                    vol.Optional("light"): cv.boolean,
                    vol.Optional("timer_minutes"): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
                    vol.Optional("aux_heat"): cv.boolean,
                }
            ),
        )
    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, hass.data[DOMAIN][entry.entry_id]["platforms"])
    if unloaded:
        runtime = hass.data[DOMAIN].pop(entry.entry_id)
        await runtime["coordinator"].async_stop_websocket()
        if is_direct(entry):
            if runtime["client"].audio_connected:
                try:
                    desired = uart_bindings(entry)
                    await apply_uart_changes(runtime["client"], runtime["uart_bindings"],
                                             {key: config for key, config in runtime["uart_bindings"].items() if key in desired})
                    desired_gpios = {item.data["gpio"] for item in entry.subentries.values()
                                     if device_kind(item) in (SUBENTRY_TYPE_CLIMATE, SUBENTRY_TYPE_SENSOR)}
                    for gpio in runtime["signal_gpios"] - desired_gpios:
                        await runtime["client"].unbind_signal_gpio(gpio)
                except RoseApiError:
                    LOGGER.warning("ESP32 did not confirm release of removed IO resources")
            if runtime["audio_configured"] and runtime["client"].audio_connected:
                try:
                    await runtime["client"].configure_audio({})
                except RoseApiError:
                    LOGGER.warning("ESP32 did not confirm audio shutdown during unload")
            await runtime["client"].stop()
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, "send_tcl")
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    rose_identifiers = {
        identifier
        for domain, identifier in device_entry.identifiers
        if domain == DOMAIN
    }
    if is_direct(entry):
        prefix = scoped_id(entry, "ble_")
        if len(rose_identifiers) != 1 or not (identifier := next(iter(rose_identifiers))).startswith(prefix):
            return False
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if not runtime or not runtime["client"].audio_connected:
            return False
        mac = identifier.removeprefix(prefix)
        try:
            await runtime["client"].ble_unpair(mac)
        except RoseApiError as exc:
            raise HomeAssistantError(f"ESP32 did not confirm removing the BLE bond for {mac}") from exc
        coordinator = runtime["coordinator"]
        if "ble_bonds" in coordinator.data:
            coordinator.data = {**coordinator.data, "ble_bonds": coordinator.data["ble_bonds"] - {mac}}
        tracked = {peer for item in entry.subentries.values() if item.subentry_type == SUBENTRY_TYPE_BLE
                   for peer in item.data.get(CONF_BLE_DEVICES, [])}
        _sync_ble_bonds(hass, entry, tracked - {mac}, remove_missing=False)
        return True
    managed_identifiers = {gateway_identifier(entry)}
    managed_identifiers.update(
        (DOMAIN, scoped_id(entry, identifier))
        for subentry in entry.subentries.values()
        if (identifier := subentry.unique_id) is not None
    )
    managed_identifiers.update(
        (DOMAIN, scoped_id(entry, f"ble_{mac}"))
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_BLE
        for mac in subentry.data.get(CONF_BLE_DEVICES, [])
    )
    return (
        bool(rose_identifiers)
        and device_entry.identifiers.isdisjoint(managed_identifiers)
        and all(
            identifier.startswith(scoped_id(entry, "ble_"))
            for identifier in rose_identifiers
        )
    )
