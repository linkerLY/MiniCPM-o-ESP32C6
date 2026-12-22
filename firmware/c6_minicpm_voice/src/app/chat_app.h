#pragma once
#include <stdint.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include "../bsp/board_power.h"
#include "../audio/audio_engine.h"
#include "../net/ws_client.h"
#include "../ui/epaper_ui.h"

enum class AppMode : uint8_t {
    StandbySleep = 0,
    Connecting,
    Chatting,
};

// Coordinates one-button PWR toggle, BOOT barge-in, Wi-Fi modem-sleep,
// protocol-v1 WebSocket state, ePaper mood updates, and 5-min auto power-off.
class ChatApp {
public:
    void setup();
    void loop();

private:
    static void onWsText(const char* text, size_t len, void* user);
    static void onWsBinary(const uint8_t* data, size_t len, void* user);
    static void onUplinkFrame(const uint8_t* data, size_t len, void* user);
    static void captureTaskEntry(void* arg);
    static void playbackTaskEntry(void* arg);

    void toggleChat();
    void startChat();
    void stopChat();
    void bargeIn();
    void shutdownNow();
    bool ensureConnected();
    void pollButtons();
    void drainUplinkQueue();

    struct UplinkPacket {
        uint16_t len;
        uint8_t data[kProtoHdrBytes + kAdpcmMaxBytes];
    };

    BoardPower power_;
    AudioEngine audio_;
    WsClient ws_;
    EpaperUi ui_;
    QueueHandle_t uplink_queue_ = nullptr;

    bool hw_ready_ = false;
    AppMode mode_ = AppMode::StandbySleep;
    uint32_t active_turn_id_ = 0;
    uint32_t last_activity_ms_ = 0;
    uint32_t last_credit_ms_ = 0;
    uint32_t last_ping_ms_ = 0;
    uint32_t next_reconnect_ms_ = 0;

    // Button debounce / long-press tracking
    int pwr_last_raw_ = HIGH;
    int pwr_stable_ = HIGH;
    uint32_t pwr_changed_ms_ = 0;
    uint32_t pwr_press_start_ms_ = 0;
    bool pwr_long_fired_ = false;

    int boot_last_raw_ = HIGH;
    int boot_stable_ = HIGH;
    uint32_t boot_changed_ms_ = 0;
};
