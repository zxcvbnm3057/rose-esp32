"""Constants for the Rose integration."""

from urllib.parse import urlencode

DOMAIN = "rose"
RECORDINGS_PANEL = "rose-recordings"
CONF_PLATFORM_URL = "platform_url"
CONF_KEY = "key"
CONF_BLE_DEVICES = "ble_devices"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_TOKEN = "token"
CONF_UARTS = "uarts"
SUBENTRY_TYPE_MICROPHONE = "microphone"
SUBENTRY_TYPE_SPEAKER = "speaker"
DEVICE_TYPE_SATELLITE = "satellite"
DEFAULT_PORT = 8080
SUBENTRY_TYPE_CLIMATE = "climate"
SUBENTRY_TYPE_LIGHT = "light"
SUBENTRY_TYPE_BLE = "ble"
SUBENTRY_TYPE_SENSOR = "sensor"
SUBENTRY_TYPE_IO = "io"
SUBENTRY_TYPE_BOARD = "board"
IO_DEVICE_TYPES = {
	"i2s": (DEVICE_TYPE_SATELLITE,),
	"infrared": (SUBENTRY_TYPE_CLIMATE,),
	"uart": (SUBENTRY_TYPE_LIGHT,),
	"single_wire": (SUBENTRY_TYPE_SENSOR,),
}
DEFAULT_NAME = "Rose Platform"
EVENT_BLE_PRESENCE = "rose_ble_presence"
PLATFORMS = ["binary_sensor", "button", "climate", "device_tracker", "light", "number", "sensor", "switch"]


def entry_platforms(entry):
	return [*PLATFORMS, "assist_satellite"] if is_direct(entry) and satellite_subentry_id(entry) else PLATFORMS


def satellite_subentry_id(entry):
	return next((key for key, item in entry.subentries.items() if device_kind(item) == DEVICE_TYPE_SATELLITE), None)


def is_direct(entry) -> bool:
	return entry is not None and CONF_HOST in getattr(entry, "data", {})


def scoped_id(entry, legacy_id: str) -> str:
	return f"{entry.unique_id}_{legacy_id}" if is_direct(entry) else legacy_id


def gateway_identifier(entry=None) -> tuple[str, str]:
	return DOMAIN, scoped_id(entry, "platform")


def board_subentry_id(entry):
	return next((key for key, item in entry.subentries.items() if item.subentry_type == SUBENTRY_TYPE_BOARD), None)


def ble_subentry(entry):
	return next((item for item in entry.subentries.values() if item.subentry_type == SUBENTRY_TYPE_BLE), None)


def ble_controller_device_info(entry):
	return {
		"identifiers": {(DOMAIN, scoped_id(entry, "bluetooth_controller"))},
		"name": "BLE Controller",
		"manufacturer": "Rose",
		"via_device": gateway_identifier(entry),
	}


def satellite_device_info(entry):
	return {
		"identifiers": {(DOMAIN, scoped_id(entry, "satellite"))},
		"name": "Assist satellite",
		"manufacturer": "Rose",
		"via_device": gateway_identifier(entry),
		"configuration_url": f"homeassistant://{RECORDINGS_PANEL}?{urlencode({'entry_id': entry.entry_id})}",
	}

CLIMATE_PROTOCOL_NAMES = {
	"tcl": "TCL TAC09CHSD 112-bit infrared",
}


def climate_protocol_name(config: dict) -> str:
	"""Return the display name for a configured climate protocol."""
	protocol = config.get("protocol", "tcl")
	return CLIMATE_PROTOCOL_NAMES.get(protocol, protocol)


def device_kind(subentry) -> str:
	"""Resolve the runtime device type for both IO and older subentries."""
	return subentry.data["device_type"] if subentry.subentry_type == SUBENTRY_TYPE_IO else subentry.subentry_type


def configured_subentries(entry, subentry_type: str):
	"""Return configured device subentries of one type."""
	for subentry_id, subentry in entry.subentries.items():
		if device_kind(subentry) != subentry_type:
			continue
		config = dict(subentry.data)
		yield subentry_id, config[CONF_KEY], config
