#include "wake_word.h"
#include "config.h"
#include "iot_agent.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "esp_log.h"
#include "esp_ns.h"
#include "esp_partition.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_private/esp_gpio_reserve.h"
#include "esp_wn_models.h"
#include "model_path.h"
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#if defined(ROSE_MIC_BCLK_GPIO) || defined(ROSE_MIC_WS_GPIO) || defined(ROSE_MIC_DATA_GPIO)
#if !defined(ROSE_MIC_BCLK_GPIO) || !defined(ROSE_MIC_WS_GPIO) || !defined(ROSE_MIC_DATA_GPIO)
#error "Set all three ROSE_MIC_*_GPIO settings"
#endif
#define ROSE_STANDALONE_MIC 1
#endif

#ifndef ROSE_MIC_RIGHT_SLOT
#define ROSE_MIC_RIGHT_SLOT 0
#endif
#ifndef ROSE_MIC_NOISE_SUPPRESSION
#define ROSE_MIC_NOISE_SUPPRESSION 1
#endif

#define SAMPLE_RATE 16000
#define BLOCK_SAMPLES (SAMPLE_RATE / 100)
#define WAKE_TASK_PRIORITY (tskIDLE_PRIORITY + 2)
#define WAKE_YIELD_INTERVAL_US 40000
#define TONE_RATE 24000
#define TONE_BLOCK (TONE_RATE / 100)
#define TONE_BLOCKS 20
#define DEBUG_WAKE_START 11
#define DEBUG_WAKE_STOP 12
#define DEBUG_LIVE_START 13
#define DEBUG_LIVE_STOP 14
#define DEBUG_WAKE_RECORD 15
#define IO_TIMEOUT_MS 30
#define TX_DMA_BLOCKS 6
#define VOICE_CAPTURE_US 20000000LL
#define VOICE_END_RETRY_US 2000000LL
#define VOICE_REPLY_IDLE_US 30000000LL
#define VOICE_REPLY_MAX_US 120000000LL
#define VOICE_PLAY_MAX_BYTES 960

static const char *TAG = "rose_wake";

typedef struct
{
    uint8_t pins[ROSE_AUDIO_PIN_COUNT];
} audio_pins_t;

typedef struct
{
    i2s_chan_handle_t handle;
    bool running;
    bool reset_pins;
    uint8_t pins[3];
} audio_channel_t;

typedef struct
{
    srmodel_list_t *models;
    const esp_wn_iface_t *engine;
    model_iface_data_t *model;
    int16_t *chunk;
    size_t chunk_samples;
    size_t used;
    ns_handle_t ns;
} wake_detector_t;

typedef enum { AUDIO_START, AUDIO_STOP, AUDIO_PLAY_TONE, AUDIO_VOICE_COMMAND, AUDIO_DEBUG } audio_op_t;

typedef struct
{
    audio_op_t op;
    audio_pins_t pins;
    uint32_t connection_id;
    uint32_t voice_id;
    uint8_t opcode;
    const uint8_t *pcm;
    size_t pcm_bytes;
    uint16_t cmd_id;
    uint8_t seconds;
} audio_request_t;

typedef enum { VOICE_IDLE, VOICE_CAPTURE, VOICE_ENDING, VOICE_REPLY } voice_phase_t;

typedef struct
{
    voice_phase_t phase;
    uint32_t id;
    uint32_t connection_id;
    uint32_t next_id;
    uint32_t canceled_id;
    uint32_t canceled_connection_id;
    int64_t deadline;
    int64_t reply_limit;
    bool wrote_pcm;
    bool discard_rx;
} voice_session_t;

static _Atomic uint32_t valid_voice_event_id;

bool wake_word_event_is_current(uint32_t voice_id)
{
    return voice_id == atomic_load(&valid_voice_event_id);
}

/* Only boot and the serialized command dispatcher access these. The worker
 * owns the I2S handles and receives a copy of the pins. */
static QueueHandle_t audio_requests;
static QueueHandle_t audio_results;
static audio_pins_t configured_pins = {{255, 255, 255, 255, 255, 255}};
static uint32_t reserved_pins;

bool wake_word_uses_gpio(int gpio)
{
    return gpio >= 0 && gpio < 31 && (reserved_pins & (1U << gpio)) != 0;
}

