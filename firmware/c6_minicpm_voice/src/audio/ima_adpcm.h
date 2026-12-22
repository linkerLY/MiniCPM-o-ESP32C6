#pragma once
#include <stddef.h>
#include <stdint.h>

// Standard IMA-ADPCM 4:1 codec (bit-exact match with server/app/audio_codec.py).
// Block format: [int16_le predictor, uint8 step_index, uint8 reserved=0] + packed nibbles.
// For 320 samples (20 ms @ 16 kHz), output size is 4 + 160 = 164 bytes.

size_t ima_adpcm_encode(const int16_t* pcm, size_t sample_count, uint8_t* out, size_t out_cap);
size_t ima_adpcm_decode(const uint8_t* in, size_t in_bytes, size_t sample_count, int16_t* pcm_out, size_t out_cap);
