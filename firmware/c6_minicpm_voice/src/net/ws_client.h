#pragma once
#include <stdint.h>
#include <stddef.h>
#include <WiFiClient.h>

// Lightweight RFC 6455 plain WebSocket client (no TLS, no BLE, minimal heap usage).
// Tailored for ESP32-C6 <-> PC LAN voice gateway (protocol-v1).

class WsClient {
public:
    using TextCallback = void (*)(const char* text, size_t len, void* user);
    using BinaryCallback = void (*)(const uint8_t* data, size_t len, void* user);

    void setCallbacks(TextCallback on_text, BinaryCallback on_bin, void* user);
    bool connect(const char* host, uint16_t port, const char* path, uint32_t timeout_ms = 5000);
    void disconnect();
    bool connected();

    bool sendText(const char* text, size_t len);
    bool sendText(const char* text);
    bool sendBinary(const uint8_t* data, size_t len);
    bool sendPing();

    // Call frequently from network/app task
    void poll();

private:
    bool readExact(uint8_t* dst, size_t n, uint32_t timeout_ms);
    bool sendFrame(uint8_t opcode, const uint8_t* payload, size_t len);
    bool sendPong(const uint8_t* payload, size_t len);

    WiFiClient client_;
    TextCallback on_text_ = nullptr;
    BinaryCallback on_bin_ = nullptr;
    void* user_ = nullptr;
    bool open_ = false;
    uint32_t mask_seed_ = 0x12345678u;
    uint8_t rx_buf_[1536];
};
