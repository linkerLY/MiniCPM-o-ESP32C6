#include "epaper_ui.h"
#include "peppa_avatar.h"
#include <Arduino.h>
#include <math.h>
#include <string.h>
#include "../../port_display.h"

namespace {
struct UiEvent {
    UiMood mood;
    char label[24];
    int battery_pct;
};

// Minimal uppercase/digit/symbol 5x7 font (ASCII 32..95 condensed)
const uint8_t* glyph5x7(char c) {
    if (c >= 'a' && c <= 'z') c = static_cast<char>(c - 'a' + 'A');
    static const uint8_t kSpace[5] = {0, 0, 0, 0, 0};
    static const uint8_t kA[5] = {0x7E, 0x11, 0x11, 0x11, 0x7E};
    static const uint8_t kB[5] = {0x7F, 0x49, 0x49, 0x49, 0x36};
    static const uint8_t kC[5] = {0x3E, 0x41, 0x41, 0x41, 0x22};
    static const uint8_t kD[5] = {0x7F, 0x41, 0x41, 0x22, 0x1C};
    static const uint8_t kE[5] = {0x7F, 0x49, 0x49, 0x49, 0x41};
    static const uint8_t kF[5] = {0x7F, 0x09, 0x09, 0x09, 0x01};
    static const uint8_t kG[5] = {0x3E, 0x41, 0x49, 0x49, 0x7A};
    static const uint8_t kH[5] = {0x7F, 0x08, 0x08, 0x08, 0x7F};
    static const uint8_t kI[5] = {0x00, 0x41, 0x7F, 0x41, 0x00};
    static const uint8_t kJ[5] = {0x20, 0x40, 0x41, 0x3F, 0x01};
    static const uint8_t kK[5] = {0x7F, 0x08, 0x14, 0x22, 0x41};
    static const uint8_t kL[5] = {0x7F, 0x40, 0x40, 0x40, 0x40};
    static const uint8_t kM[5] = {0x7F, 0x02, 0x0C, 0x02, 0x7F};
    static const uint8_t kN[5] = {0x7F, 0x04, 0x08, 0x10, 0x7F};
    static const uint8_t kO[5] = {0x3E, 0x41, 0x41, 0x41, 0x3E};
    static const uint8_t kP[5] = {0x7F, 0x09, 0x09, 0x09, 0x06};
    static const uint8_t kQ[5] = {0x3E, 0x41, 0x51, 0x21, 0x5E};
    static const uint8_t kR[5] = {0x7F, 0x09, 0x19, 0x29, 0x46};
    static const uint8_t kS[5] = {0x46, 0x49, 0x49, 0x49, 0x31};
    static const uint8_t kT[5] = {0x01, 0x01, 0x7F, 0x01, 0x01};
    static const uint8_t kU[5] = {0x3F, 0x40, 0x40, 0x40, 0x3F};
    static const uint8_t kV[5] = {0x1F, 0x20, 0x40, 0x20, 0x1F};
    static const uint8_t kW[5] = {0x3F, 0x40, 0x38, 0x40, 0x3F};
    static const uint8_t kX[5] = {0x63, 0x14, 0x08, 0x14, 0x63};
    static const uint8_t kY[5] = {0x07, 0x08, 0x70, 0x08, 0x07};
    static const uint8_t kZ[5] = {0x61, 0x51, 0x49, 0x45, 0x43};
    static const uint8_t kDot[5] = {0x00, 0x60, 0x60, 0x00, 0x00};
    static const uint8_t kDash[5] = {0x08, 0x08, 0x08, 0x08, 0x08};
    static const uint8_t kPct[5] = {0x23, 0x13, 0x08, 0x64, 0x62};
    static const uint8_t kDigits[10][5] = {
        {0x3E, 0x51, 0x49, 0x45, 0x3E}, {0x00, 0x42, 0x7F, 0x40, 0x00},
        {0x42, 0x61, 0x51, 0x49, 0x46}, {0x21, 0x41, 0x45, 0x4B, 0x31},
        {0x18, 0x14, 0x12, 0x7F, 0x10}, {0x27, 0x45, 0x45, 0x45, 0x39},
        {0x3C, 0x4A, 0x49, 0x49, 0x30}, {0x01, 0x71, 0x09, 0x05, 0x03},
        {0x36, 0x49, 0x49, 0x49, 0x36}, {0x06, 0x49, 0x49, 0x29, 0x1E},
    };
    if (c >= '0' && c <= '9') return kDigits[c - '0'];
    switch (c) {
        case 'A': return kA; case 'B': return kB; case 'C': return kC; case 'D': return kD;
        case 'E': return kE; case 'F': return kF; case 'G': return kG; case 'H': return kH;
        case 'I': return kI; case 'J': return kJ; case 'K': return kK; case 'L': return kL;
        case 'M': return kM; case 'N': return kN; case 'O': return kO; case 'P': return kP;
        case 'Q': return kQ; case 'R': return kR; case 'S': return kS; case 'T': return kT;
        case 'U': return kU; case 'V': return kV; case 'W': return kW; case 'X': return kX;
        case 'Y': return kY; case 'Z': return kZ;
        case '.': return kDot; case '-': return kDash; case '%': return kPct;
        default: return kSpace;
    }
}

const char* defaultMoodLabel(UiMood mood) {
    switch (mood) {
        case UiMood::Sleep: return "ZZZ SLEEP";
        case UiMood::Connecting: return "CONNECTING";
        case UiMood::Listening: return "LISTENING";
        case UiMood::Thinking: return "THINKING";
        case UiMood::Speaking: return "SPEAKING";
        case UiMood::Error: return "RETRY...";
    }
    return "";
}
}  // namespace

