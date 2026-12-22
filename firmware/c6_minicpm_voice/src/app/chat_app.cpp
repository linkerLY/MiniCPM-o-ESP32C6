#include "chat_app.h"
#include <Arduino.h>
#include <WiFi.h>
#include <driver/i2c_master.h>
#include <string.h>
#include "../../epaper_config.h"

#if __has_include("../../wifi_secrets.h")
#include "../../wifi_secrets.h"
#endif

#ifndef WIFI_SSID
#define WIFI_SSID       "YOUR_WIFI_SSID"
#endif
#ifndef WIFI_PASS
#define WIFI_PASS       "YOUR_WIFI_PASSWORD"
#endif
#ifndef SERVER_HOST
#define SERVER_HOST     "192.168.31.100"
#endif
#ifndef SERVER_PORT
#define SERVER_PORT     8765
#endif
#ifndef DEVICE_ID
#define DEVICE_ID       "c6-01"
#endif
#ifndef DEVICE_TOKEN
#define DEVICE_TOKEN    "change-me-c6-home"
#endif

namespace {
constexpr uint32_t kIdlePowerOffMs = 5UL * 60UL * 1000UL;  // 5 minutes auto hardware off
constexpr uint32_t kPwrLongPressMs = 3000UL;
constexpr uint32_t kCreditIntervalMs = 200UL;
constexpr uint32_t kPingIntervalMs = 15000UL;

ChatApp* g_app = nullptr;

// Minimal integer JSON field extractor (avoids ArduinoJson dependency / heap churn)
uint32_t jsonGetUint(const char* json, const char* key, uint32_t def = 0) {
    char pat[40];
    snprintf(pat, sizeof(pat), "\"%s\":", key);
    const char* p = strstr(json, pat);
    if (!p) return def;
    p += strlen(pat);
    while (*p == ' ' || *p == '\t') ++p;
    return static_cast<uint32_t>(strtoul(p, nullptr, 10));
}
}  // namespace

void ChatApp::setup() {
    g_app = this;
    Serial.begin(115200);
    delay(1500);
    Serial.println("\n=== C6 MiniCPM-o 4.5 One-Button Voice Buddy ===");

    pinMode(BOOT_BUTTON_PIN, INPUT_PULLUP);
    pinMode(PWR_BUTTON_PIN, INPUT_PULLUP);
    pinMode(SD_CS_PIN, OUTPUT);
    digitalWrite(SD_CS_PIN, HIGH);
    pinMode(EPD_CS_PIN, OUTPUT);
    digitalWrite(EPD_CS_PIN, HIGH);

    i2c_master_bus_handle_t i2c_bus = nullptr;
    i2c_master_bus_config_t bus_cfg = {};
    bus_cfg.i2c_port = ESP32_I2C_DEV_NUM;
    bus_cfg.sda_io_num = ESP32_I2C_SDA_PIN;
    bus_cfg.scl_io_num = ESP32_I2C_SCL_PIN;
    bus_cfg.clk_source = I2C_CLK_SRC_DEFAULT;
    bus_cfg.glitch_ignore_cnt = 7;
    bus_cfg.flags.enable_internal_pullup = true;
    if (i2c_new_master_bus(&bus_cfg, &i2c_bus) != ESP_OK) {
        Serial.println("[ERR] I2C init failed");
        return;
    }

    if (!power_.init(i2c_bus)) {
        Serial.println("[ERR] TCA9554 power init failed");
        return;
    }

    uplink_queue_ = xQueueCreate(24, sizeof(UplinkPacket));
    if (!uplink_queue_) {
        Serial.println("[ERR] Uplink queue alloc failed");
        return;
    }

    // Keep Wi-Fi in STA mode with modem-sleep enabled for low power during silence.
    // BLE is intentionally NEVER initialized (avoids Core 3.3.0 BLE deinit assert).
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(true);

    ui_.init(&power_);
    if (!audio_.init(&power_, i2c_bus, 92, 38)) {
        ui_.flushNow(UiMood::Error, "AUDIO ERR", power_.readBatteryPercent());
        return;
    }
    audio_.setUplinkCallback(onUplinkFrame, this);
    ws_.setCallbacks(onWsText, onWsBinary, this);

    xTaskCreate(captureTaskEntry, "c6_cap", 6144, this, 4, nullptr);
    xTaskCreate(playbackTaskEntry, "c6_play", 6144, this, 4, nullptr);

    // Wait for initial PWR button release if booted via PWR press
    uint32_t wait_dl = millis() + 2000;
    while (digitalRead(PWR_BUTTON_PIN) == LOW && millis() < wait_dl) {
        delay(20);
    }

    last_activity_ms_ = millis();
    hw_ready_ = true;
    Serial.println("[APP] Ready. Auto-starting chat session...");
    startChat();
}

