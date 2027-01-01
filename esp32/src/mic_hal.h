#pragma once
#include <stddef.h>
#include <stdint.h>

// The ES7210 microphone ADC (WIGNET_HAS_MIC): the round 1.85B
// (docs/lcd_185.md). Bring-up only for now: a capture for the USB bench
// (usb_console.cpp `rec`), no capability declared and nothing sent to the
// platform.
namespace MicHAL {

constexpr uint32_t SAMPLE_RATE = 16000; // as Waveshare's 08_esp_sr example
constexpr int CHANNELS = 2;              // MIC1 left, MIC2 right

// Records `seconds` (1-10) of 16-bit frames of CHANNELS samples (MIC1, MIC2)
// into a PSRAM buffer it allocates; the caller frees it with free().
// False if the codec does not answer, a sound is playing (the speaker shares
// the I2S clocks) or there is no memory.
bool record(uint32_t seconds, int16_t **frames, size_t *frameCount);

} // namespace MicHAL
