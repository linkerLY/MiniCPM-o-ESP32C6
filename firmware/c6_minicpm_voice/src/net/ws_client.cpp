#include "ws_client.h"
#include <Arduino.h>
#include <string.h>

namespace {
constexpr uint8_t kOpCont = 0x0;
constexpr uint8_t kOpText = 0x1;
constexpr uint8_t kOpBin  = 0x2;
constexpr uint8_t kOpClose = 0x8;
constexpr uint8_t kOpPing = 0x9;
constexpr uint8_t kOpPong = 0xA;
}  // namespace

void WsClient::setCallbacks(TextCallback on_text, BinaryCallback on_bin, void* user) {
    on_text_ = on_text;
    on_bin_ = on_bin;
    user_ = user;
}

bool WsClient::connected() {
    if (open_ && !client_.connected()) {
        open_ = false;
    }
    return open_;
}

void WsClient::disconnect() {
    if (open_) {
        uint8_t empty[1] = {0};
        sendFrame(kOpClose, empty, 0);
    }
    client_.stop();
    open_ = false;
}

bool WsClient::connect(const char* host, uint16_t port, const char* path, uint32_t timeout_ms) {
    disconnect();
    if (!client_.connect(host, port, timeout_ms)) {
        return false;
    }
    client_.setNoDelay(true);

    // Send RFC 6455 HTTP upgrade handshake with fixed valid base64 key
    char req[512];
    int n = snprintf(
        req,
        sizeof(req),
        "GET %s HTTP/1.1\r\n"
        "Host: %s:%u\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n",
        path,
        host,
        static_cast<unsigned>(port));
    if (n <= 0 || n >= static_cast<int>(sizeof(req))) {
        client_.stop();
        return false;
    }
    if (client_.write(reinterpret_cast<const uint8_t*>(req), n) != static_cast<size_t>(n)) {
        client_.stop();
        return false;
    }

    // Read HTTP response headers until "\r\n\r\n"
    char resp[512];
    size_t pos = 0;
    uint32_t deadline = millis() + timeout_ms;
    bool headers_done = false;
    while (millis() < deadline && pos < sizeof(resp) - 1) {
        while (client_.available() && pos < sizeof(resp) - 1) {
            char c = static_cast<char>(client_.read());
            resp[pos++] = c;
            resp[pos] = '\0';
            if (pos >= 4 && memcmp(resp + pos - 4, "\r\n\r\n", 4) == 0) {
                headers_done = true;
                break;
            }
        }
        if (headers_done) break;
        delay(5);
    }

    if (!headers_done || strstr(resp, " 101 ") == nullptr) {
        Serial.printf("[WS] Handshake failed: %.80s\n", resp);
        client_.stop();
        return false;
    }

    mask_seed_ ^= micros() ^ esp_random();
    open_ = true;
    return true;
}

bool WsClient::sendFrame(uint8_t opcode, const uint8_t* payload, size_t len) {
    if (!connected()) return false;

    uint8_t hdr[14];
    size_t hlen = 0;
    hdr[hlen++] = static_cast<uint8_t>(0x80 | (opcode & 0x0F));  // FIN=1

    if (len < 126) {
        hdr[hlen++] = static_cast<uint8_t>(0x80 | len);  // MASK=1
    } else if (len <= 0xFFFF) {
        hdr[hlen++] = static_cast<uint8_t>(0x80 | 126);
        hdr[hlen++] = static_cast<uint8_t>((len >> 8) & 0xFF);
        hdr[hlen++] = static_cast<uint8_t>(len & 0xFF);
    } else {
        return false;
    }

    mask_seed_ = mask_seed_ * 1664525u + 1013904223u;
    uint8_t mask[4] = {
        static_cast<uint8_t>((mask_seed_ >> 24) & 0xFF),
        static_cast<uint8_t>((mask_seed_ >> 16) & 0xFF),
        static_cast<uint8_t>((mask_seed_ >> 8) & 0xFF),
        static_cast<uint8_t>(mask_seed_ & 0xFF),
    };
    memcpy(hdr + hlen, mask, 4);
    hlen += 4;

    if (client_.write(hdr, hlen) != hlen) {
        open_ = false;
        return false;
    }

    if (len > 0) {
        uint8_t chunk[256];
        size_t off = 0;
        while (off < len) {
            size_t n = (len - off) < sizeof(chunk) ? (len - off) : sizeof(chunk);
            for (size_t i = 0; i < n; ++i) {
                chunk[i] = payload[off + i] ^ mask[(off + i) & 3];
            }
            if (client_.write(chunk, n) != n) {
                open_ = false;
                return false;
            }
            off += n;
        }
    }
    return true;
}