static uint8_t validate_pins(const audio_pins_t *config, bool runtime, uint32_t *mask)
{
    *mask = 0;
    for (size_t start = 0; start < ROSE_AUDIO_PIN_COUNT; start += 3)
    {
        const uint8_t *triple = &config->pins[start];
        if (triple[0] == ROSE_AUDIO_PIN_UNUSED && triple[1] == ROSE_AUDIO_PIN_UNUSED &&
            triple[2] == ROSE_AUDIO_PIN_UNUSED)
            continue;

        for (size_t i = start; i < start + 3; ++i)
        {
            int pin = config->pins[i];
            if (pin >= 31 || !(i == 2 ? GPIO_IS_VALID_GPIO(pin) : GPIO_IS_VALID_OUTPUT_GPIO(pin)))
                return IOT_ERR_INVALID_ARG;
#ifdef CONFIG_IDF_TARGET_ESP32C6
            /* DevKitM-1 assignments exclude GPIO8/9 and unexposed flash pins. */
            if (runtime && (pin == 8 || pin == 9 || pin > 23))
                return IOT_ERR_INVALID_ARG;
#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG_ENABLED
            if (runtime && (pin == 12 || pin == 13))
                return IOT_ERR_RESOURCE_CONFLICT;
#endif
#endif
#if CONFIG_ESP_CONSOLE_UART_DEFAULT && CONFIG_IDF_TARGET_ESP32C6
            if (runtime && (pin == 16 || pin == 17))
                return IOT_ERR_RESOURCE_CONFLICT;
#elif CONFIG_ESP_CONSOLE_UART_CUSTOM
            if (runtime && (pin == CONFIG_ESP_CONSOLE_UART_TX_GPIO || pin == CONFIG_ESP_CONSOLE_UART_RX_GPIO))
                return IOT_ERR_RESOURCE_CONFLICT;
#endif
            uint32_t bit = 1U << pin;
            if (*mask & bit)
                return IOT_ERR_INVALID_ARG;
            /* A current I2S output can be driver-reserved by this module. */
            if (gpio_table[pin].in_use || gpio_signal_uses_gpio(pin) ||
                (!(reserved_pins & bit) && esp_gpio_is_reserved(bit)))
                return IOT_ERR_RESOURCE_CONFLICT;
            for (size_t uart = 0; uart < IOT_UART_NUM_MAX; ++uart)
            {
                if (uart_table[uart].in_use && (uart_table[uart].tx_pin == pin || uart_table[uart].rx_pin == pin))
                    return IOT_ERR_RESOURCE_CONFLICT;
            }
            *mask |= bit;
        }
    }
    return *mask ? 0 : IOT_ERR_INVALID_ARG;
}

static bool detector_start(wake_detector_t *detector)
{
    const esp_partition_t *partition = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, "model");
    uint32_t model_count = 0;
    if (!partition || esp_partition_read(partition, 0, &model_count, sizeof(model_count)) != ESP_OK || model_count != 1)
        return false;
#ifdef CONFIG_IDF_TARGET_ESP32C6
    char model_header[32];
    if (esp_partition_read(partition, sizeof(model_count), model_header, sizeof(model_header)) != ESP_OK ||
        memchr(model_header, '\0', sizeof(model_header)) == NULL ||
        strncmp(model_header, "wn9s_", sizeof("wn9s_") - 1) != 0)
    {
        ESP_LOGE(TAG, "ESP32-C6 requires a WakeNet9s model; upload the model partition with the firmware");
        return false;
    }
#endif
    detector->models = esp_srmodel_init("model");
    if (!detector->models)
        return false;
    const char *name = detector->models->model_name[0];
    if (strncmp(name, ESP_WN_PREFIX, strlen(ESP_WN_PREFIX)) != 0 ||
        !(detector->engine = esp_wn_handle_from_name(name)))
        return false;

    const esp_wn_iface_t *engine = detector->engine;
    detector->model = engine->create(name, DET_MODE_90);
    if (!detector->model || engine->get_samp_rate(detector->model) != SAMPLE_RATE ||
        engine->get_channel_num(detector->model) != 1)
        return false;
    int chunk_samples = engine->get_samp_chunksize(detector->model);
    if (chunk_samples <= 0 || !(detector->chunk = malloc((size_t)chunk_samples * sizeof(*detector->chunk))))
        return false;
    detector->chunk_samples = (size_t)chunk_samples;
    if (ROSE_MIC_NOISE_SUPPRESSION)
    {
        detector->ns = ns_pro_create(10, 0, SAMPLE_RATE);
        if (!detector->ns)
            ESP_LOGW(TAG, "Noise suppression unavailable; using raw microphone audio");
    }
    ESP_LOGI(TAG, "Listening with %s, noise suppression=%s", name, detector->ns ? "on" : "off");
    return true;
}

static void detector_stop(wake_detector_t *detector)
{
    if (detector->ns)
        ns_destroy(detector->ns);
    free(detector->chunk);
    if (detector->model)
        detector->engine->destroy(detector->model);
    if (detector->models)
        esp_srmodel_deinit(detector->models);
    *detector = (wake_detector_t){0};
}

static bool microphone_read(wake_detector_t *detector, i2s_chan_handle_t mic, int16_t pcm[BLOCK_SAMPLES])
{
    int32_t raw[BLOCK_SAMPLES];
    size_t bytes = 0;
    esp_err_t error = i2s_channel_read(mic, raw, sizeof(raw), &bytes, IO_TIMEOUT_MS);
    if (error != ESP_OK || bytes != sizeof(raw))
    {
        detector->used = 0;
        if (error != ESP_ERR_TIMEOUT)
        {
            ESP_LOGW(TAG, "Incomplete microphone frame: %s (%u bytes)", esp_err_to_name(error), (unsigned)bytes);
            vTaskDelay(1);
        }
        return false;
    }
    for (size_t i = 0; i < BLOCK_SAMPLES; ++i)
        pcm[i] = (int16_t)(raw[i] >> 16);
    return true;
}

