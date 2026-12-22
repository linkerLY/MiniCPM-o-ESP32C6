"""Binary frame header and JSON control helpers for protocol-v1."""

from __future__ import annotations

import struct
from dataclasses import dataclass

MAGIC = 0x4D43  # ASCII "MC" (little-endian: b"CM")
VERSION = 1

HEADER_STRUCT = struct.Struct("<HBBIIHH")
HEADER_SIZE = HEADER_STRUCT.size  # 16 bytes

FLAG_DOWNLINK = 1 << 0
FLAG_ADPCM = 1 << 1
FLAG_END = 1 << 2


class ProtocolError(ValueError):
    """Raised when a binary audio frame fails validation."""


@dataclass(frozen=True)
class AudioFrame:
    flags: int
    turn_id: int
    seq: int
    sample_count: int
    payload: bytes

    @property
    def is_downlink(self) -> bool:
        return bool(self.flags & FLAG_DOWNLINK)

    @property
    def is_adpcm(self) -> bool:
        return bool(self.flags & FLAG_ADPCM)

    @property
    def is_end(self) -> bool:
        return bool(self.flags & FLAG_END)


def pack_audio_frame(
    *,
    turn_id: int,
    seq: int,
    sample_count: int,
    payload: bytes,
    downlink: bool,
    adpcm: bool,
    end: bool = False,
) -> bytes:
    """Serialize a protocol-v1 binary audio frame."""
    if not (0 <= sample_count <= 0xFFFF):
        raise ProtocolError(f"sample_count out of range: {sample_count}")
    if len(payload) > 0xFFFF:
        raise ProtocolError(f"payload too large: {len(payload)}")

    flags = 0
    if downlink:
        flags |= FLAG_DOWNLINK
    if adpcm:
        flags |= FLAG_ADPCM
    if end:
        flags |= FLAG_END

    header = HEADER_STRUCT.pack(
        MAGIC,
        VERSION,
        flags,
        turn_id & 0xFFFFFFFF,
        seq & 0xFFFFFFFF,
        sample_count,
        len(payload),
    )
    return header + payload


def unpack_audio_frame(data: bytes) -> AudioFrame:
    """Parse and strictly validate a protocol-v1 binary audio frame."""
    if len(data) < HEADER_SIZE:
        raise ProtocolError(f"frame too short: {len(data)} < {HEADER_SIZE}")

    magic, version, flags, turn_id, seq, sample_count, payload_bytes = HEADER_STRUCT.unpack_from(data, 0)
    if magic != MAGIC:
        raise ProtocolError(f"bad magic: 0x{magic:04X}")
    if version != VERSION:
        raise ProtocolError(f"unsupported version: {version}")
    if len(data) != HEADER_SIZE + payload_bytes:
        raise ProtocolError(
            f"payload length mismatch: got {len(data) - HEADER_SIZE}, expected {payload_bytes}"
        )

    return AudioFrame(
        flags=flags,
        turn_id=turn_id,
        seq=seq,
        sample_count=sample_count,
        payload=bytes(data[HEADER_SIZE:]),
    )
