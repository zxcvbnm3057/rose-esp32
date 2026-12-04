// WiFi and Lan Configuration
// This file should not be committed to Git for security reasons

#ifndef CONFIG_H
#define CONFIG_H

// WiFi Configuration
#define WIFI_SSID_STR "YourWiFiSSID"
#define WIFI_PASS_STR "YourWiFiPassword"

// LAN configuration: one unique DNS label per board, no domain suffix.
#define DEVICE_HOSTNAME "rose-livingroom"
#define ROSE_LISTEN_PORT 8080
// Set a unique random token (1-64 printable ASCII characters without spaces).
#define ROSE_ACCESS_TOKEN ""

// Enable experimental board-side acoustic echo cancellation for live audio.
#define ROSE_LIVE_AEC 0

#endif // CONFIG_H