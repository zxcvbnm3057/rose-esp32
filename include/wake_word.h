#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define ROSE_AUDIO_PIN_COUNT 6
#define ROSE_AUDIO_PIN_UNUSED UINT8_MAX

bool wake_word_uses_gpio(int gpio);
bool wake_word_event_is_current(uint32_t voice_id);

/* Command-dispatcher APIs returning an IOT_ERR_* code, or zero on success. */
uint8_t wake_word_configure_audio(const uint8_t *pins, size_t count);
uint8_t wake_word_enable_audio(bool enable);
uint8_t wake_word_play_test_tone(void);
uint8_t wake_word_debug_audio(uint32_t connection_id, uint16_t cmd_id, uint8_t seconds);
uint8_t wake_word_voice_command(uint32_t connection_id, uint8_t opcode, const uint8_t *payload, size_t length);
