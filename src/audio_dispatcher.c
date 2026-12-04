#include "iot_agent.h"
#include "wake_word.h"
#include "esp_random.h"
#include "esp_log.h"
#include "driver/gpio.h"
#include "esp_private/esp_gpio_reserve.h"
#include <stdlib.h>
#include <string.h>

static event_port_status_t gpio_ports[31];
static event_port_status_t uart_ports[IOT_UART_NUM_MAX];

bool audio_port_gpio_bound(uint8_t pin)
{
    return pin < 31 && gpio_ports[pin].in_use;
}

static uint8_t port_command(const msg_frame_t *frame, uint32_t connection_id)
{
    uint8_t opcode = frame->payload[0];
    size_t size = opcode == CMD_PORT_BIND ? sizeof(cmd_port_bind_t) : sizeof(cmd_port_status_t);
    if (frame->length != 1 + size)
        return IOT_ERR_INVALID_ARG;

    uint8_t type = frame->payload[1];
    uint8_t id = frame->payload[2];
    event_port_status_t *port;
    if (type == 0 && id < 31 && GPIO_IS_VALID_GPIO(id))
        port = &gpio_ports[id];
    else if (type == 1 && id < IOT_UART_NUM_MAX)
        port = &uart_ports[id];
    else
        return IOT_ERR_INVALID_ARG;

    if (opcode == CMD_PORT_STATUS)
    {
        event_port_status_t status = *port;
        status.resource_type = type;
        status.id = id;
        status.mode = type == 0 ? 0xFF : 0;
        send_scoped_event(connection_id, 0, EVENT_PORT_STATUS, &status, sizeof(status));
        return 0;
    }
    if (opcode == CMD_PORT_UNBIND)
    {
        if (!port->in_use)
            return IOT_ERR_NOT_BOUND;
        port->in_use = 0;
        port->owner = 0;
        return 0;
    }
    if (port->in_use || (type == 0 && (wake_word_uses_gpio(id) || esp_gpio_is_reserved(1ULL << id))))
        return IOT_ERR_RESOURCE_CONFLICT;
    if (type == 1 && id == CONFIG_ESP_CONSOLE_UART_NUM)
        return IOT_ERR_RESOURCE_CONFLICT;

    cmd_port_bind_t binding;
    memcpy(&binding, frame->payload + 1, sizeof(binding));
    *port = (event_port_status_t){.resource_type = type, .id = id, .mode = type == 0 ? 0xFF : 0,
                                   .owner = binding.owner_id, .in_use = 1};
    return 0;
}

static void dispatch_audio_command(const msg_frame_t *frame, uint32_t connection_id, uint32_t session_version)
{
    uint8_t error = IOT_ERR_INVALID_ARG;
    uint16_t cmd_id = frame->cmd_id;

    switch (frame->payload[0])
    {
    case CMD_GPIO_CONFIG:
        if (frame->length == 1 + sizeof(cmd_gpio_config_t))
        {
            const uint8_t gpio = frame->payload[1];
            if (frame->payload[2] != IOT_GPIO_MODE_SIGNAL)
                error = IOT_ERR_UNSUPPORTED;
            else if (gpio < 31 && GPIO_IS_VALID_GPIO(gpio))
            {
                ESP_LOGI("rose_audio", "Acknowledged startup signal GPIO %u without enabling it", gpio);
                error = 0;
            }
        }
        break;
    case CMD_UART_CONFIG:
        if (frame->length == 1 + sizeof(cmd_uart_config_t) && frame->payload[1] < IOT_UART_NUM_MAX)
        {
            ESP_LOGI("rose_audio", "Acknowledged startup UART %u without enabling it", frame->payload[1]);
            error = 0;
        }
        break;
    case CMD_AUDIO_CONFIG:
        error = wake_word_configure_audio(frame->payload + 1, frame->length - 1);
        break;
    case CMD_PORT_BIND:
    case CMD_PORT_UNBIND:
    case CMD_PORT_STATUS:
        error = port_command(frame, connection_id);
        if (!error && frame->payload[0] == CMD_PORT_STATUS)
            return;
        break;
    case CMD_AUDIO_DEBUG:
        if (frame->length == 2)
        {
            uint8_t mode = frame->payload[1];
            error = (mode == 13 || mode == 14)
                ? wake_word_debug_audio(connection_id, cmd_id, mode) : IOT_ERR_UNSUPPORTED;
        }
        break;
    case CMD_HEARTBEAT:
        if (frame->length == 1 + sizeof(cmd_heartbeat_t))
        {
            cmd_heartbeat_t request;
            memcpy(&request, frame->payload + 1, sizeof(request));
            event_heartbeat_t heartbeat = {request.timestamp, connection_state};
            send_scoped_event(connection_id, 0, EVENT_HEARTBEAT, &heartbeat, sizeof(heartbeat));
            return;
        }
        break;
    case CMD_SYNC_REQUEST:
        if (frame->length == 1)
        {
            event_cmd_ack_t ack = {.cmd_id = cmd_id};
            event_sync_response_t snapshot = {.cmd_id = cmd_id, .session_version = session_version};
            for (size_t i = 0; i < 31; ++i)
                snapshot.port_status_count += gpio_ports[i].in_use;
            for (size_t i = 0; i < IOT_UART_NUM_MAX; ++i)
                snapshot.port_status_count += uart_ports[i].in_use;
            send_scoped_event(connection_id, 0, EVENT_CMD_ACK, &ack, sizeof(ack));
            send_scoped_event(connection_id, 0, EVENT_SYNC_RESPONSE, &snapshot, sizeof(snapshot));
            for (size_t i = 0; i < 31; ++i)
                if (gpio_ports[i].in_use)
                    send_scoped_event(connection_id, 0, EVENT_PORT_STATUS, &gpio_ports[i], sizeof(gpio_ports[i]));
            for (size_t i = 0; i < IOT_UART_NUM_MAX; ++i)
                if (uart_ports[i].in_use)
                    send_scoped_event(connection_id, 0, EVENT_PORT_STATUS, &uart_ports[i], sizeof(uart_ports[i]));
            return;
        }
        break;
    case CMD_BLE_GET_IN_RANGE:
        // Existing HA clients query these at startup. No Bluetooth stack is running.
        if (frame->length == 1)
        {
            event_ble_in_range_list_t empty = {.cmd_id = cmd_id};
            send_scoped_event(connection_id, 0, EVENT_BLE_IN_RANGE_LIST, &empty, sizeof(empty));
            return;
        }
        break;
    default:
        error = IOT_ERR_UNSUPPORTED;
        break;
    }

    event_cmd_ack_t ack = {.cmd_id = cmd_id, .status = error != 0, .error_code = error};
    send_scoped_event(connection_id, 0, error ? EVENT_ERROR : EVENT_CMD_ACK, &ack, sizeof(ack));
}

void command_dispatcher_task(void *arg)
{
    uint32_t session_version = esp_random();
    queued_frame_t pending;
    while (true)
    {
        if (xQueueReceive(cmd_queue, &pending, portMAX_DELAY) == pdTRUE)
        {
            if (pending.connection_id == tcp_connection_id())
                dispatch_audio_command(pending.frame, pending.connection_id, session_version);
            free(pending.frame);
        }
    }
}
