"""Device Registry grouping rules for Rose config subentries."""
from __future__ import annotations

from .const import (
    CONF_BLE_DEVICES,
    CONF_KEY,
    DOMAIN,
    SUBENTRY_TYPE_BLE,
    SUBENTRY_TYPE_CLIMATE,
    SUBENTRY_TYPE_LIGHT,
    ble_controller_device_info,
    ble_subentry,
    board_subentry_id,
    climate_protocol_name,
    device_kind,
    gateway_identifier,
    is_direct,
    scoped_id,
)


def device_group_specs(entry, ble_states: dict) -> list[dict]:
    """Return one stable Device Registry specification per managed device."""
    specs = []
    for subentry_id, subentry in entry.subentries.items():
        config = dict(subentry.data)
        kind = device_kind(subentry)
        if kind == SUBENTRY_TYPE_CLIMATE:
            key = config[CONF_KEY]
            specs.append(
                {
                    "subentry_id": subentry_id,
                    "identifier": (DOMAIN, scoped_id(entry, f"climate_{key}")),
                    "name": config.get("name", key.replace("_", " ").title()),
                    "model": climate_protocol_name(config),
                }
            )
        elif kind == SUBENTRY_TYPE_LIGHT:
            key = config[CONF_KEY]
            specs.append(
                {
                    "subentry_id": subentry_id,
                    "identifier": (DOMAIN, scoped_id(entry, f"light_{key}")),
                    "name": config.get("name", key.replace("_", " ").title()),
                    "model": "UART light controller",
                }
            )
        elif kind == SUBENTRY_TYPE_BLE:
            for mac in config.get(CONF_BLE_DEVICES, []):
                specs.append(
                    {
                        "subentry_id": subentry_id,
                        "identifier": (DOMAIN, scoped_id(entry, f"ble_{mac}")),
                        **({} if is_direct(entry) else {"connection": ("bluetooth", mac)}),
                        "name": ble_states.get(mac, {}).get("name", mac),
                        "model": "BLE presence device",
                    }
                )
    return specs


def prepare_device_registry(device_registry, entry, ble_states: dict) -> None:
    """Register the platform and all subentry-owned devices."""
    identifier = gateway_identifier(entry)
    board_id = board_subentry_id(entry) if is_direct(entry) else None
    if board_id is not None:
        lookup = getattr(device_registry, "async_get_device_by_identifier", None)
        existing = (
            lookup(identifier, config_entry_id=entry.entry_id)
            if lookup is not None else device_registry.async_get_device(identifiers={identifier})
        )
        if existing is not None:
            if hasattr(existing, "config_subentry_id"):
                if existing.config_subentry_id != board_id:
                    device_registry.async_update_device(existing.id, new_config_subentry_id=board_id)
            elif None in existing.config_entries_subentries.get(entry.entry_id, ()):
                device_registry.async_update_device(
                    existing.id, add_config_entry_id=entry.entry_id, add_config_subentry_id=board_id,
                    remove_config_entry_id=entry.entry_id, remove_config_subentry_id=None,
                )
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        **({"config_subentry_id": board_id} if board_id is not None else {}),
        identifiers={identifier},
        name=entry.title if is_direct(entry) else "Rose Platform",
        manufacturer="Rose",
    )
    if is_direct(entry):
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=ble_subentry(entry).subentry_id,
            **ble_controller_device_info(entry),
        )
    for spec in device_group_specs(entry, ble_states):
        identifiers_connections = {"identifiers": {spec["identifier"]}}
        if "connection" in spec:
            identifiers_connections["connections"] = {spec["connection"]}
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=spec["subentry_id"],
            name=spec["name"],
            manufacturer="Rose",
            model=spec["model"],
            via_device=gateway_identifier(entry),
            **identifiers_connections,
        )