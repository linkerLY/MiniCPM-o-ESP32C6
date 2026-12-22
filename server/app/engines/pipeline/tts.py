"""Pluggable local streaming voice-cloning TTS backends (VoxCPM-0.5B primary)."""

from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Iterator, Optional

import numpy as np

logger = logging.getLogger(__name__)


class TtsBackend(ABC):
    """Abstract interface for streaming voice-cloning TTS."""

    name: str = "base"
    sample_rate: int = 16000

    @abstractmethod
    def load(self, ref_text_override: str = "") -> None:
        """Load model weights and warm up synthesis synchronously."""

    @abstractmethod
    def synthesize_streaming(
        self,
        text: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Iterator[np.ndarray]:
        """Yield 1D float32 mono PCM chunks in [-1, 1] at ``self.sample_rate``."""

    def vram_used_gb(self) -> float:
        try:
            import pynvml

            pynvml.nvmlInit()
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            info = pynvml.nvmlDeviceGetMemoryInfo(h)
            return info.used / (1024 ** 3)
        except Exception:
            try:
                import torch

                return torch.cuda.memory_allocated() / (1024 ** 3)
            except Exception:
                return 0.0

    def empty_cache(self) -> None:
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


class VoxCpmTts(TtsBackend):
    """OpenBMB VoxCPM-0.5B native streaming zero-shot voice cloning backend."""

    name = "voxcpm-0.5b"
    sample_rate = 16000

    def __init__(self, tts_cfg: dict, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.model_dir = (
            self.base_dir / str(tts_cfg.get("model_dir", "../models/VoxCPM-0.5B"))
        ).resolve()
        self.ref_audio_path = (
            self.base_dir
            / str(tts_cfg.get("ref_audio_path", "../assets/ref_audio/peppa_boring_toy.wav"))
        ).resolve()
        self.ref_text = str(tts_cfg.get("ref_text", "") or "").strip()
        self.load_denoiser = bool(tts_cfg.get("load_denoiser", False))
        # Disable torch.compile by default on Windows to avoid Triton errors / slow first compile
        self.optimize = bool(tts_cfg.get("optimize", False))
        self.cfg_value = float(tts_cfg.get("cfg_value", 2.0))
        self.inference_timesteps = int(tts_cfg.get("inference_timesteps", 6))
        self.empty_cache_after_turn = bool(tts_cfg.get("empty_cache_after_turn", True))

        self._model = None
        self._prompt_cache = None

    def load(self, ref_text_override: str = "") -> None:
        if not self.model_dir.exists():
            raise FileNotFoundError(f"VoxCPM model directory not found: {self.model_dir}")
        if not self.ref_audio_path.exists():
            raise FileNotFoundError(f"Reference audio not found: {self.ref_audio_path}")

        effective_ref_text = (ref_text_override or self.ref_text).strip()
        if not effective_ref_text:
            raise ValueError(
                "VoxCPM voice cloning requires ref_text matching ref_audio_path "
                "(set pipeline.tts.ref_text or ensure local ASR is available to auto-transcribe it)."
            )
        self.ref_text = effective_ref_text

        from voxcpm import VoxCPM

        t0 = time.perf_counter()
        logger.info(
            "Loading VoxCPM from %s (load_denoiser=%s, optimize=%s)",
            self.model_dir,
            self.load_denoiser,
            self.optimize,
        )
        self._model = VoxCPM.from_pretrained(
            str(self.model_dir),
            load_denoiser=self.load_denoiser,
            optimize=self.optimize,
            local_files_only=True,
        )
        self.sample_rate = int(getattr(self._model.tts_model, "sample_rate", 16000))
        self._prompt_cache = self._model.tts_model.build_prompt_cache(
            prompt_text=self.ref_text,
            prompt_wav_path=str(self.ref_audio_path),
        )
        logger.info(
            "VoxCPM loaded in %.2fs with prompt cache (sample_rate=%d, ref=%s, ref_text=%s, VRAM=%.2f GB)",
            time.perf_counter() - t0,
            self.sample_rate,
            self.ref_audio_path.name,
            self.ref_text[:60],
            self.vram_used_gb(),
        )

        # Short warmup so CUDA kernels are compiled before the first real user turn
        try:
            t_w = time.perf_counter()
            for _ in self.synthesize_streaming("你好呀！"):
                break
            logger.info("VoxCPM warmup done in %.2fs", time.perf_counter() - t_w)
        except Exception as exc:
            logger.warning("VoxCPM warmup skipped/failed: %s", exc)

    def synthesize_streaming(
        self,
        text: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Iterator[np.ndarray]:
        if self._model is None:
            raise RuntimeError("VoxCPM model is not loaded")
        clean_text = (text or "").strip()
        if not clean_text:
            return

        gen = self._model.tts_model.generate_with_prompt_cache_streaming(
            target_text=clean_text,
            prompt_cache=self._prompt_cache,
            inference_timesteps=self.inference_timesteps,
            cfg_value=self.cfg_value,
            retry_badcase=False,
        )
        try:
            for item in gen:
                if cancel_event is not None and cancel_event.is_set():
                    return
                wav_t = item[0] if isinstance(item, (tuple, list)) else item
                if wav_t is None:
                    continue
                if hasattr(wav_t, "detach"):
                    arr = wav_t.detach().float().cpu().numpy().reshape(-1)
                else:
                    arr = np.asarray(wav_t, dtype=np.float32).reshape(-1)
                if arr.size == 0:
                    continue
                yield np.clip(arr, -1.0, 1.0)
        finally:
            try:
                gen.close()
            except Exception:
                pass


def build_tts_backend(tts_cfg: dict, base_dir: Path) -> TtsBackend:
    backend = str(tts_cfg.get("backend", "voxcpm")).strip().lower()
    if backend == "voxcpm":
        return VoxCpmTts(tts_cfg, base_dir=base_dir)
    raise ValueError(f"Unsupported pipeline TTS backend: {backend}")
