#include "iot_agent.h"
#include "config.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_err.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef ROSE_ACCESS_TOKEN
#define ROSE_ACCESS_TOKEN ""
#endif

static _Atomic uint32_t active_connection_id;
static uint32_t connection_counter;

uint32_t tcp_connection_id(void)
{
    return atomic_load(&active_connection_id);
}

static void disconnect_client(void)
{
    atomic_store(&active_connection_id, 0);
    xSemaphoreTake(socket_mutex, portMAX_DELAY);
    connection_state = 0;
    if (client_sock >= 0)
        close(client_sock);
    client_sock = -1;
    queued_frame_t pending;
    while (xQueueReceive(cmd_queue, &pending, 0) == pdTRUE)
        free(pending.frame);
    while (xQueueReceive(send_queue, &pending, 0) == pdTRUE)
        free(pending.frame);
    xSemaphoreGive(socket_mutex);
}

static bool authenticate(int sock, const uint8_t mac[6])
{
    const char expected[] = "ROSE/1 " ROSE_ACCESS_TOKEN "\n";
    if (sizeof(ROSE_ACCESS_TOKEN) < 2 || sizeof(ROSE_ACCESS_TOKEN) > 65)
        return false;
    struct timeval timeout = {.tv_sec = 2};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    char received[sizeof(expected) - 1];
    size_t offset = 0;
    const int64_t deadline = esp_timer_get_time() + 2000000;
    while (offset < sizeof(received))
    {
        int64_t remaining = deadline - esp_timer_get_time();
        if (remaining <= 0)
            return false;
        struct timeval wait = {.tv_sec = remaining / 1000000, .tv_usec = remaining % 1000000};
        fd_set readable;
        FD_ZERO(&readable);
        FD_SET(sock, &readable);
        if (select(sock + 1, &readable, NULL, NULL, &wait) <= 0)
            return false;
        int count = recv(sock, received + offset, sizeof(received) - offset, 0);
        if (count <= 0 || memcmp(received + offset, expected + offset, count))
            return false;
        offset += count;
    }
    char identity[21];
    int size = snprintf(identity, sizeof(identity), "ROSE/1 %02x%02x%02x%02x%02x%02x\n",
                        mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    return send(sock, identity, size, 0) == size;
}

static bool receive_commands(int sock, size_t *used)
{
    static uint8_t buffer[sizeof(msg_frame_t) + MAX_PAYLOAD_SIZE];
    int count = recv(sock, buffer + *used, sizeof(buffer) - *used, 0);
    if (count <= 0)
        return false;
    *used += count;
    size_t offset = 0;
    while (*used - offset >= sizeof(msg_frame_t))
    {
        msg_frame_t header;
        memcpy(&header, buffer + offset, sizeof(header));
        if (!header.length || header.length > MAX_PAYLOAD_SIZE || header.version != 1 || header.type != MSG_TYPE_CMD)
            return false;
        size_t size = sizeof(header) + header.length;
        if (*used - offset < size)
            break;
        msg_frame_t *frame = malloc(size);
        if (frame)
        {
            memcpy(frame, buffer + offset, size);
            queued_frame_t pending = {.frame = frame, .connection_id = tcp_connection_id()};
            if (xQueueSend(cmd_queue, &pending, 0) != pdTRUE)
                free(frame);
        }
        offset += size;
    }
    *used -= offset;
    memmove(buffer, buffer + offset, *used);
    return true;
}

void tcp_server_task(void *pvParameters)
{
    uint8_t mac[6];
    ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
    if (sizeof(ROSE_ACCESS_TOKEN) < 2 || sizeof(ROSE_ACCESS_TOKEN) > 65)
    {
        ESP_LOGE("rose_tcp", "Set ROSE_ACCESS_TOKEN before enabling the TCP listener");
        vTaskDelete(NULL);
        return;
    }

    for (;;)
    {
        int listener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        struct sockaddr_in address = {.sin_family = AF_INET, .sin_port = htons(rose_listen_port), .sin_addr.s_addr = INADDR_ANY};
        int one = 1;
        if (listener >= 0)
            setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        if (listener < 0 || bind(listener, (struct sockaddr *)&address, sizeof(address)) < 0 || listen(listener, 2) < 0)
        {
            if (listener >= 0)
                close(listener);
            ESP_LOGW("rose_tcp", "Could not listen on TCP port %u", rose_listen_port);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        size_t used = 0;
        for (;;)
        {
            int active = client_sock;
            fd_set readable;
            FD_ZERO(&readable);
            FD_SET(listener, &readable);
            if (active >= 0)
                FD_SET(active, &readable);
            if (select((active > listener ? active : listener) + 1, &readable, NULL, NULL, NULL) < 0)
                break;
            if (active >= 0 && FD_ISSET(active, &readable) && !receive_commands(active, &used))
            {
                disconnect_client();
                used = 0;
            }
            if (FD_ISSET(listener, &readable))
            {
                int incoming = accept(listener, NULL, NULL);
                if (incoming < 0)
                    continue;
                if (client_sock >= 0 || !authenticate(incoming, mac))
                {
                    close(incoming);
                    continue;
                }
                int idle = 5, interval = 2, probes = 3;
                setsockopt(incoming, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
                setsockopt(incoming, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
                setsockopt(incoming, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
                setsockopt(incoming, IPPROTO_TCP, TCP_KEEPINTVL, &interval, sizeof(interval));
                setsockopt(incoming, IPPROTO_TCP, TCP_KEEPCNT, &probes, sizeof(probes));
                xSemaphoreTake(socket_mutex, portMAX_DELAY);
                client_sock = incoming;
                connection_state = 1;
                if (++connection_counter == 0)
                    ++connection_counter;
                atomic_store(&active_connection_id, connection_counter);
                xSemaphoreGive(socket_mutex);
            }
        }
        disconnect_client();
        close(listener);
    }
}