static int detector_feed(wake_detector_t *detector, int16_t pcm[BLOCK_SAMPLES])
{
    int16_t filtered[BLOCK_SAMPLES];
    if (detector->ns)
        ns_process(detector->ns, pcm, filtered);
    const int16_t *samples = detector->ns ? filtered : pcm;
    int detected = 0;
    for (size_t offset = 0; offset < BLOCK_SAMPLES;)
    {
        size_t count = detector->chunk_samples - detector->used;
        if (count > BLOCK_SAMPLES - offset)
            count = BLOCK_SAMPLES - offset;
        memcpy(detector->chunk + detector->used, samples + offset, count * sizeof(*samples));
        offset += count;
        detector->used += count;
        if (detector->used == detector->chunk_samples)
        {
            int word = detector->engine->detect(detector->model, detector->chunk);
            if (word > 0)
            {
                ESP_LOGI(TAG, "Wake word detected: %s (index %d)", detector->models->model_name[0], word);
                detected = word;
            }
            detector->used = 0;
        }
    }
    return detected;
}

static esp_err_t start_channel_at_rate(audio_channel_t *audio, const uint8_t *pins, bool tx, unsigned rate)
{
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    channel.auto_clear_after_cb = tx;
    if (tx)
        channel.dma_desc_num = TX_DMA_BLOCKS;
    channel.dma_frame_num = rate / 100;
    i2s_std_config_t format = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(rate),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(tx ? I2S_DATA_BIT_WIDTH_16BIT : I2S_DATA_BIT_WIDTH_32BIT,
                                                       tx ? I2S_SLOT_MODE_STEREO : I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = pins[0],
            .ws = pins[1],
            .dout = tx ? pins[2] : I2S_GPIO_UNUSED,
            .din = tx ? I2S_GPIO_UNUSED : pins[2],
        },
    };
    if (!tx)
        format.slot_cfg.slot_mask = ROSE_MIC_RIGHT_SLOT ? I2S_STD_SLOT_RIGHT : I2S_STD_SLOT_LEFT;

    /* C6 supports two simplex masters on I2S0. A joint allocation forces
     * duplex, and IDF 5.5 can also pair separate channels with equal configs. */
    esp_err_t error = i2s_new_channel(&channel, tx ? &audio->handle : NULL, tx ? NULL : &audio->handle);
    if (error != ESP_OK)
        return error;
    memcpy(audio->pins, pins, sizeof(audio->pins));
    audio->reset_pins = true;
    error = i2s_channel_init_std_mode(audio->handle, &format);
    if (error != ESP_OK)
        return error;
    i2s_chan_info_t info;
    error = i2s_channel_get_info(audio->handle, &info);
    if (error != ESP_OK)
        return error;
    if (info.pair_chan || info.role != I2S_ROLE_MASTER)
        return ESP_ERR_INVALID_STATE;
    error = i2s_channel_enable(audio->handle);
    audio->running = error == ESP_OK;
    return error;
}

static esp_err_t start_channel(audio_channel_t *audio, const uint8_t *pins, bool tx)
{
    return start_channel_at_rate(audio, pins, tx, tx ? TONE_RATE : SAMPLE_RATE);
}

static esp_err_t park_speaker(audio_channel_t *audio, const uint8_t *pins)
{
    if (pins[0] == ROSE_AUDIO_PIN_UNUSED)
        return ESP_OK;
    memcpy(audio->pins, pins, sizeof(audio->pins));
    audio->reset_pins = true;
    gpio_config_t config = {.mode = GPIO_MODE_OUTPUT, .intr_type = GPIO_INTR_DISABLE};
    for (size_t i = 0; i < sizeof(audio->pins); ++i)
    {
        esp_err_t error = gpio_set_level(pins[i], 0);
        if (error != ESP_OK)
            return error;
        config.pin_bit_mask |= 1ULL << pins[i];
    }
    return gpio_config(&config);
}

static esp_err_t stop_channel(audio_channel_t *audio)
{
    if (audio->running)
    {
        esp_err_t error = i2s_channel_disable(audio->handle);
        if (error != ESP_OK)
            return error;
        audio->running = false;
    }
    if (audio->handle)
    {
        esp_err_t error = i2s_del_channel(audio->handle);
        if (error != ESP_OK)
            return error;
        audio->handle = NULL;
    }
    if (audio->reset_pins)
    {
        for (size_t i = 0; i < sizeof(audio->pins); ++i)
        {
            esp_err_t error = gpio_reset_pin(audio->pins[i]);
            if (error != ESP_OK)
                return error;
        }
        audio->reset_pins = false;
    }
    return ESP_OK;
}

static uint8_t stop_audio(audio_channel_t *rx, audio_channel_t *tx, wake_detector_t *detector)
{
    esp_err_t tx_error = stop_channel(tx);
    esp_err_t rx_error = stop_channel(rx);
    if (!rx->running)
        detector_stop(detector);
    if (tx_error == ESP_OK && rx_error == ESP_OK)
        return 0;
    ESP_LOGE(TAG, "I2S stop failed: TX=%s RX=%s", esp_err_to_name(tx_error), esp_err_to_name(rx_error));
    return IOT_ERR_DRIVER;
}

