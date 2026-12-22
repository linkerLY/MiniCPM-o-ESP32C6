#pragma once
#include <stdint.h>
#include <driver/i2c_master.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>

// TCA9554 I/O expander bit masks (matches schematic ESP32-C6-ePaper-1.54)
constexpr uint8_t EXIO_EPD_PWR   = (1u << 0);  // EPD3V3 DC-DC enable
constexpr uint8_t EXIO_AUDIO_PWR = (1u << 1);  // AudioVCC (ES8311 + MIC) enable
constexpr uint8_t EXIO_PA_CTRL   = (1u << 3);  // NS4150B speaker amp enable
constexpr uint8_t EXIO_LED_G     = (1u << 4);  // Green status LED
constexpr uint8_t EXIO_VBAT_HOLD = (1u << 5);  // Q4 battery main power latch

class BoardPower {
public:
    bool init(i2c_master_bus_handle_t i2c_bus);
    bool setEpdPower(bool on);
    bool setAudioPower(bool on);
    bool setPaEnabled(bool on);
    bool setLed(bool on);
    bool setVbatHold(bool on);
    void powerOffHardware();
    int readBatteryPercent();

private:
    bool writeMask(uint8_t mask, bool high);
    i2c_master_dev_handle_t dev_ = nullptr;
    SemaphoreHandle_t mutex_ = nullptr;
    uint8_t out_state_ = 0;
};
