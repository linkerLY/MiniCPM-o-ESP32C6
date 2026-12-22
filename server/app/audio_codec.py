"""IMA-ADPCM codec (bit-exact match with ESP32-C6 firmware) and resampler."""

from __future__ import annotations

import struct
from math import gcd
import numpy as np
from scipy.signal import resample_poly

# Standard IMA/DVI ADPCM tables (must match firmware/c6_minicpm_voice/src/audio/ima_adpcm.cpp)
INDEX_TABLE = (
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
)

STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
    19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
    130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
    337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
    5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)

_BLOCK_HDR = struct.Struct("<hBB")


def _clamp16(v: int) -> int:
    if v > 32767:
        return 32767
    if v < -32768:
        return -32768
    return v


def _clamp_idx(idx: int) -> int:
    if idx < 0:
        return 0
    if idx > 88:
        return 88
    return idx


def encode_ima_adpcm(samples: np.ndarray, initial_step_index: int = 0) -> bytes:
    """Encode 1D int16 PCM samples to a self-contained IMA-ADPCM block.

    Format: [int16 predictor, uint8 step_index, uint8 reserved=0] + packed nibbles.
    The first sample is stored directly as `predictor` (so total encoded samples = N,
    and nibble count = N - 1, wait: for exact 320 samples -> 160 nibble bytes,
    we follow the standard convention: header holds predictor=samples[0], step_index,
    and nibbles encode samples[0..N-1] so decoder emits N samples cleanly).
    """
    pcm = np.asarray(samples, dtype=np.int16).reshape(-1)
    n = pcm.size
    if n == 0:
        return b""

    predictor = int(pcm[0])
    if initial_step_index == 0 and n > 1:
        # Pick a good starting step index from the block's initial slew rate
        # so loud transients don't suffer slope overload at frame start.
        avg_diff = float(np.mean(np.abs(np.diff(pcm[: min(n, 32)].astype(np.int32)))))
        idx = 0
        while idx < 88 and STEP_TABLE[idx] < avg_diff:
            idx += 1
        step_index = idx
    else:
        step_index = _clamp_idx(initial_step_index)
    out = bytearray(_BLOCK_HDR.size + (n + 1) // 2)
    _BLOCK_HDR.pack_into(out, 0, predictor, step_index, 0)

    out_pos = _BLOCK_HDR.size
    low_nibble = 0
    has_low = False

    for i in range(n):
        sample = int(pcm[i])
        step = STEP_TABLE[step_index]
        diff = sample - predictor
        sign = 0
        if diff < 0:
            sign = 8
            diff = -diff

        nibble = 0
        vpdiff = step >> 3
        if diff >= step:
            nibble |= 4
            diff -= step
            vpdiff += step
        if diff >= (step >> 1):
            nibble |= 2
            diff -= step >> 1
            vpdiff += step >> 1
        if diff >= (step >> 2):
            nibble |= 1
            vpdiff += step >> 2

        if sign:
            predictor = _clamp16(predictor - vpdiff)
        else:
            predictor = _clamp16(predictor + vpdiff)

        nibble |= sign
        step_index = _clamp_idx(step_index + INDEX_TABLE[nibble])

        if not has_low:
            low_nibble = nibble & 0x0F
            has_low = True
        else:
            out[out_pos] = low_nibble | ((nibble & 0x0F) << 4)
            out_pos += 1
            has_low = False

    if has_low:
        out[out_pos] = low_nibble

    return bytes(out)


def decode_ima_adpcm(data: bytes, sample_count: int) -> np.ndarray:
    """Decode a self-contained IMA-ADPCM block into int16 PCM samples."""
    if sample_count <= 0 or len(data) < _BLOCK_HDR.size:
        return np.zeros(0, dtype=np.int16)

    predictor, step_index, _ = _BLOCK_HDR.unpack_from(data, 0)
    step_index = _clamp_idx(step_index)
    nibble_bytes = data[_BLOCK_HDR.size :]
    max_samples = len(nibble_bytes) * 2
    n = min(sample_count, max_samples)

    out = np.empty(n, dtype=np.int16)
    for i in range(n):
        b = nibble_bytes[i >> 1]
        nibble = (b & 0x0F) if (i & 1) == 0 else ((b >> 4) & 0x0F)
        step = STEP_TABLE[step_index]
        vpdiff = step >> 3
        if nibble & 4:
            vpdiff += step
        if nibble & 2:
            vpdiff += step >> 1
        if nibble & 1:
            vpdiff += step >> 2
        if nibble & 8:
            predictor = _clamp16(predictor - vpdiff)
        else:
            predictor = _clamp16(predictor + vpdiff)
        step_index = _clamp_idx(step_index + INDEX_TABLE[nibble])
        out[i] = predictor

    return out


def resample_float_to_int16(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Anti-aliased resampling from float [-1, 1] or int16 audio to 16-bit mono PCM."""
    arr = np.asarray(audio).reshape(-1)
    if arr.size == 0:
        return np.zeros(0, dtype=np.int16)

    if np.issubdtype(arr.dtype, np.integer):
        f = arr.astype(np.float32) / 32768.0
    else:
        f = arr.astype(np.float32, copy=False)

    if src_rate != dst_rate:
        g = gcd(src_rate, dst_rate)
        up = dst_rate // g
        down = src_rate // g
        f = resample_poly(f, up, down).astype(np.float32, copy=False)

    f = np.clip(f, -1.0, 1.0)
    return (f * 32767.0).astype(np.int16)


def pcm16_rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    f = samples.astype(np.float32)
    return float(np.sqrt(np.mean(f * f)))