static bool write_tone_block(i2s_chan_handle_t tx, unsigned block)
{
    /* 1 kHz at 24 kHz, peak amplitude 6000/32768. Both slots are populated. */
    static const int16_t wave[] = {0, 1553, 3000, 4243, 5196, 5796, 6000, 5796, 5196, 4243, 3000, 1553,
                                  0, -1553, -3000, -4243, -5196, -5796, -6000, -5796, -5196, -4243, -3000, -1553};
    int16_t pcm[TONE_BLOCK * 2];
    for (unsigned i = 0; i < TONE_BLOCK; ++i)
    {
        int sample = wave[i % (sizeof(wave) / sizeof(wave[0]))];
        if (block == 0)
            sample = sample * (int)i / TONE_BLOCK;
        else if (block == TONE_BLOCKS - 1)
            sample = sample * (int)(TONE_BLOCK - 1 - i) / TONE_BLOCK;
        pcm[2 * i] = pcm[2 * i + 1] = (int16_t)sample;
    }
    size_t bytes = 0;
    esp_err_t error = i2s_channel_write(tx, pcm, sizeof(pcm), &bytes, IO_TIMEOUT_MS);
    if (error == ESP_OK && bytes == sizeof(pcm))
        return true;
    ESP_LOGW(TAG, "I2S test tone interrupted: %s (%u bytes)", esp_err_to_name(error), (unsigned)bytes);
    return false;
}

static void write_id(uint8_t payload[4], uint32_t id)
{
    for (unsigned i = 0; i < 4; ++i)
        payload[i] = (uint8_t)(id >> (i * 8));
}

static const char *wake_phrase(const wake_detector_t *detector, int word)
{
    const char *phrase = detector->engine->get_word_name
        ? detector->engine->get_word_name(detector->model, word) : NULL;
    return phrase && *phrase ? phrase : detector->models->model_name[0];
}

static void voice_begin(voice_session_t *voice, wake_detector_t *detector, int word, uint32_t connection_id)
{
    const char *phrase = wake_phrase(detector, word);
    uint8_t payload[4 + 128];
    size_t length = phrase ? strnlen(phrase, sizeof(payload) - 4) : 0;
    if (!length || length == sizeof(payload) - 4)
    {
        phrase = detector->models->model_name[0];
        length = strlen(phrase);
    }
    if (length > sizeof(payload) - 4)
        return;

    uint32_t id = ++voice->next_id;
    if (!id)
        id = ++voice->next_id;
    write_id(payload, id);
    memcpy(payload + 4, phrase, length);
    atomic_store(&valid_voice_event_id, id);
    if (!send_scoped_event(connection_id, id, EVENT_VOICE_WAKE, payload, length + 4))
    {
        atomic_store(&valid_voice_event_id, 0);
        return;
    }

    voice->id = id;
    voice->connection_id = connection_id;
    voice->canceled_id = 0;
    voice->phase = VOICE_CAPTURE;
    voice->deadline = esp_timer_get_time() + VOICE_CAPTURE_US;
}

static void voice_end_capture(voice_session_t *voice, int64_t now)
{
    if (voice->phase == VOICE_CAPTURE)
    {
        voice->phase = VOICE_ENDING;
        voice->deadline = now + VOICE_END_RETRY_US;
    }
    uint8_t payload[4];
    write_id(payload, voice->id);
    if (send_scoped_event(voice->connection_id, voice->id, EVENT_VOICE_CAPTURE_END, payload, sizeof(payload)))
    {
        voice->phase = VOICE_REPLY;
        voice->deadline = now + VOICE_REPLY_IDLE_US;
        voice->reply_limit = now + VOICE_REPLY_MAX_US;
    }
}

static void voice_capture(voice_session_t *voice, const int16_t pcm[BLOCK_SAMPLES])
{
    uint8_t payload[4 + BLOCK_SAMPLES * 2];
    write_id(payload, voice->id);
    for (size_t i = 0; i < BLOCK_SAMPLES; ++i)
    {
        uint16_t sample = (uint16_t)pcm[i];
        payload[4 + 2 * i] = (uint8_t)sample;
        payload[5 + 2 * i] = (uint8_t)(sample >> 8);
    }
    if (!send_scoped_event(voice->connection_id, voice->id, EVENT_VOICE_CAPTURE_DATA, payload, sizeof(payload)))
        voice_end_capture(voice, esp_timer_get_time());
}

static void voice_reset(voice_session_t *voice, wake_detector_t *detector)
{
    voice->phase = VOICE_IDLE;
    voice->discard_rx = voice->wrote_pcm;
    voice->wrote_pcm = false;
    detector->used = 0;
    if (detector->model && detector->engine->clean)
        detector->engine->clean(detector->model);
}

