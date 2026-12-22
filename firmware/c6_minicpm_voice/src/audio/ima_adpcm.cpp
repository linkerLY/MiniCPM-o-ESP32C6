#include "ima_adpcm.h"

namespace {
constexpr int8_t kIndexTable[16] = {
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
};

constexpr int16_t kStepTable[89] = {
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
    19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
    130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
    337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
    5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
};

inline int32_t clamp16(int32_t v) {
    if (v > 32767) return 32767;
    if (v < -32768) return -32768;
    return v;
}

inline int32_t clampIdx(int32_t idx) {
    if (idx < 0) return 0;
    if (idx > 88) return 88;
    return idx;
}
}  // namespace

size_t ima_adpcm_encode(const int16_t* pcm, size_t sample_count, uint8_t* out, size_t out_cap) {
    if (!pcm || !out || sample_count == 0) return 0;
    size_t needed = 4 + (sample_count + 1) / 2;
    if (out_cap < needed) return 0;

    int32_t predictor = pcm[0];
    int32_t step_index = 0;
    if (sample_count > 1) {
        size_t probe = sample_count < 32 ? sample_count : 32;
        uint32_t sum_abs = 0;
        for (size_t i = 1; i < probe; ++i) {
            int32_t d = int32_t(pcm[i]) - int32_t(pcm[i - 1]);
            sum_abs += static_cast<uint32_t>(d < 0 ? -d : d);
        }
        int32_t avg_diff = static_cast<int32_t>(sum_abs / (probe - 1));
        while (step_index < 88 && kStepTable[step_index] < avg_diff) {
            ++step_index;
        }
    }

    out[0] = static_cast<uint8_t>(predictor & 0xFF);
    out[1] = static_cast<uint8_t>((predictor >> 8) & 0xFF);
    out[2] = static_cast<uint8_t>(step_index);
    out[3] = 0;

    size_t out_pos = 4;
    uint8_t low_nibble = 0;
    bool has_low = false;

    for (size_t i = 0; i < sample_count; ++i) {
        int32_t sample = pcm[i];
        int32_t step = kStepTable[step_index];
        int32_t diff = sample - predictor;
        uint8_t sign = 0;
        if (diff < 0) {
            sign = 8;
            diff = -diff;
        }

        uint8_t nibble = 0;
        int32_t vpdiff = step >> 3;
        if (diff >= step) {
            nibble |= 4;
            diff -= step;
            vpdiff += step;
        }
        if (diff >= (step >> 1)) {
            nibble |= 2;
            diff -= step >> 1;
            vpdiff += step >> 1;
        }
        if (diff >= (step >> 2)) {
            nibble |= 1;
            vpdiff += step >> 2;
        }

        if (sign) {
            predictor = clamp16(predictor - vpdiff);
        } else {
            predictor = clamp16(predictor + vpdiff);
        }

        nibble |= sign;
        step_index = clampIdx(step_index + kIndexTable[nibble]);

        if (!has_low) {
            low_nibble = nibble & 0x0F;
            has_low = true;
        } else {
            out[out_pos++] = static_cast<uint8_t>(low_nibble | ((nibble & 0x0F) << 4));
            has_low = false;
        }
    }

    if (has_low) {
        out[out_pos++] = low_nibble;
    }
    return out_pos;
}

size_t ima_adpcm_decode(const uint8_t* in, size_t in_bytes, size_t sample_count, int16_t* pcm_out, size_t out_cap) {
    if (!in || !pcm_out || in_bytes < 4 || sample_count == 0) return 0;

    int32_t predictor = static_cast<int16_t>(uint16_t(in[0]) | (uint16_t(in[1]) << 8));
    int32_t step_index = clampIdx(in[2]);

    const uint8_t* nibbles = in + 4;
    size_t max_samples = (in_bytes - 4) * 2;
    size_t n = sample_count < max_samples ? sample_count : max_samples;
    if (n > out_cap) n = out_cap;

    for (size_t i = 0; i < n; ++i) {
        uint8_t b = nibbles[i >> 1];
        uint8_t nibble = (i & 1) == 0 ? (b & 0x0F) : ((b >> 4) & 0x0F);
        int32_t step = kStepTable[step_index];
        int32_t vpdiff = step >> 3;
        if (nibble & 4) vpdiff += step;
        if (nibble & 2) vpdiff += step >> 1;
        if (nibble & 1) vpdiff += step >> 2;
        if (nibble & 8) {
            predictor = clamp16(predictor - vpdiff);
        } else {
            predictor = clamp16(predictor + vpdiff);
        }
        step_index = clampIdx(step_index + kIndexTable[nibble]);
        pcm_out[i] = static_cast<int16_t>(predictor);
    }
    return n;
}
