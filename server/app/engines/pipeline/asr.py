"""Pluggable CPU ASR backends for the Scheme B pipeline engine."""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]*\|>")


class AsrBackend(ABC):
    """Abstract interface for 16 kHz mono PCM16 speech recognition."""

    name: str = "base"

    @abstractmethod
    def load(self) -> None:
        """Load model weights synchronously (called from a worker thread)."""

    @abstractmethod
    def transcribe_pcm16(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> str:
        """Return clean transcript text for the given mono PCM16 utterance."""


class SenseVoiceOnnxAsr(AsrBackend):
    """CPU INT8 SenseVoice-Small ASR powered by sherpa-onnx (0 GPU VRAM)."""

    name = "sensevoice-onnx"

    def __init__(
        self,
        model_dir: Path,
        language: str = "zh",
        use_itn: bool = True,
        num_threads: int = 4,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.language = language or "zh"
        self.use_itn = bool(use_itn)
        self.num_threads = max(1, int(num_threads))
        self._recognizer = None

    def _resolve_model_files(self) -> tuple[Path, Path]:
        tokens = self.model_dir / "tokens.txt"
        if not tokens.exists():
            raise FileNotFoundError(f"SenseVoice tokens.txt not found: {tokens}")
        for name in ("model.int8.onnx", "model.onnx"):
            cand = self.model_dir / name
            if cand.exists():
                return cand, tokens
        raise FileNotFoundError(
            f"No SenseVoice ONNX model found in {self.model_dir} (expected model.int8.onnx or model.onnx)"
        )

    def load(self) -> None:
        import sherpa_onnx

        model_path, tokens_path = self._resolve_model_files()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_path),
            tokens=str(tokens_path),
            num_threads=self.num_threads,
            sample_rate=16000,
            provider="cpu",
            language=self.language,
            use_itn=self.use_itn,
        )
        logger.info("SenseVoice ONNX ASR loaded (0 VRAM): %s", model_path.name)

    def transcribe_pcm16(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> str:
        if self._recognizer is None or pcm16_16k is None or pcm16_16k.size == 0:
            return ""
        audio_f32 = np.ascontiguousarray(pcm16_16k, dtype=np.float32) / 32768.0
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, audio_f32)
        self._recognizer.decode_stream(stream)
        raw = str(getattr(stream.result, "text", "") or "")
        cleaned = _SENSEVOICE_TAG_RE.sub("", raw).strip()
        return cleaned


class FasterWhisperAsr(AsrBackend):
    """Fallback CPU INT8 ASR using faster-whisper."""

    name = "faster-whisper"

    def __init__(self, model_dir: Path, language: str = "zh", cpu_threads: int = 6) -> None:
        self.model_dir = Path(model_dir)
        self.language = language or "zh"
        self.cpu_threads = max(1, int(cpu_threads))
        self._model = None

    def load(self) -> None:
        from faster_whisper import WhisperModel

        if not self.model_dir.exists():
            raise FileNotFoundError(f"faster-whisper model dir not found: {self.model_dir}")
        self._model = WhisperModel(
            str(self.model_dir),
            device="cpu",
            compute_type="int8",
            cpu_threads=self.cpu_threads,
        )
        logger.info("faster-whisper fallback ASR loaded (0 VRAM): %s", self.model_dir)

    def transcribe_pcm16(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> str:
        if self._model is None or pcm16_16k is None or pcm16_16k.size == 0:
            return ""
        _ = sample_rate
        audio_f32 = np.ascontiguousarray(pcm16_16k, dtype=np.float32) / 32768.0
        segments, _ = self._model.transcribe(
            audio_f32,
            beam_size=1,
            language=self.language,
            vad_filter=False,
        )
        return "".join(seg.text for seg in segments).strip()


def build_asr_backend(asr_cfg: dict, base_dir: Path) -> AsrBackend:
    """Create configured ASR backend (with graceful fallback to faster-whisper)."""
    backend = str(asr_cfg.get("backend", "sensevoice")).strip().lower()
    language = str(asr_cfg.get("language", "zh"))
    use_itn = bool(asr_cfg.get("use_itn", True))
    num_threads = int(asr_cfg.get("num_threads", 4))
    sv_dir = (
        Path(base_dir)
        / str(
            asr_cfg.get(
                "model_dir",
                "../models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
            )
        )
    ).resolve()
    fw_dir = (
        Path(base_dir)
        / str(asr_cfg.get("fallback_whisper_dir", "../models/faster-whisper-tiny"))
    ).resolve()

    if backend == "faster_whisper":
        return FasterWhisperAsr(fw_dir, language=language, cpu_threads=num_threads)

    if backend == "sensevoice":
        if sv_dir.exists():
            return SenseVoiceOnnxAsr(
                sv_dir, language=language, use_itn=use_itn, num_threads=num_threads
            )
        if fw_dir.exists():
            logger.warning(
                "SenseVoice model dir missing (%s); falling back to faster-whisper (%s)",
                sv_dir,
                fw_dir,
            )
            return FasterWhisperAsr(fw_dir, language=language, cpu_threads=num_threads)
        return SenseVoiceOnnxAsr(
            sv_dir, language=language, use_itn=use_itn, num_threads=num_threads
        )

    raise ValueError(f"Unsupported pipeline ASR backend: {backend}")