bool EpaperUi::init(BoardPower* power) {
    power_ = power;
    if (!power_) return false;

    // Keep EXIO0 (EPD3V3) ON while awake so partial refreshes never need full re-init.
    // powerOffHardware() cuts EXIO0 on shutdown.
    power_->setEpdPower(true);
    delay(20);
    PortDisplay_Init();
    EPD_Init();
    EPD_Clear();
    drawStaticFace();
    drawTextCentered(168, "READY", DRIVER_COLOR_BLACK, 2);
    snprintf(last_label_, sizeof(last_label_), "READY");
    last_bat_ = -2;
    EPD_DisplayPartBaseImage();
    EPD_Init_Partial();
    base_drawn_ = true;

    queue_ = xQueueCreate(1, sizeof(UiEvent));
    if (!queue_) return false;

    initialized_ = true;
    xTaskCreate(taskEntry, "epd_ui", 4096, this, 1, nullptr);
    return true;
}

void EpaperUi::setMood(UiMood mood, const char* label, int battery_pct) {
    if (!initialized_ || !queue_) return;
    UiEvent evt = {};
    evt.mood = mood;
    evt.battery_pct = battery_pct;
    snprintf(evt.label, sizeof(evt.label), "%s", label ? label : defaultMoodLabel(mood));
    xQueueOverwrite(static_cast<QueueHandle_t>(queue_), &evt);
}

void EpaperUi::flushNow(UiMood mood, const char* label, int battery_pct) {
    if (!power_) return;
    renderAndPush(mood, label ? label : defaultMoodLabel(mood), battery_pct);
}

void EpaperUi::taskEntry(void* arg) {
    auto* self = static_cast<EpaperUi*>(arg);
    UiEvent evt = {};
    for (;;) {
        if (xQueueReceive(static_cast<QueueHandle_t>(self->queue_), &evt, portMAX_DELAY) == pdTRUE) {
            self->renderAndPush(evt.mood, evt.label, evt.battery_pct);
        }
    }
}

void EpaperUi::drawCircle(int cx, int cy, int r, uint8_t color, bool fill) {
    for (int y = -r; y <= r; ++y) {
        for (int x = -r; x <= r; ++x) {
            int d2 = x * x + y * y;
            if (fill ? (d2 <= r * r) : (d2 <= r * r && d2 >= (r - 3) * (r - 3))) {
                int px = cx + x, py = cy + y;
                if (px >= 0 && px < 200 && py >= 0 && py < 200) EPD_DrawColorPixel(px, py, color);
            }
        }
    }
}

void EpaperUi::drawLine(int x0, int y0, int x1, int y1, uint8_t color, int thickness) {
    int dx = abs(x1 - x0), sx = x0 < x1 ? 1 : -1;
    int dy = -abs(y1 - y0), sy = y0 < y1 ? 1 : -1;
    int err = dx + dy;
    for (;;) {
        for (int ty = -thickness; ty <= thickness; ++ty) {
            for (int tx = -thickness; tx <= thickness; ++tx) {
                int px = x0 + tx, py = y0 + ty;
                if (px >= 0 && px < 200 && py >= 0 && py < 200) EPD_DrawColorPixel(px, py, color);
            }
        }
        if (x0 == x1 && y0 == y1) break;
        int e2 = 2 * err;
        if (e2 >= dy) { err += dy; x0 += sx; }
        if (e2 <= dx) { err += dx; y0 += sy; }
    }
}