static uint8_t voice_abort(voice_session_t *voice, audio_channel_t *tx, wake_detector_t *detector)
{
    atomic_store(&valid_voice_event_id, 0);
    if (voice->phase == VOICE_IDLE)
        return 0;
    bool flush = voice->wrote_pcm;
    voice_reset(voice, detector);
    if (!flush)
        return 0;

    // Recreate TX to discard DMA contents, not just its software queue.
    uint8_t pins[3];
    memcpy(pins, tx->pins, sizeof(pins));
    esp_err_t error = stop_channel(tx);
    if (error == ESP_OK)
        error = start_channel(tx, pins, true);
    if (error == ESP_OK)
        return 0;
    ESP_LOGE(TAG, "Could not reset voice playback: %s", esp_err_to_name(error));
    return IOT_ERR_DRIVER;
}

static uint8_t voice_command(voice_session_t *voice, audio_channel_t *tx, wake_detector_t *detector,
                             const audio_request_t *request)
{
    if (request->connection_id != tcp_connection_id())
        return IOT_ERR_INVALID_STATE;
    if (voice->phase == VOICE_IDLE && request->opcode == CMD_VOICE_CANCEL &&
        request->voice_id == voice->canceled_id && request->connection_id == voice->canceled_connection_id)
        return 0;
    if (voice->phase == VOICE_IDLE || request->voice_id != voice->id || request->connection_id != voice->connection_id)
        return IOT_ERR_INVALID_STATE;

    int64_t now = esp_timer_get_time();
    switch (request->opcode)
    {
    case CMD_VOICE_STOP_CAPTURE:
        if (voice->phase == VOICE_CAPTURE || voice->phase == VOICE_ENDING)
            voice_end_capture(voice, now);
        return 0;
    case CMD_VOICE_CANCEL:
    {
        uint8_t result = voice_abort(voice, tx, detector);
        if (!result)
        {
            voice->canceled_id = request->voice_id;
            voice->canceled_connection_id = request->connection_id;
        }
        return result;
    }
    case CMD_VOICE_PLAY_DATA:
    {
        if (voice->phase != VOICE_REPLY || !tx->running)
            return IOT_ERR_INVALID_STATE;
        uint8_t stereo[VOICE_PLAY_MAX_BYTES * 2];
        for (size_t i = 0; i < request->pcm_bytes; i += 2)
        {
            stereo[2 * i] = stereo[2 * i + 2] = request->pcm[i];
            stereo[2 * i + 1] = stereo[2 * i + 3] = request->pcm[i + 1];
        }
        size_t written;
        voice->wrote_pcm = true;
        if (i2s_channel_write(tx->handle, stereo, request->pcm_bytes * 2, &written, IO_TIMEOUT_MS) != ESP_OK ||
            written != request->pcm_bytes * 2)
        {
            voice_abort(voice, tx, detector);
            return IOT_ERR_DRIVER;
        }
        voice->deadline = esp_timer_get_time() + VOICE_REPLY_IDLE_US;
        return 0;
    }
    case CMD_VOICE_FINISH_PLAYBACK:
        if (voice->phase != VOICE_REPLY)
            return IOT_ERR_INVALID_STATE;
        // One full TX DMA rotation (60 ms), plus one block and a tick for FIFO/scheduling.
        if (voice->wrote_pcm)
            vTaskDelay(pdMS_TO_TICKS((TX_DMA_BLOCKS + 1) * 10) + 1);
        voice_reset(voice, detector);
        return 0;
    default:
        return IOT_ERR_INVALID_ARG;
    }
}

