#include "iot_agent.h"
#include "wake_word.h"
#include <string.h>
#include <errno.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_timer.h"
#include "esp_log.h"
#include "lwip/sockets.h"
#include <stdlib.h>

static const char *TAG = "send_task";
static portMUX_TYPE event_counter_lock = portMUX_INITIALIZER_UNLOCKED;

// Send Task - processes event queue and sends to TCP server
void send_task(void *pvParameters)
{
    queued_frame_t pending;
    uint8_t disconnected_warned = 0;

    ESP_LOGI(TAG, "Send task started");

    while (1)
    {
        if (xQueueReceive(send_queue, &pending, portMAX_DELAY) == pdTRUE)
        {
            msg_frame_t *frame = pending.frame;
            xSemaphoreTake(socket_mutex, portMAX_DELAY);
            if (pending.connection_id && (pending.connection_id != tcp_connection_id() ||
                                          (pending.voice_id && !wake_word_event_is_current(pending.voice_id))))
            {
                xSemaphoreGive(socket_mutex);
                free(frame);
                continue;
            }
            if (client_sock >= 0 && connection_state)
            {
                size_t send_size = sizeof(msg_frame_t) + frame->length;
                uint8_t event_opcode = (frame->length > 0) ? frame->payload[0] : 0xFF;
                size_t sent = 0;
                while (sent < send_size)
                {
                    int count = send(client_sock, (uint8_t *)frame + sent, send_size - sent, 0);
                    if (count <= 0)
                    {
                        ESP_LOGW(TAG, "send failed: errno %d", errno);
                        shutdown(client_sock, SHUT_RDWR);
                        break;
                    }
                    sent += count;
                }
                if (sent == send_size)
                {
                    disconnected_warned = 0;
                    last_heartbeat_time = esp_timer_get_time() / 1000;
                    ESP_LOGD(TAG, "Sent event msg_type=0x%02X opcode=0x%02X, cmd_id %d, len %d",
                             frame->type, event_opcode, frame->cmd_id, frame->length);
                }
            }
            else
            {
                if (!disconnected_warned)
                {
                    uint8_t event_opcode = (frame->length > 0) ? frame->payload[0] : 0xFF;
                    ESP_LOGW(TAG, "No client connected, dropping events (msg_type=0x%02X opcode=0x%02X)",
                             frame->type, event_opcode);
                    disconnected_warned = 1;
                }
            }
            xSemaphoreGive(socket_mutex);
            free(frame);
        }
    }
}

static msg_frame_t *make_event(uint8_t opcode, const void *payload, size_t payload_size)
{
    // Add 1 byte for opcode
    size_t payload_len = 1 + payload_size;
    size_t total_size = sizeof(msg_frame_t) + payload_len;

    // Allocate frame
    msg_frame_t *frame = (msg_frame_t *)malloc(total_size);
    if (!frame)
    {
        ESP_LOGE(TAG, "Failed to malloc frame");
        return NULL;
    }

    // Build frame
    frame->version = 1;
    frame->type = MSG_TYPE_EVENT;
    frame->length = (uint16_t)payload_len;
    portENTER_CRITICAL(&event_counter_lock);
    frame->cmd_id = cmd_counter++;
    portEXIT_CRITICAL(&event_counter_lock);
    frame->payload[0] = opcode;

    // Copy payload
    if (payload && payload_size > 0)
    {
        memcpy(&frame->payload[1], payload, payload_size);
    }

    return frame;
}

void send_event(uint8_t opcode, void *payload, size_t payload_size)
{
    msg_frame_t *frame = make_event(opcode, payload, payload_size);
    if (!frame)
        return;
    frame->crc = 0;
    frame->crc = calculate_crc((uint8_t *)frame, sizeof(*frame) + frame->length - 2);
    queued_frame_t pending = {.frame = frame};

    // Queue it — tail-drop: if full, discard the oldest item to make room
    // so that stale events don't block fresh ones (critical after reconnect).
    if (xQueueSend(send_queue, &pending, 0) != pdTRUE)
    {
        queued_frame_t stale;
        if (xQueueReceive(send_queue, &stale, 0) == pdTRUE)
        {
            free(stale.frame);
        }
        if (xQueueSend(send_queue, &pending, 0) != pdTRUE)
        {
            ESP_LOGW(TAG, "Send queue still full after tail-drop, dropping event");
            free(frame);
        }
    }
}

static uint16_t update_crc(uint16_t crc, const uint8_t *data, size_t len)
{
    for (size_t i = 0; i < len; i++)
    {
        crc ^= data[i];
        for (int j = 0; j < 8; j++)
        {
            if (crc & 1)
            {
                crc = (crc >> 1) ^ 0xA001;
            }
            else
            {
                crc >>= 1;
            }
        }
    }
    return crc;
}

uint16_t calculate_crc(uint8_t *data, size_t len)
{
    return update_crc(0xFFFF, data, len);
}

bool send_scoped_event(uint32_t connection_id, uint32_t voice_id, uint8_t opcode,
                       const void *payload, size_t payload_size)
{
    if (!connection_id || connection_id != tcp_connection_id() ||
        ((opcode == EVENT_VOICE_CAPTURE_DATA || opcode == EVENT_VOICE_WAKE || opcode == EVENT_AUDIO_RECORD_DATA) &&
         uxQueueSpacesAvailable(send_queue) <= QUEUE_SIZE / 2))
        return false;

    msg_frame_t *frame = make_event(opcode, payload, payload_size);
    if (!frame)
        return false;
    uint16_t crc = update_crc(0xFFFF, (const uint8_t *)frame, offsetof(msg_frame_t, crc));
    frame->crc = update_crc(crc, frame->payload, frame->length);
    queued_frame_t pending = {.frame = frame, .connection_id = connection_id, .voice_id = voice_id};
    TickType_t wait = voice_id ? 0 : pdMS_TO_TICKS(100);
    if (xQueueSend(send_queue, &pending, wait) == pdTRUE)
        return true;
    free(frame);
    return false;
}
