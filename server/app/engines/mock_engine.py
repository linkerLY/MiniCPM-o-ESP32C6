"""Zero-VRAM mock engine for protocol loopback, flow-control, and barge-in tests."""

from __future__ import annotations

import asyncio
from typing import AsyncIterator
import numpy as np

from .base import EngineChunk, OmniEngine


class MockEngine(OmniEngine):
    name = "mock"
    output_sample_rate = 16000

    def __init__(self, mode: str = "echo", chunk_ms: int = 20) -> None:
        self.mode = mode  # "echo" or "tone"
        self.chunk_ms = chunk_ms
        self.reset_count = 0

    async def load(self) -> None:
        return None

    async def reset_session(self, summary: str = "") -> None:
        self.reset_count += 1

    async def generate_reply(
        self,
        utterance_pcm16_16k: np.ndarray,
        turn_id: int,
        cancel_event: asyncio.Event,
        extra_context: str = "",
    ) -> AsyncIterator[EngineChunk]:
        _ = extra_context
        sr = self.output_sample_rate
        chunk_samples = sr * self.chunk_ms // 1000

        if self.mode == "echo" and utterance_pcm16_16k.size > 0:
            audio = utterance_pcm16_16k.astype(np.float32) / 32768.0
            label = f"echo turn {turn_id}"
        else:
            # Generate 0.6 s pleasant two-note chime at 24 kHz/16 kHz
            n = sr * 600 // 1000
            t = np.arange(n, dtype=np.float32) / sr
            freq = np.where(t < 0.3, 523.25, 659.25)
            env = np.minimum(1.0, t * 20.0) * np.minimum(1.0, (0.6 - t) * 20.0)
            audio = 0.25 * env * np.sin(2.0 * np.pi * freq * t)
            label = f"mock chime turn {turn_id}"

        first = True
        for offset in range(0, audio.size, chunk_samples):
            if cancel_event.is_set():
                return
            piece = audio[offset : offset + chunk_samples]
            yield EngineChunk(
                pcm_float32=piece,
                sample_rate=sr,
                text=label if first else "",
                done=False,
            )
            first = False
            await asyncio.sleep(self.chunk_ms / 1000.0 * 0.5)

        if not cancel_event.is_set():
            yield EngineChunk(pcm_float32=None, sample_rate=sr, done=True)