void ChatApp::captureTaskEntry(void* arg) {
    auto* self = static_cast<ChatApp*>(arg);
    for (;;) {
        self->audio_.tickCapture();
    }
}

void ChatApp::playbackTaskEntry(void* arg) {
    auto* self = static_cast<ChatApp*>(arg);
    for (;;) {
        self->audio_.tickPlayback();
    }
}

void ChatApp::onUplinkFrame(const uint8_t* data, size_t len, void* user) {
    auto* self = static_cast<ChatApp*>(user);
    if (self->mode_ != AppMode::Chatting || !self->uplink_queue_ || len > (kProtoHdrBytes + kAdpcmMaxBytes)) {
        return;
    }
    UplinkPacket pkt;
    pkt.len = static_cast<uint16_t>(len);
    memcpy(pkt.data, data, len);
    (void)xQueueSend(self->uplink_queue_, &pkt, 0);
}

void ChatApp::drainUplinkQueue() {
    if (!uplink_queue_ || !ws_.connected()) return;
    UplinkPacket pkt;
    int sent = 0;
    while (sent < 8 && xQueueReceive(uplink_queue_, &pkt, 0) == pdTRUE) {
        if (!ws_.sendBinary(pkt.data, pkt.len)) {
            break;
        }
        sent++;
    }
}

void ChatApp::onWsText(const char* text, size_t len, void* user) {
    (void)len;
    auto* self = static_cast<ChatApp*>(user);
    Serial.printf("[WS-RX] %s\n", text);

    if (strstr(text, "\"audio.start\"")) {
        uint32_t tid = jsonGetUint(text, "turn_id", self->active_turn_id_ + 1);
        self->active_turn_id_ = tid;
        self->audio_.beginTurnPlayback(tid);
        self->last_activity_ms_ = millis();
    } else if (strstr(text, "\"audio.end\"")) {
        uint32_t tid = jsonGetUint(text, "turn_id", self->active_turn_id_);
        self->audio_.endTurnPlayback(tid);
        self->last_activity_ms_ = millis();
    } else if (strstr(text, "\"state.update\"")) {
        int bat = self->power_.readBatteryPercent();
        if (strstr(text, "\"listening\"")) {
            self->audio_.clearAwaitingPlayback();
            self->ui_.setMood(UiMood::Listening, "LISTENING", bat);
        } else if (strstr(text, "\"thinking\"")) {
            self->ui_.setMood(UiMood::Thinking, "THINKING", bat);
        } else if (strstr(text, "\"speaking\"")) {
            self->ui_.setMood(UiMood::Speaking, "SPEAKING", bat);
        } else if (strstr(text, "\"idle\"")) {
            self->audio_.clearAwaitingPlayback();
            self->ui_.setMood(UiMood::Sleep, "PAUSED", bat);
        } else if (strstr(text, "\"error\"")) {
            self->audio_.clearAwaitingPlayback();
            self->ui_.setMood(UiMood::Error, "ERR RETRY", bat);
        }
    }
}

void ChatApp::onWsBinary(const uint8_t* data, size_t len, void* user) {
    auto* self = static_cast<ChatApp*>(user);
    if (self->mode_ != AppMode::Chatting) return;
    if (self->audio_.pushDownlinkFrame(data, len)) {
        self->last_activity_ms_ = millis();
    }
}

