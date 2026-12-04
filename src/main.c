#include "iot_agent.h"
#include "config.h"
#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "lwip/sockets.h"
#include "esp_timer.h"
#include "mdns.h"

#ifndef DEVICE_HOSTNAME
#define DEVICE_HOSTNAME "rose-esp32"
#endif
#ifndef ROSE_LISTEN_PORT
#define ROSE_LISTEN_PORT 8080
#endif

// Global variables
static const char *TAG = "iot_agent";

// Configuration
const uint16_t rose_listen_port = ROSE_LISTEN_PORT;
const char *WIFI_SSID = WIFI_SSID_STR;
const char *WIFI_PASS = WIFI_PASS_STR;

// Status
QueueHandle_t cmd_queue;
QueueHandle_t send_queue;
int client_sock = -1;
uint16_t cmd_counter = 0;
int connection_state = 0;
uint32_t last_heartbeat_time = 0;
SemaphoreHandle_t socket_mutex;

// WiFi event handler (STA mode)
static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data)
{
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START)
    {
        esp_wifi_connect();
        ESP_LOGI(TAG, "WiFi connecting...");
    }
    else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED)
    {
        ESP_LOGW(TAG, "WiFi disconnected, reconnecting...");
        esp_wifi_connect();
    }
    else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP)
    {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "WiFi connected, IP: " IPSTR, IP2STR(&event->ip_info.ip));
    }
}

// Initialize WiFi in STA mode
void wifi_init_sta(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_t *sta = esp_netif_create_default_wifi_sta();
    ESP_ERROR_CHECK(esp_netif_set_hostname(sta, DEVICE_HOSTNAME));
    ESP_ERROR_CHECK(mdns_init());
    ESP_ERROR_CHECK(mdns_hostname_set(DEVICE_HOSTNAME));

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    cfg.nvs_enable = 0;
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));

    esp_event_handler_instance_t instance_any_id;
    esp_event_handler_instance_t instance_got_ip;
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT,
                                                        ESP_EVENT_ANY_ID,
                                                        &wifi_event_handler,
                                                        NULL,
                                                        &instance_any_id));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT,
                                                        IP_EVENT_STA_GOT_IP,
                                                        &wifi_event_handler,
                                                        NULL,
                                                        &instance_got_ip));

    wifi_config_t wifi_config = {
        .sta = {
            .ssid = {0},
            .password = {0},
        },
    };
    strncpy((char *)wifi_config.sta.ssid, WIFI_SSID, sizeof(wifi_config.sta.ssid) - 1);
    strncpy((char *)wifi_config.sta.password, WIFI_PASS, sizeof(wifi_config.sta.password) - 1);

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_LOGI(TAG, "WiFi init STA mode");
}

void app_main(void)
{
    ESP_LOGI(TAG, "Starting audio-only firmware with AEC");

    // Initialize resources
    socket_mutex = xSemaphoreCreateMutex();
    cmd_queue = xQueueCreate(QUEUE_SIZE, sizeof(queued_frame_t));
    send_queue = xQueueCreate(QUEUE_SIZE, sizeof(queued_frame_t));

    if (!socket_mutex || !cmd_queue || !send_queue)
    {
        ESP_LOGE(TAG, "Failed to create queues/mutex");
        return;
    }

    // Initialize WiFi
    wifi_init_sta();
    vTaskDelay(pdMS_TO_TICKS(3000)); // Wait for WiFi to connect

    // Create tasks
    xTaskCreate(tcp_server_task, "tcp_server", 4096, NULL, 5, NULL);
    xTaskCreate(audio_tcp_server_task, "audio_tcp", 4096, NULL, 4, NULL);
    xTaskCreate(command_dispatcher_task, "cmd_dispatch", 4096, NULL, 5, NULL);
    xTaskCreate(send_task, "send_task", 4096, NULL, 4, NULL);
    xTaskCreate(heartbeat_task, "heartbeat", 2048, NULL, 3, NULL);

    ESP_LOGI(TAG, "All tasks created");

    // Keep main task alive
    while (1)
    {
        vTaskDelay(pdMS_TO_TICKS(10000));
    }
}
