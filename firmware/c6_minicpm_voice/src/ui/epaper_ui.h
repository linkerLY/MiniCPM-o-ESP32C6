#pragma once
#include <stdint.h>
#include "../bsp/board_power.h"

enum class UiMood : uint8_t {
    Sleep = 0,
    Connecting,
    Listening,
    Thinking,
    Speaking,
    Error,
};

// Async low-priority ePaper UI task.
// Draws cute 200x200 1-bit face/status screens and powers OFF EXIO0 right after each refresh.
class EpaperUi {
public:
    bool init(BoardPower* power);
    void setMood(UiMood mood, const char* label = nullptr, int battery_pct = -1);
    void flushNow(UiMood mood, const char* label = nullptr, int battery_pct = -1);

private:
    static void taskEntry(void* arg);
    void renderAndPush(UiMood mood, const char* label, int battery_pct);
    void drawCircle(int cx, int cy, int r, uint8_t color, bool fill);
    void drawLine(int x0, int y0, int x1, int y1, uint8_t color, int thickness = 1);
    void drawArcSmile(int cx, int cy, int r, bool happy, uint8_t color);
    void drawChar5x7(int x, int y, char c, uint8_t color, int scale);
    void drawTextCentered(int y, const char* text, uint8_t color, int scale);
    void fillRect(int x0, int y0, int x1, int y1, uint8_t color);
    void drawStaticFace();

    BoardPower* power_ = nullptr;
    void* queue_ = nullptr;
    bool initialized_ = false;
    bool base_drawn_ = false;
    char last_label_[24] = {0};
    int last_bat_ = -2;
};
