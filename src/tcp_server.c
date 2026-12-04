#include "iot_agent.h"
#include "config.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_err.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include "freertos/stream_buffer.h"
#include <stdatomic.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef ROSE_ACCESS_TOKEN
#define ROSE_ACCESS_TOKEN ""
#endif

static _Atomic uint32_t active_connection_id;
static uint32_t connection_counter;
static _Atomic uint32_t media_session;
static _Atomic uint32_t media_stop_session;
static _Atomic bool media_overflow;
static StreamBufferHandle_t media_capture, media_playback;
static portMUX_TYPE media_lock = portMUX_INITIALIZER_UNLOCKED;

uint32_t audio_tcp_session(void)
{
    return atomic_load(&media_session);
}

void audio_tcp_stop(uint32_t session)
{
    atomic_store(&media_stop_session, session);
}

bool audio_tcp_capture(uint32_t session, const void *pcm, size_t bytes)
{
    portENTER_CRITICAL(&media_lock);
    bool accepted = session && session == audio_tcp_session() &&
        xStreamBufferSpacesAvailable(media_capture) >= bytes &&
        xStreamBufferSend(media_capture, pcm, bytes, 0) == bytes;
    if (!accepted && session == audio_tcp_session())
        atomic_store(&media_overflow, true);
    portEXIT_CRITICAL(&media_lock);
    return accepted;
}

bool audio_tcp_playback(uint32_t session, void *pcm, size_t bytes)
{
    portENTER_CRITICAL(&media_lock);
    bool ready = session && session == audio_tcp_session() &&
        xStreamBufferBytesAvailable(media_playback) >= bytes &&
        xStreamBufferReceive(media_playback, pcm, bytes, 0) == bytes;
    portEXIT_CRITICAL(&media_lock);
    return ready;
}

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

