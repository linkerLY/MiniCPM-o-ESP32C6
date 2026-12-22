"""Abstract base class for voice conversation engines."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator, Optional
import numpy as np


@dataclass
class EngineChunk:
    """One streamed output chunk from the engine."""

    pcm_float32: Optional[np.ndarray] = None  # mono float32 in [-1, 1]
    sample_rate: int = 24000
    text: str = ""
    done: bool = False
    user_transcript: str = ""
    speaker_label: str = ""
    web_context: str = ""


class OmniEngine(ABC):
    """Unified interface for MockEngine, MiniCpmOEngine, and PipelineEngine."""

    name: str = "base"
    output_sample_rate: int = 24000
    handles_asr_and_web: bool = False
    auto_reset_enabled: bool = True
    preferred_max_reply_seconds: Optional[float] = None

    @abstractmethod
    async def load(self) -> None:
        """Load model weights and warm up resources."""

    @abstractmethod
    async def reset_session(self, summary: str = "") -> None:
        """Reset conversation KV cache / state, optionally preserving a brief summary."""

    @abstractmethod
    async def generate_reply(
        self,
        utterance_pcm16_16k: np.ndarray,
        turn_id: int,
        cancel_event,
        extra_context: str = "",
    ) -> AsyncIterator[EngineChunk]:
        """Consume a 16 kHz mono PCM16 utterance and yield audio/text chunks."""

    def vram_used_gb(self) -> float:
        return 0.0

    async def close(self) -> None:
        return None