static void wake_word_task(void *arg)
{
    audio_channel_t rx = {0}, tx = {0};
    wake_detector_t detector = {0};
    voice_session_t voice = {.next_id = esp_random()};
    bool enabled = false;
    unsigned tone_block = TONE_BLOCKS;
    bool debug_tone = false;
    uint32_t wake_test_connection = 0;
    uint32_t wake_media_session = 0;
    uint32_t live_session = 0;
    uint32_t live_control = 0;
    uint32_t record_connection = 0;
    uint16_t record_command = 0, record_frames = 0, recorded = 0;
    int64_t record_deadline = 0;
    int64_t last_wake_yield = esp_timer_get_time();
    uint8_t record_payload[4 + BLOCK_SAMPLES * sizeof(int16_t)];
    bool record_frame_pending = false;

    for (;;)
    {
        int64_t now = esp_timer_get_time();
        uint32_t connection_id = tcp_connection_id();
        if (live_session && (live_session != audio_tcp_session() || live_control != connection_id))
        {
            stop_audio(&rx, &tx, &detector);
            live_session = 0;
            enabled = false;
        }
        if (wake_test_connection && (wake_test_connection != connection_id ||
            (wake_media_session && wake_media_session != audio_tcp_session())))
        {
            stop_audio(&rx, &tx, &detector);
            wake_test_connection = 0;
            wake_media_session = 0;
            enabled = false;
        }
        if (debug_tone && tone_block == TONE_BLOCKS)
        {
            vTaskDelay(pdMS_TO_TICKS((TX_DMA_BLOCKS + 1) * 10) + 1);
            stop_channel(&tx);
            enabled = false;
            debug_tone = false;
        }
        if (record_connection && (record_connection != connection_id || now >= record_deadline || recorded == record_frames))
        {
            uint8_t status = recorded == record_frames ? 0
                : record_frame_pending ? IOT_ERR_RESOURCE_EXHAUSTED : IOT_ERR_DRIVER;
            if (status && record_connection == connection_id)
                ESP_LOGW(TAG, "Recording incomplete: %u/%u frames, %s", recorded, record_frames,
                         record_frame_pending ? "send queue stalled" : "I2S read deadline");
            if (stop_audio(&rx, &tx, &detector))
                status = IOT_ERR_DRIVER;
            enabled = false;
            uint8_t end[] = {record_command, record_command >> 8, status};
            send_scoped_event(record_connection, 0, EVENT_AUDIO_RECORD_END, end, sizeof(end));
            record_connection = 0;
        }
        if (voice.phase != VOICE_IDLE && (voice.connection_id != connection_id ||
            (voice.phase != VOICE_CAPTURE && now >= voice.deadline) ||
            (voice.phase == VOICE_REPLY && now >= voice.reply_limit)))
            voice_abort(&voice, &tx, &detector);
        if ((voice.phase == VOICE_CAPTURE && now >= voice.deadline) || voice.phase == VOICE_ENDING)
            voice_end_capture(&voice, now);
        if (voice.discard_rx && rx.running)
        {
            // Drop microphone samples buffered during the final playback DMA drain.
            if (i2s_channel_disable(rx.handle) == ESP_OK)
            {
                rx.running = i2s_channel_enable(rx.handle) == ESP_OK;
                if (!rx.running)
                    ESP_LOGE(TAG, "Could not resume microphone after playback");
            }
            voice.discard_rx = false;
        }

        audio_request_t request;
        bool streaming = enabled && (rx.running || tone_block < TONE_BLOCKS);
        if (xQueueReceive(audio_requests, &request, streaming ? 0 : portMAX_DELAY) == pdTRUE)
        {
            uint8_t result = 0;
            switch (request.op)
            {
            case AUDIO_DEBUG:
            {
                if (!connection_id || request.connection_id != connection_id)
                {
                    result = IOT_ERR_INVALID_STATE;
                    break;
                }
                if (request.seconds == DEBUG_WAKE_STOP)
                {
                    if (wake_test_connection)
                    {
                        result = stop_audio(&rx, &tx, &detector);
                        if (wake_media_session)
                        {
                            uint8_t end[1 + BLOCK_SAMPLES * sizeof(int16_t)] = {2};
                            audio_tcp_capture(wake_media_session, end, sizeof(end));
                        }
                        wake_test_connection = 0;
                        wake_media_session = 0;
                        enabled = false;
                    }
                    break;
                }
                if (request.seconds == DEBUG_LIVE_STOP)
                {
                    if (live_session)
                    {
                        result = stop_audio(&rx, &tx, &detector);
                        live_session = 0;
                        enabled = false;
                    }
                    break;
                }
                if (enabled)
                {
                    result = IOT_ERR_INVALID_STATE;
                    break;
                }
                if (request.seconds == DEBUG_LIVE_START)
                {
                    uint32_t session = audio_tcp_session();
                    if (!session || request.pins.pins[0] == ROSE_AUDIO_PIN_UNUSED ||
                        request.pins.pins[3] == ROSE_AUDIO_PIN_UNUSED)
                    {
                        result = IOT_ERR_NOT_BOUND;
                        break;
                    }
                    if (start_channel(&rx, request.pins.pins, false) != ESP_OK ||
                        start_channel_at_rate(&tx, request.pins.pins + 3, true, SAMPLE_RATE) != ESP_OK)
                    {
                        stop_audio(&rx, &tx, &detector);
                        result = IOT_ERR_DRIVER;
                        break;
                    }
                    live_control = connection_id;
                    live_session = session;
                    enabled = true;
                    break;
                }
                bool capture = request.seconds != 0;
                const uint8_t *pins = request.pins.pins + (capture ? 0 : 3);
                if (pins[0] == ROSE_AUDIO_PIN_UNUSED)
                {
                    result = IOT_ERR_NOT_BOUND;
                    break;
                }
                audio_channel_t *channel = capture ? &rx : &tx;
                bool wake_test = request.seconds == DEBUG_WAKE_START;
                uint32_t wake_media = request.seconds == DEBUG_WAKE_RECORD ? audio_tcp_session() : 0;
                if (request.seconds == DEBUG_WAKE_RECORD && !wake_media)
                {
                    result = IOT_ERR_NOT_BOUND;
                    break;
                }
                if (capture && park_speaker(&tx, request.pins.pins + 3) != ESP_OK)
                {
                    stop_audio(&rx, &tx, &detector);
                    result = IOT_ERR_DRIVER;
                    break;
                }
                if (wake_test && !detector_start(&detector))
                {
                    stop_audio(&rx, &tx, &detector);
                    result = IOT_ERR_DRIVER;
                    break;
                }
                if (start_channel(channel, pins, !capture) != ESP_OK)
                {
                    stop_audio(&rx, &tx, &detector);
                    result = IOT_ERR_DRIVER;
                    break;
                }
                enabled = true;
                if (wake_test || wake_media)
                {
                    wake_test_connection = connection_id;
                    wake_media_session = wake_media;
                }
                else if (capture)
                {
                    record_connection = request.connection_id;
                    record_command = request.cmd_id;
                    record_frames = request.seconds * 100;
                    recorded = 0;
                    record_frame_pending = false;
                    record_deadline = now + (request.seconds + 2) * 1000000LL;
                }
                else
                {
                    debug_tone = true;
                    tone_block = 0;
                }
                break;
            }
            case AUDIO_START:
                if (enabled)
                    break;
                result = stop_audio(&rx, &tx, &detector);
                if (result)
                    break;
                esp_err_t error = ESP_OK;
                if (request.pins.pins[0] != ROSE_AUDIO_PIN_UNUSED)
                {
                    if (!detector_start(&detector))
                    {
                        ESP_LOGE(TAG, "Could not initialize WakeNet; check the model partition");
                        error = ESP_FAIL;
                    }
                    else
                        error = start_channel(&rx, request.pins.pins, false);
                }
                if (error == ESP_OK && request.pins.pins[3] != ROSE_AUDIO_PIN_UNUSED)
                    error = start_channel(&tx, request.pins.pins + 3, true);
                if (error == ESP_OK)
                    enabled = true;
                else
                {
                    ESP_LOGE(TAG, "Audio start failed: %s", esp_err_to_name(error));
                    stop_audio(&rx, &tx, &detector);
                    result = error == ESP_ERR_NO_MEM ? IOT_ERR_NO_MEM : IOT_ERR_DRIVER;
                }
                break;
            case AUDIO_STOP:
                enabled = false;
                live_session = 0;
                wake_test_connection = 0;
                wake_media_session = 0;
                record_connection = 0;
                debug_tone = false;
                tone_block = TONE_BLOCKS;
                atomic_store(&valid_voice_event_id, 0);
                voice.phase = VOICE_IDLE;
                voice.wrote_pcm = false;
                voice.discard_rx = false;
                voice.canceled_id = 0;
                result = stop_audio(&rx, &tx, &detector);
                break;
            case AUDIO_PLAY_TONE:
                if (!enabled || !tx.running)
                    result = IOT_ERR_INVALID_STATE;
                else if (tone_block < TONE_BLOCKS || voice.phase != VOICE_IDLE)
                    result = IOT_ERR_RESOURCE_EXHAUSTED;
                else
                    tone_block = 0;
                break;
            case AUDIO_VOICE_COMMAND:
                result = voice_command(&voice, &tx, &detector, &request);
                break;
            }
            xQueueSend(audio_results, &result, portMAX_DELAY);
            continue;
        }

        if (live_session)
        {
            int16_t mono[BLOCK_SAMPLES];
            if (microphone_read(&detector, rx.handle, mono))
                audio_tcp_capture(live_session, mono, sizeof(mono));
            if (audio_tcp_playback(live_session, mono, sizeof(mono)))
            {
                int16_t stereo[BLOCK_SAMPLES * 2];
                for (size_t i = 0; i < BLOCK_SAMPLES; ++i)
                    stereo[2 * i] = stereo[2 * i + 1] = mono[i];
                size_t bytes;
                if (i2s_channel_write(tx.handle, stereo, sizeof(stereo), &bytes, IO_TIMEOUT_MS) != ESP_OK || bytes != sizeof(stereo))
                {
                    ESP_LOGW(TAG, "Live I2S playback failed");
                    stop_audio(&rx, &tx, &detector);
                    live_session = 0;
                    enabled = false;
                }
            }
        }
        else if (record_connection)
        {
            if (!record_frame_pending)
            {
                int16_t pcm[BLOCK_SAMPLES];
                if (microphone_read(&detector, rx.handle, pcm))
                {
                    record_payload[0] = record_command;
                    record_payload[1] = record_command >> 8;
                    record_payload[2] = recorded;
                    record_payload[3] = recorded >> 8;
                    memcpy(record_payload + 4, pcm, sizeof(pcm));
                    record_frame_pending = true;
                }
            }
            if (record_frame_pending)
            {
                if (send_scoped_event(record_connection, 0, EVENT_AUDIO_RECORD_DATA, record_payload, sizeof(record_payload)))
                {
                    ++recorded;
                    record_frame_pending = false;
                }
                else
                    vTaskDelay(1);
            }
        }
        else if (rx.running)
        {
            int16_t pcm[BLOCK_SAMPLES];
            if (microphone_read(&detector, rx.handle, pcm))
            {
                if (wake_test_connection)
                {
                    if (wake_media_session)
                    {
                        uint8_t frame[1 + sizeof(pcm)] = {0};
                        memcpy(frame + 1, pcm, sizeof(pcm));
                        audio_tcp_capture(wake_media_session, frame, sizeof(frame));
                        continue;
                    }
                    int word = detector_feed(&detector, pcm);
                    if (word > 0)
                    {
                        const char *phrase = wake_phrase(&detector, word);
                        send_scoped_event(wake_test_connection, 0, EVENT_AUDIO_WAKE_TEST, phrase, strnlen(phrase, 128));
                    }
                }
                else if (voice.phase == VOICE_IDLE)
                {
                    int word = detector_feed(&detector, pcm);
                    if (word && enabled && tx.running && tone_block == TONE_BLOCKS && connection_id)
                        voice_begin(&voice, &detector, word, connection_id);
                }
                if (voice.phase == VOICE_CAPTURE)
                    voice_capture(&voice, pcm);
            }
        }
        if (tone_block < TONE_BLOCKS && !write_tone_block(tx.handle, tone_block++))
            tone_block = TONE_BLOCKS;
        if (detector.model && esp_timer_get_time() - last_wake_yield >= WAKE_YIELD_INTERVAL_US)
        {
            // DMA may remain backlogged during inference, so reads alone cannot yield to idle.
            vTaskDelay(1);
            last_wake_yield = esp_timer_get_time();
        }
    }
}