static bool authenticate(int sock, const uint8_t mac[6], bool media)
{
    const char *expected = media ? "ROSE/AUDIO/1 " ROSE_ACCESS_TOKEN "\n" : "ROSE/1 " ROSE_ACCESS_TOKEN "\n";
    if (sizeof(ROSE_ACCESS_TOKEN) < 2 || sizeof(ROSE_ACCESS_TOKEN) > 65)
        return false;
    struct timeval timeout = {.tv_sec = 2};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    char received[sizeof("ROSE/AUDIO/1 " ROSE_ACCESS_TOKEN "\n") - 1];
    size_t expected_size = strlen(expected);
    size_t offset = 0;
    const int64_t deadline = esp_timer_get_time() + 2000000;
    while (offset < expected_size)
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
        int count = recv(sock, received + offset, expected_size - offset, 0);
        if (count <= 0 || memcmp(received + offset, expected + offset, count))
            return false;
        offset += count;
    }
    char identity[32];
    int size = snprintf(identity, sizeof(identity), "%s %02x%02x%02x%02x%02x%02x\n", media ? "ROSE/AUDIO/1" : "ROSE/1",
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
                if (client_sock >= 0 || !authenticate(incoming, mac, false))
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

static void serve_audio(int sock, uint32_t control_id, uint32_t session)
                {
                    uint8_t input[960], output[1280];
                    size_t sent = 0, used = 0;
                    size_t transmitted = 0;
                    int64_t last_send = esp_timer_get_time();
                    int64_t queued_since = 0;
                    int one = 1;
                    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
                    // Cover the initial TCP retransmission interval (1.5 s at 32 KB/s).
                    media_capture = xStreamBufferCreate(49152, 1);
                    media_playback = xStreamBufferCreate(9600, 1);
                    if (!media_capture || !media_playback)
                    {
                        if (media_capture) vStreamBufferDelete(media_capture);
                        if (media_playback) vStreamBufferDelete(media_playback);
                        ESP_LOGE("rose_audio", "Could not allocate audio buffers");
                        return;
                    }
                    portENTER_CRITICAL(&media_lock);
                    atomic_store(&media_overflow, false);
                    atomic_store(&media_session, session);
                    portEXIT_CRITICAL(&media_lock);

                    while (tcp_connection_id() == control_id && !atomic_load(&media_overflow) &&
                           atomic_load(&media_stop_session) != session)
                    {
                        fd_set readable, writable;
                        FD_ZERO(&readable);
                        FD_ZERO(&writable);
                        size_t room = xStreamBufferSpacesAvailable(media_playback);
                        if (room)
                            FD_SET(sock, &readable);
                        if (sent == used)
                        {
                            size_t queued = xStreamBufferBytesAvailable(media_capture);
                            int64_t now = esp_timer_get_time();
                            if (!queued)
                                queued_since = 0;
                            else if (!queued_since)
                                queued_since = now;
                            if (queued >= 640 || (queued && now - queued_since >= 10000))
                            {
                                sent = 0;
                                used = xStreamBufferReceive(media_capture, output, sizeof(output), 0);
                                queued_since = 0;
                            }
                        }
                        if (used > sent)
                            FD_SET(sock, &writable);
                        struct timeval wait = {.tv_usec = 5000};
                        if (select(sock + 1, &readable, &writable, NULL, &wait) < 0)
                        {
                            ESP_LOGW("rose_audio", "Audio select failed: errno=%d", errno);
                            break;
                        }
                        if (FD_ISSET(sock, &readable))
                        {
                            int count = recv(sock, input, room < sizeof(input) ? room : sizeof(input), 0);
                            if (count <= 0 || xStreamBufferSend(media_playback, input, count, 0) != (size_t)count)
                            {
                                ESP_LOGW("rose_audio", "Audio input stopped: recv=%d errno=%d", count, count < 0 ? errno : 0);
                                break;
                            }
                        }
                        if (FD_ISSET(sock, &writable))
                        {
                            int count = send(sock, output + sent, used - sent, MSG_DONTWAIT);
                            if (count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
                                continue;
                            if (count <= 0)
                            {
                                ESP_LOGW("rose_audio", "Audio send failed: count=%d errno=%d", count, count < 0 ? errno : 0);
                                break;
                            }
                            sent += count;
                            transmitted += count;
                            last_send = esp_timer_get_time();
                        }
                    }
                    if (atomic_load(&media_overflow))
                        ESP_LOGW("rose_audio", "Audio capture buffer full: %u bytes queued, %u bytes sent, no send progress for %lld ms",
                                 (unsigned)xStreamBufferBytesAvailable(media_capture), (unsigned)transmitted,
                                 (long long)((esp_timer_get_time() - last_send) / 1000));
                    if (tcp_connection_id() != control_id)
                        ESP_LOGW("rose_audio", "Audio stopped after control connection changed");
                    portENTER_CRITICAL(&media_lock);
                    atomic_store(&media_session, 0);
                    portEXIT_CRITICAL(&media_lock);
                    vStreamBufferDelete(media_capture);
                    vStreamBufferDelete(media_playback);
                }

                void audio_tcp_server_task(void *pvParameters)
                {
                    if (rose_listen_port == UINT16_MAX)
                    {
                        ESP_LOGE("rose_audio", "The control port leaves no adjacent audio port");
                        vTaskDelete(NULL);
                        return;
                    }
                    uint8_t mac[6];
                    ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
                    uint32_t session = 0;
                    int one = 1;
                    const uint16_t port = rose_listen_port + 1;
                    for (;;)
                    {
                        int listener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
                        struct sockaddr_in address = {.sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = INADDR_ANY};
                        if (listener >= 0)
                            setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
                        if (listener < 0 || bind(listener, (struct sockaddr *)&address, sizeof(address)) < 0 || listen(listener, 1) < 0)
                        {
                            if (listener >= 0) close(listener);
                            ESP_LOGW("rose_audio", "Could not listen on TCP port %u", port);
                            vTaskDelay(pdMS_TO_TICKS(1000));
                            continue;
                        }
                        for (;;)
                        {
                            int sock = accept(listener, NULL, NULL);
                            if (sock < 0)
                                break;
                            uint32_t control_id = tcp_connection_id();
                            if (control_id && authenticate(sock, mac, true) && control_id == tcp_connection_id())
                            {
                                if (++session == 0) ++session;
                                serve_audio(sock, control_id, session);
                            }
                            close(sock);
                        }
                        close(listener);
                    }
                }