bool ChatApp::ensureConnected() {
    if (WiFi.status() != WL_CONNECTED) {
        Serial.printf("[WIFI] Connecting to %s ...\n", WIFI_SSID);
        WiFi.begin(WIFI_SSID, WIFI_PASS);
        uint32_t dl = millis() + 12000;
        while (WiFi.status() != WL_CONNECTED && millis() < dl) {
            delay(100);
        }
        if (WiFi.status() != WL_CONNECTED) {
            Serial.println("[WIFI] Connect failed");
            return false;
        }
        Serial.printf("[WIFI] Connected, IP=%s\n", WiFi.localIP().toString().c_str());
    }

    if (!ws_.connected()) {
        char path[160];
        snprintf(path, sizeof(path), "/ws?device_id=%s&token=%s", DEVICE_ID, DEVICE_TOKEN);
        Serial.printf("[WS] Connecting ws://%s:%u%s\n", SERVER_HOST, static_cast<unsigned>(SERVER_PORT), path);
        if (!ws_.connect(SERVER_HOST, SERVER_PORT, path, 5000)) {
            return false;
        }
        char hello[160];
        snprintf(
            hello,
            sizeof(hello),
            "{\"type\":\"session.hello\",\"device_id\":\"%s\",\"sample_rate\":16000,\"codec\":\"adpcm\",\"rx_buf_bytes\":%u}",
            DEVICE_ID,
            static_cast<unsigned>(kRxBufBytes));
        ws_.sendText(hello);
    }
    return true;
}

void ChatApp::startChat() {
    last_activity_ms_ = millis();
    mode_ = AppMode::Connecting;
    ui_.setMood(UiMood::Connecting, "CONNECTING", power_.readBatteryPercent());
    audio_.powerUpAudio();
    audio_.playStartChime();

    if (ensureConnected()) {
        ws_.sendText("{\"type\":\"chat.start\"}");
        audio_.setListening(true);
        mode_ = AppMode::Chatting;
        ui_.setMood(UiMood::Listening, "LISTENING", power_.readBatteryPercent());
        Serial.println("[APP] Chat started");
    } else {
        mode_ = AppMode::Connecting;
        next_reconnect_ms_ = millis() + 3000;
        ui_.setMood(UiMood::Error, "NO SERVER", power_.readBatteryPercent());
    }
}

void ChatApp::stopChat() {
    Serial.println("[APP] Chat stopped (standby low power)");
    audio_.setListening(false);
    audio_.abortPlayback(active_turn_id_);
    if (ws_.connected()) {
        ws_.sendText("{\"type\":\"chat.stop\"}");
    }
    audio_.playStopChime();
    audio_.powerDownAudio();
    if (uplink_queue_) xQueueReset(uplink_queue_);
    mode_ = AppMode::StandbySleep;
    last_activity_ms_ = millis();
    ui_.setMood(UiMood::Sleep, "PAUSED", power_.readBatteryPercent());
}

void ChatApp::toggleChat() {
    if (mode_ == AppMode::Chatting || mode_ == AppMode::Connecting) {
        stopChat();
    } else {
        startChat();
    }
}

void ChatApp::bargeIn() {
    if (mode_ != AppMode::Chatting) {
        startChat();
        return;
    }
    Serial.printf("[APP] Barge-in turn=%lu\n", static_cast<unsigned long>(active_turn_id_));
    audio_.abortPlayback(active_turn_id_);
    if (ws_.connected()) {
        char msg[64];
        snprintf(msg, sizeof(msg), "{\"type\":\"barge_in\",\"turn_id\":%lu}", static_cast<unsigned long>(active_turn_id_));
        ws_.sendText(msg);
    }
    last_activity_ms_ = millis();
    ui_.setMood(UiMood::Listening, "LISTENING", power_.readBatteryPercent());
}

void ChatApp::shutdownNow() {
    Serial.println("[APP] Powering off hardware (EXIO5=0)");
    audio_.setListening(false);
    audio_.abortPlayback(active_turn_id_);
    if (ws_.connected()) {
        ws_.sendText("{\"type\":\"chat.stop\"}");
        ws_.disconnect();
    }
    audio_.powerDownAudio();
    ui_.flushNow(UiMood::Sleep, "BYE ZZ", power_.readBatteryPercent());
    power_.powerOffHardware();
    // If USB-powered, stay quiet until reset/button press
    for (;;) {
        delay(500);
        if (digitalRead(PWR_BUTTON_PIN) == LOW || digitalRead(BOOT_BUTTON_PIN) == LOW) {
            ESP.restart();
        }
    }
}