static uint8_t submit_audio(const audio_request_t *request)
{
    if (!audio_requests)
    {
        if (request->op != AUDIO_START && request->op != AUDIO_DEBUG)
            return request->op == AUDIO_STOP ? 0 : IOT_ERR_INVALID_STATE;
        audio_requests = xQueueCreate(1, sizeof(audio_request_t));
        audio_results = xQueueCreate(1, sizeof(uint8_t));
        if (!audio_requests || !audio_results || xTaskCreate(wake_word_task, "rose_wake", 8192, NULL, WAKE_TASK_PRIORITY, NULL) != pdPASS)
        {
            if (audio_requests)
                vQueueDelete(audio_requests);
            if (audio_results)
                vQueueDelete(audio_results);
            audio_requests = audio_results = NULL;
            return IOT_ERR_NO_MEM;
        }
    }

    uint8_t result;
    xQueueSend(audio_requests, request, portMAX_DELAY);
    xQueueReceive(audio_results, &result, portMAX_DELAY);
    return result;
}

static uint8_t request_audio(audio_op_t op)
{
    audio_request_t request = {.op = op, .pins = configured_pins};
    return submit_audio(&request);
}

uint8_t wake_word_voice_command(uint32_t connection_id, uint8_t opcode, const uint8_t *payload, size_t length)
{
    if (opcode == CMD_VOICE_PLAY_DATA ? (length <= 4 || length > 4 + VOICE_PLAY_MAX_BYTES || length % 2) : length != 4)
        return IOT_ERR_INVALID_ARG;
    uint32_t id = (uint32_t)payload[0] | (uint32_t)payload[1] << 8 |
                  (uint32_t)payload[2] << 16 | (uint32_t)payload[3] << 24;
    if (!id)
        return IOT_ERR_INVALID_ARG;
    audio_request_t request = {.op = AUDIO_VOICE_COMMAND, .opcode = opcode, .voice_id = id,
                               .connection_id = connection_id, .pcm = payload + 4, .pcm_bytes = length - 4};
    return submit_audio(&request);
}

