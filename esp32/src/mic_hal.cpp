#include "board.h"

#if defined(WIGNET_HAS_MIC)

#include "mic_hal.h"
#include "audio_hal.h"
#include <Arduino.h>
#include <Wire.h>
#include <driver/i2s.h>
#include <esp_heap_caps.h>

namespace {

constexpr uint8_t ES7210_ADDRESS = 0x40;

bool writeReg(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(ES7210_ADDRESS);
  Wire.write(reg);
  Wire.write(value);
  if (Wire.endTransmission(true) == 0) return true;
  Serial.printf("[Mic] ES7210 write failed: reg 0x%02X\n", reg);
  return false;
}

// Waveshare's own sequence for this codec on these boards (the
// ESP32-S3-Touch-LCD-1.85C repository, Arduino/examples/08_esp_sr, the esp-bsp
// es7210 driver): I2S slave, plain stereo I2S 16-bit (MIC1 left, MIC2 right on
// SDOUT1, GPIO39), 16 kHz from a 256 x fs MCLK, 36 dB of gain. Not TDM:
// Arduino core 2.x's legacy I2S driver clocks a TDM frame the ES7210 does not
// follow (8 words of data in every 64, the rest zeros: a metallic,
// unintelligible voice, 2027-01-01).
bool initCodec() {
  const uint8_t seq[][2] = {
      {0x00, 0xFF}, {0x00, 0x32},               // software reset
      {0x09, 0x30}, {0x0A, 0x30},               // power-up timing
      {0x23, 0x2A}, {0x22, 0x0A}, {0x21, 0x2A}, {0x20, 0x0A}, // ADC high-pass
      {0x11, 0x60}, {0x12, 0x00},               // normal I2S, 16 bits, not TDM
      {0x40, 0xC3},                             // analog power, VMID
      {0x41, 0x70}, {0x42, 0x70},               // mic bias 2.87 V
      {0x43, 0x1D}, {0x44, 0x1D}, {0x45, 0x1D}, {0x46, 0x1D}, // 36 dB
      {0x47, 0x08}, {0x48, 0x08}, {0x49, 0x08}, {0x4A, 0x08}, // mics on
      // 16 kHz from 4.096 MHz: OSR 0x20, adc_div 1 with DLL and doubler, LRCK /256
      {0x07, 0x20}, {0x02, 0xC1}, {0x04, 0x01}, {0x05, 0x00},
      {0x06, 0x04},                             // DLL powered down
      {0x4B, 0x0F}, {0x4C, 0x0F},               // bias, ADC and PGA on
      {0x00, 0x71}, {0x00, 0x41},               // enable
  };
  for (const auto &e : seq) {
    if (!writeReg(e[0], e[1])) return false;
  }
  return true;
}

void stopCodec() {
  const uint8_t seq[][2] = {{0x47, 0xFF}, {0x48, 0xFF}, {0x49, 0xFF}, {0x4A, 0xFF},
                            {0x4B, 0xFF}, {0x4C, 0xFF}, {0x40, 0xC0}, {0x01, 0x7F},
                            {0x06, 0x07}};
  for (const auto &e : seq) writeReg(e[0], e[1]);
}

bool initI2s() {
  i2s_config_t config = {};
  config.mode = static_cast<i2s_mode_t>(I2S_MODE_MASTER | I2S_MODE_RX);
  config.sample_rate = MicHAL::SAMPLE_RATE;
  config.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  config.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  config.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  config.intr_alloc_flags = ESP_INTR_FLAG_LEVEL2;
  config.dma_buf_count = 8;
  config.dma_buf_len = 512;
  config.use_apll = true;
  config.fixed_mclk = MicHAL::SAMPLE_RATE * 256U;
  if (i2s_driver_install(I2S_NUM_0, &config, 0, nullptr) != ESP_OK) return false;
  i2s_pin_config_t pins = {};
  pins.mck_io_num = WIGNET_I2S_MCLK;
  pins.bck_io_num = WIGNET_I2S_BCLK;
  pins.ws_io_num = WIGNET_I2S_LRCK;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num = WIGNET_I2S_DIN;
  if (i2s_set_pin(I2S_NUM_0, &pins) != ESP_OK) {
    i2s_driver_uninstall(I2S_NUM_0);
    return false;
  }
  return true;
}

} // namespace

namespace MicHAL {

bool record(uint32_t seconds, int16_t **frames, size_t *frameCount) {
  *frames = nullptr;
  *frameCount = 0;
  if (AudioHAL::isPlaying()) return false;
  seconds = constrain(seconds, 1u, 10u);
  const size_t count = SAMPLE_RATE * seconds;
  int16_t *buffer = static_cast<int16_t *>(
      heap_caps_malloc(count * CHANNELS * sizeof(int16_t), MALLOC_CAP_SPIRAM));
  if (!buffer) return false;
  Wire.begin(WIGNET_I2C_SDA, WIGNET_I2C_SCL);
  // The clocks first: the ES7210 is a slave and needs MCLK to take its setup.
  if (!initI2s()) {
    free(buffer);
    return false;
  }
  delay(20);
  if (!initCodec()) {
    i2s_driver_uninstall(I2S_NUM_0);
    free(buffer);
    return false;
  }
  // Settle: the first ~100 ms after power-up are the ADC's high-pass filter.
  const size_t settleBytes = SAMPLE_RATE / 10 * CHANNELS * 2;
  uint8_t scratch[512];
  for (size_t got = 0; got < settleBytes;) {
    size_t n = 0;
    i2s_read(I2S_NUM_0, scratch, sizeof(scratch), &n, portMAX_DELAY);
    got += n;
  }
  size_t total = 0;
  const size_t wanted = count * CHANNELS * sizeof(int16_t);
  uint8_t *out = reinterpret_cast<uint8_t *>(buffer);
  while (total < wanted) {
    size_t n = 0;
    i2s_read(I2S_NUM_0, out + total, min(wanted - total, static_cast<size_t>(4096)), &n,
             portMAX_DELAY);
    total += n;
  }
  stopCodec();
  i2s_driver_uninstall(I2S_NUM_0);
  *frames = buffer;
  *frameCount = count;
  return true;
}

} // namespace MicHAL

#endif // WIGNET_HAS_MIC
