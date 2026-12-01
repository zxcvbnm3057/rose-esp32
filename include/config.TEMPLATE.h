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

// Uncomment and set all three pins to enable a standard I2S microphone.
// #define ROSE_MIC_BCLK_GPIO 6
// #define ROSE_MIC_WS_GPIO 7
// #define ROSE_MIC_DATA_GPIO 10
// #define ROSE_MIC_RIGHT_SLOT 0
// #define ROSE_MIC_NOISE_SUPPRESSION 0  // Optional; disable noise suppression.

#endif // CONFIG_H