void EpaperUi::drawArcSmile(int cx, int cy, int r, bool happy, uint8_t color) {
    for (int deg = 20; deg <= 160; ++deg) {
        float rad = deg * 0.01745329f;
        int x = cx + static_cast<int>(cosf(rad) * r);
        int y = cy + (happy ? 1 : -1) * static_cast<int>(sinf(rad) * r);
        drawCircle(x, y, 2, color, true);
    }
}

void EpaperUi::drawChar5x7(int x, int y, char c, uint8_t color, int scale) {
    const uint8_t* col = glyph5x7(c);
    for (int i = 0; i < 5; ++i) {
        uint8_t bits = col[i];
        for (int j = 0; j < 7; ++j) {
            if (bits & (1u << j)) {
                for (int sy = 0; sy < scale; ++sy) {
                    for (int sx = 0; sx < scale; ++sx) {
                        int px = x + i * scale + sx;
                        int py = y + j * scale + sy;
                        if (px >= 0 && px < 200 && py >= 0 && py < 200) EPD_DrawColorPixel(px, py, color);
                    }
                }
            }
        }
    }
}

void EpaperUi::drawTextCentered(int y, const char* text, uint8_t color, int scale) {
    if (!text) return;
    int len = static_cast<int>(strlen(text));
    int total_w = len * 6 * scale - scale;
    int x = (200 - total_w) / 2;
    for (int i = 0; i < len; ++i) {
        drawChar5x7(x + i * 6 * scale, y, text[i], color, scale);
    }
}

void EpaperUi::fillRect(int x0, int y0, int x1, int y1, uint8_t color) {
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 >= 200) x1 = 199;
    if (y1 >= 200) y1 = 199;
    for (int y = y0; y <= y1; ++y) {
        for (int x = x0; x <= x1; ++x) {
            EPD_DrawColorPixel(x, y, color);
        }
    }
}

void EpaperUi::drawStaticFace() {
    // Crisp 1-bit Peppa Pig avatar drawn once onto the partial-refresh base buffer.
    for (int y = 0; y < kPeppaAvatarHeight; ++y) {
        const uint8_t* row = &kPeppaAvatarBits[y * kPeppaAvatarStride];
        int sy = kPeppaAvatarOffsetY + y;
        if (sy < 0 || sy >= 200) continue;
        for (int x = 0; x < kPeppaAvatarWidth; ++x) {
            int sx = kPeppaAvatarOffsetX + x;
            if (sx < 0 || sx >= 200) continue;
            bool is_black = (row[x >> 3] & (0x80u >> (x & 7))) != 0;
            EPD_DrawColorPixel(sx, sy, is_black ? DRIVER_COLOR_BLACK : DRIVER_COLOR_WHITE);
        }
    }
}

void EpaperUi::renderAndPush(UiMood mood, const char* label, int battery_pct) {
    (void)mood;
    const char* safe_label = label ? label : "";
    if (!base_drawn_) {
        EPD_Clear();
        drawStaticFace();
        drawTextCentered(168, safe_label, DRIVER_COLOR_BLACK, 2);
        EPD_DisplayPartBaseImage();
        EPD_Init_Partial();
        base_drawn_ = true;
        snprintf(last_label_, sizeof(last_label_), "%s", safe_label);
        last_bat_ = battery_pct;
        return;
    }

    if (strncmp(last_label_, safe_label, sizeof(last_label_) - 1) == 0 && battery_pct == last_bat_) {
        return;
    }

    // Partial update ONLY the bottom status text strip and top-right battery indicator.
    fillRect(0, 162, 199, 194, DRIVER_COLOR_WHITE);
    drawTextCentered(168, safe_label, DRIVER_COLOR_BLACK, 2);

    fillRect(148, 4, 199, 18, DRIVER_COLOR_WHITE);
    if (battery_pct >= 0) {
        char bat[8];
        snprintf(bat, sizeof(bat), "%d%%", battery_pct);
        for (size_t i = 0; i < strlen(bat); ++i) {
            drawChar5x7(156 + static_cast<int>(i) * 6, 8, bat[i], DRIVER_COLOR_BLACK, 1);
        }
    }

    EPD_DisplayPart();
    snprintf(last_label_, sizeof(last_label_), "%s", safe_label);
    last_bat_ = battery_pct;
}