uint8_t wake_word_configure_audio(const uint8_t *pins, size_t count)
{
    if (count != 0 && count != ROSE_AUDIO_PIN_COUNT)
        return IOT_ERR_INVALID_ARG;
    audio_pins_t next;
    memset(next.pins, ROSE_AUDIO_PIN_UNUSED, sizeof(next.pins));
    uint32_t mask = 0;
    if (count)
    {
        memcpy(next.pins, pins, sizeof(next.pins));
        uint8_t result = validate_pins(&next, true, &mask);
        if (result)
            return result;
    }
    uint8_t result = request_audio(AUDIO_STOP);
    if (result)
        return result;
    configured_pins = next;
    reserved_pins = mask;
    return 0;
}

uint8_t wake_word_enable_audio(bool enable)
{
    if (enable && !reserved_pins)
        return IOT_ERR_NOT_BOUND;
    return request_audio(enable ? AUDIO_START : AUDIO_STOP);
}

uint8_t wake_word_play_test_tone(void)
{
    return request_audio(AUDIO_PLAY_TONE);
}

uint8_t wake_word_debug_audio(uint32_t connection_id, uint16_t cmd_id, uint8_t seconds)
{
    bool stopping = seconds == DEBUG_WAKE_STOP || seconds == DEBUG_LIVE_STOP;
    if (seconds > DEBUG_WAKE_RECORD || (!reserved_pins && !stopping))
        return IOT_ERR_INVALID_ARG;
    if (stopping && !audio_requests)
        return 0;
    audio_request_t request = {.op = AUDIO_DEBUG, .pins = configured_pins,
                               .connection_id = connection_id, .cmd_id = cmd_id, .seconds = seconds};
    return submit_audio(&request);
}

void wake_word_start(void)
{
#ifdef ROSE_STANDALONE_MIC
    const int bclk = ROSE_MIC_BCLK_GPIO, ws = ROSE_MIC_WS_GPIO, data = ROSE_MIC_DATA_GPIO;
    const audio_pins_t standalone = {{bclk, ws, data, 255, 255, 255}};
    uint32_t mask;
    if (bclk < 0 || ws < 0 || data < 0 || bclk >= 31 || ws >= 31 || data >= 31 ||
        validate_pins(&standalone, false, &mask))
    {
        ESP_LOGE(TAG, "Standalone microphone pins are invalid or already assigned");
        return;
    }
    configured_pins = standalone;
    reserved_pins = mask;
    if (wake_word_enable_audio(true))
        ESP_LOGE(TAG, "Could not start standalone microphone");
#endif
}
