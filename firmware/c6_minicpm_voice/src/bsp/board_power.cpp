#include "board_power.h"
#include <Arduino.h>
#include <driver/gpio.h>
#include "../../epaper_config.h"

namespace {
constexpr uint8_t kTca9554Addr = 0x20;
constexpr uint8_t kRegOutput = 0x01;
constexpr uint8_t kRegConfig = 0x03;
constexpr uint8_t kOutputDirMask = EXIO_EPD_PWR | EXIO_AUDIO_PWR | EXIO_PA_CTRL | EXIO_LED_G | EXIO_VBAT_HOLD;
}  // namespace

bool BoardPower::init(i2c_master_bus_handle_t i2c_bus) {
    if (!i2c_bus) return false;
    if (!mutex_) {
        mutex_ = xSemaphoreCreateMutex();
        if (!mutex_) return false;
    }

    i2c_device_config_t cfg = {};
    cfg.dev_addr_length = I2C_ADDR_BIT_LEN_7;
    cfg.device_address = kTca9554Addr;
    cfg.scl_speed_hz = 100000;  // Matches verified 12_MicSpeakerTest baseline
    if (i2c_master_bus_add_device(i2c_bus, &cfg, &dev_) != ESP_OK) {
        return false;
    }

    // Read current registers first (like 12_MicSpeakerTest), then ensure
    // EXIO0 (EPD), EXIO1 (AudioVCC for ES8311 I2C), and EXIO5 (VBAT hold) are ON,
    // while EXIO3 (PA) and EXIO4 (LED) remain OFF.
    uint8_t cur_out = 0, cur_dir = 0xFF;
    uint8_t reg_out = kRegOutput, reg_dir = kRegConfig;
    esp_err_t err_out = ESP_FAIL;
    esp_err_t err_dir = ESP_FAIL;

    for (int attempt = 1; attempt <= 3; ++attempt) {
        (void)i2c_master_transmit_receive(dev_, &reg_out, 1, &cur_out, 1, 200);
        (void)i2c_master_transmit_receive(dev_, &reg_dir, 1, &cur_dir, 1, 200);

        out_state_ = static_cast<uint8_t>((cur_out | EXIO_VBAT_HOLD | EXIO_AUDIO_PWR | EXIO_EPD_PWR) & ~(EXIO_PA_CTRL | EXIO_LED_G));
        uint8_t next_dir = static_cast<uint8_t>(cur_dir & ~kOutputDirMask);

        uint8_t out_cmd[2] = {kRegOutput, out_state_};
        uint8_t dir_cmd[2] = {kRegConfig, next_dir};
        err_out = i2c_master_transmit(dev_, out_cmd, 2, 200);
        err_dir = (err_out == ESP_OK) ? i2c_master_transmit(dev_, dir_cmd, 2, 200) : err_out;
        if (err_out == ESP_OK && err_dir == ESP_OK) {
            Serial.printf("[PWR] TCA9554 init OK (out=0x%02X dir=0x%02X attempt=%d)\n", out_state_, next_dir, attempt);
            delay(50);
            return true;
        }
        Serial.printf("[PWR] TCA9554 attempt %d failed: out=%s dir=%s sda=%d scl=%d\n",
                      attempt, esp_err_to_name(err_out), esp_err_to_name(err_dir),
                      gpio_get_level(ESP32_I2C_SDA_PIN), gpio_get_level(ESP32_I2C_SCL_PIN));
        (void)i2c_master_bus_reset(i2c_bus);
        delay(100);
    }
    return false;
}

bool BoardPower::writeMask(uint8_t mask, bool high) {
    if (!dev_ || !mutex_) return false;
    if (xSemaphoreTake(mutex_, pdMS_TO_TICKS(300)) != pdTRUE) {
        return false;
    }
    uint8_t next = high ? (out_state_ | mask) : (out_state_ & ~mask);
    uint8_t cmd[2] = {kRegOutput, next};
    esp_err_t err = i2c_master_transmit(dev_, cmd, 2, 200);
    if (err == ESP_OK) {
        out_state_ = next;
    }
    xSemaphoreGive(mutex_);
    return err == ESP_OK;
}

bool BoardPower::setEpdPower(bool on) { return writeMask(EXIO_EPD_PWR, on); }
bool BoardPower::setAudioPower(bool on) { return writeMask(EXIO_AUDIO_PWR, on); }
bool BoardPower::setPaEnabled(bool on) { return writeMask(EXIO_PA_CTRL, on); }
bool BoardPower::setLed(bool on) { return writeMask(EXIO_LED_G, on); }
bool BoardPower::setVbatHold(bool on) { return writeMask(EXIO_VBAT_HOLD, on); }

void BoardPower::powerOffHardware() {
    setPaEnabled(false);
    // Keep EXIO1 (AudioVCC) HIGH: on battery EXIO5=0 cuts VSYS and all rails automatically;
    // on USB, keeping EXIO1=1 prevents unpowered ES8311 from clamping the shared I2C bus across soft resets.
    setLed(false);
    setEpdPower(false);
    delay(40);
    setVbatHold(false);
}

int BoardPower::readBatteryPercent() {
    // Voltage divider x2 on GPIO0
    uint32_t mv = 0;
    for (int i = 0; i < 8; ++i) {
        mv += analogReadMilliVolts(0);
    }
    int vbat_mv = static_cast<int>((mv / 8) * 2);
    // Linear rough estimate between 3.30 V (0%) and 4.15 V (100%)
    int pct = (vbat_mv - 3300) * 100 / (4150 - 3300);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return pct;
}
