"""Constants for the Rose integration."""

DOMAIN = "rose"
CONF_PLATFORM_URL = "platform_url"
CONF_KEY = "key"
CONF_BLE_DEVICES = "ble_devices"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_TOKEN = "token"
CONF_UARTS = "uarts"
SUBENTRY_TYPE_MICROPHONE = "microphone"
SUBENTRY_TYPE_SPEAKER = "speaker"
DEFAULT_PORT = 8080
SUBENTRY_TYPE_CLIMATE = "climate"
SUBENTRY_TYPE_LIGHT = "light"
SUBENTRY_TYPE_BLE = "ble"
SUBENTRY_TYPE_SENSOR = "sensor"
DEFAULT_NAME = "Rose Platform"
EVENT_BLE_PRESENCE = "rose_ble_presence"
PLATFORMS = ["binary_sensor", "button", "climate", "device_tracker", "light", "number", "sensor", "switch"]


def entry_platforms(entry):
	kinds = {item.subentry_type for item in entry.subentries.values()}
	return [*PLATFORMS, "assist_satellite"] if is_direct(entry) and {SUBENTRY_TYPE_MICROPHONE, SUBENTRY_TYPE_SPEAKER} <= kinds else PLATFORMS


def is_direct(entry) -> bool:
	return entry is not None and CONF_HOST in getattr(entry, "data", {})


def scoped_id(entry, legacy_id: str) -> str:
	return f"{entry.unique_id}_{legacy_id}" if is_direct(entry) else legacy_id


def gateway_identifier(entry=None) -> tuple[str, str]:
	return DOMAIN, scoped_id(entry, "platform")

CLIMATE_PROTOCOL_NAMES = {
	"tcl": "TCL TAC09CHSD 112-bit infrared",
}


def climate_protocol_name(config: dict) -> str:
	"""Return the display name for a configured climate protocol."""
	protocol = config.get("protocol", "tcl")
	return CLIMATE_PROTOCOL_NAMES.get(protocol, protocol)


def configured_subentries(entry, subentry_type: str):
	"""Return configured device subentries of one type."""
	for subentry_id, subentry in entry.subentries.items():
		if subentry.subentry_type != subentry_type:
			continue
		config = dict(subentry.data)
		yield subentry_id, config[CONF_KEY], config