bool WsClient::sendText(const char* text, size_t len) {
    return sendFrame(kOpText, reinterpret_cast<const uint8_t*>(text), len);
}

bool WsClient::sendText(const char* text) {
    return text ? sendText(text, strlen(text)) : false;
}

bool WsClient::sendBinary(const uint8_t* data, size_t len) {
    return sendFrame(kOpBin, data, len);
}

bool WsClient::sendPing() {
    uint8_t b[1] = {0};
    return sendFrame(kOpPing, b, 0);
}

bool WsClient::sendPong(const uint8_t* payload, size_t len) {
    return sendFrame(kOpPong, payload, len);
}

bool WsClient::readExact(uint8_t* dst, size_t n, uint32_t timeout_ms) {
    size_t got = 0;
    uint32_t deadline = millis() + timeout_ms;
    while (got < n) {
        int avail = client_.available();
        if (avail > 0) {
            int r = client_.read(dst + got, n - got);
            if (r > 0) got += static_cast<size_t>(r);
        } else if (!client_.connected() || millis() >= deadline) {
            return false;
        } else {
            delay(1);
        }
    }
    return true;
}

void WsClient::poll() {
    if (!connected()) return;

    while (client_.available() >= 2) {
        uint8_t h2[2];
        if (!readExact(h2, 2, 200)) {
            open_ = false;
            return;
        }
        uint8_t opcode = h2[0] & 0x0F;
        bool masked = (h2[1] & 0x80) != 0;
        size_t len = h2[1] & 0x7F;

        if (len == 126) {
            uint8_t ext[2];
            if (!readExact(ext, 2, 200)) {
                open_ = false;
                return;
            }
            len = (size_t(ext[0]) << 8) | ext[1];
        } else if (len == 127) {
            uint8_t ext[8];
            if (!readExact(ext, 8, 200)) {
                open_ = false;
                return;
            }
            len = static_cast<size_t>(ext[7]) | (static_cast<size_t>(ext[6]) << 8);
        }

        uint8_t mask[4] = {0, 0, 0, 0};
        if (masked && !readExact(mask, 4, 200)) {
            open_ = false;
            return;
        }

        if (len >= sizeof(rx_buf_)) {
            // Drain oversized frame cleanly to avoid heap exhaustion
            uint8_t sink[128];
            size_t rem = len;
            while (rem > 0) {
                size_t chunk = rem < sizeof(sink) ? rem : sizeof(sink);
                if (!readExact(sink, chunk, 300)) {
                    open_ = false;
                    return;
                }
                rem -= chunk;
            }
            continue;
        }

        if (len > 0 && !readExact(rx_buf_, len, 500)) {
            open_ = false;
            return;
        }
        if (masked) {
            for (size_t i = 0; i < len; ++i) {
                rx_buf_[i] ^= mask[i & 3];
            }
        }
        rx_buf_[len] = '\0';

        if (opcode == kOpText && on_text_) {
            on_text_(reinterpret_cast<const char*>(rx_buf_), len, user_);
        } else if ((opcode == kOpBin || opcode == kOpCont) && on_bin_) {
            on_bin_(rx_buf_, len, user_);
        } else if (opcode == kOpPing) {
            sendPong(rx_buf_, len);
        } else if (opcode == kOpClose) {
            open_ = false;
            client_.stop();
            return;
        }
    }
}