void ChatApp::pollButtons() {
    uint32_t now = millis();

    // PWR (GPIO2): short press toggles chat ON/OFF, long press >=3s powers off
    int pwr_raw = digitalRead(PWR_BUTTON_PIN);
    if (pwr_raw != pwr_last_raw_) {
        pwr_last_raw_ = pwr_raw;
        pwr_changed_ms_ = now;
    }
    if (pwr_raw != pwr_stable_ && (now - pwr_changed_ms_) >= 30) {
        pwr_stable_ = pwr_raw;
        if (pwr_stable_ == LOW) {
            pwr_press_start_ms_ = now;
            pwr_long_fired_ = false;
        } else if (!pwr_long_fired_) {
            toggleChat();
        }
    }
    if (pwr_stable_ == LOW && !pwr_long_fired_ && (now - pwr_press_start_ms_) >= kPwrLongPressMs) {
        pwr_long_fired_ = true;
        shutdownNow();
    }

    // BOOT (GPIO9): barge-in while speaking/chatting, or start chat if sleeping
    int boot_raw = digitalRead(BOOT_BUTTON_PIN);
    if (boot_raw != boot_last_raw_) {
        boot_last_raw_ = boot_raw;
        boot_changed_ms_ = now;
    }
    if (boot_raw != boot_stable_ && (now - boot_changed_ms_) >= 30) {
        boot_stable_ = boot_raw;
        if (boot_stable_ == LOW) {
            bargeIn();
        }
    }
}

void ChatApp::loop() {
    if (!hw_ready_) {
        delay(200);
        return;
    }
    pollButtons();
    while (Serial.available()) {
        int ch = Serial.read();
        if (ch == 'I' || ch == 'i') {
            Serial.printf("[INFO] mode=%d ws=%d listen=%d speak=%d cap_reads=%lu rms=%.1f peak=%ld thr=%.1f heap=%lu\n",
                          static_cast<int>(mode_), ws_.connected() ? 1 : 0, audio_.isListening() ? 1 : 0,
                          audio_.isSpeaking() ? 1 : 0, static_cast<unsigned long>(audio_.capReads()),
                          audio_.lastRms(), static_cast<long>(audio_.lastPeak()), audio_.lastThr(),
                          static_cast<unsigned long>(ESP.getFreeHeap()));
        } else if (ch == 'C' || ch == 'c') {
            audio_.playStartChime();
        }
    }
    uint32_t now = millis();

    if (audio_.popPendingActivity()) {
        last_activity_ms_ = now;
    }
    if (audio_.popPlaybackIdleTimeout() && mode_ == AppMode::Chatting) {
        ui_.setMood(UiMood::Listening, "LISTENING", power_.readBatteryPercent());
    }
    if (audio_.popVoiceBargeIn() && mode_ == AppMode::Chatting) {
        Serial.println("[APP] Voice barge-in triggered");
        bargeIn();
    }

    if (mode_ == AppMode::Connecting && now >= next_reconnect_ms_) {
        if (ensureConnected()) {
            ws_.sendText("{\"type\":\"chat.start\"}");
            audio_.setListening(true);
            mode_ = AppMode::Chatting;
            ui_.setMood(UiMood::Listening, "LISTENING", power_.readBatteryPercent());
        } else {
            next_reconnect_ms_ = now + 4000;
        }
    }

    if (mode_ == AppMode::Chatting) {
        drainUplinkQueue();
        ws_.poll();
        if (!ws_.connected()) {
            audio_.setListening(false);
            mode_ = AppMode::Connecting;
            next_reconnect_ms_ = now + 2000;
            ui_.setMood(UiMood::Error, "RECONNECT", power_.readBatteryPercent());
        } else {
            if (now - last_credit_ms_ >= kCreditIntervalMs) {
                last_credit_ms_ = now;
                char credit[96];
                snprintf(
                    credit,
                    sizeof(credit),
                    "{\"type\":\"playback.credit\",\"turn_id\":%lu,\"free_bytes\":%lu,\"played_ms\":%lu}",
                    static_cast<unsigned long>(active_turn_id_),
                    static_cast<unsigned long>(audio_.freeDownlinkBytes()),
                    static_cast<unsigned long>(audio_.playedMs()));
                ws_.sendText(credit);
            }
            if (now - last_ping_ms_ >= kPingIntervalMs) {
                last_ping_ms_ = now;
                ws_.sendPing();
            }
        }
    }

    // 5-minute idle auto power-off (uA standby on battery)
    uint32_t idle_now = millis();
    if (!audio_.isSpeaking() &&
        static_cast<int32_t>(idle_now - last_activity_ms_) >= static_cast<int32_t>(kIdlePowerOffMs)) {
        shutdownNow();
    }

    delay(2);
}
