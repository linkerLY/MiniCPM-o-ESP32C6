"""MiniCPM-o 4.5 pure-voice INT4 inference engine (half-duplex streaming API)."""

from __future__ import annotations

import asyncio
import gc
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import AsyncIterator, Optional

import librosa
import numpy as np

from .base import EngineChunk, OmniEngine
from ..web_tools import format_current_date

logger = logging.getLogger(__name__)

SKIP_MODULES = [
    "vpm",
    "apm",
    "resampler",
    "audio_projection_layer",
    "audio_avg_pooler",
    "tts",
    "lm_head",
]


class MiniCpmOEngine(OmniEngine):
    """Wraps MiniCPM-o 4.5 (NF4 4-bit, init_vision=False) behind OmniEngine."""

    name = "minicpm-o-4.5-int4"
    output_sample_rate = 24000

    def __init__(self, eng_cfg: dict, base_dir: Path) -> None:
        self.cfg = eng_cfg
        self.base_dir = base_dir
        self.model_dir = (base_dir / str(eng_cfg.get("model_dir", "../models/MiniCPM-o-4_5"))).resolve()
        self.ref_audio_path = (base_dir / str(eng_cfg.get("ref_audio_path", "../assets/ref_audio/default_ref.wav"))).resolve()
        self.system_prompt = str(eng_cfg.get("system_prompt", "你是一个温柔活泼的儿童语音好朋友。"))
        self.quantization = str(eng_cfg.get("quantization", "4bit")).lower()
        self.init_vision = bool(eng_cfg.get("init_vision", False))
        self.temperature = float(eng_cfg.get("temperature", 0.7))
        self.max_new_tokens = int(eng_cfg.get("max_new_tokens", 128))
        self._dirty = False

        self._model = None
        self._tokenizer = None
        self._ref_audio_16k: Optional[np.ndarray] = None
        self._session_id = f"s-{uuid.uuid4().hex[:8]}"
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="minicpm-infer")
        self._lock = threading.Lock()

    async def load(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._load_sync)

    def _load_sync(self) -> None:
        import torch
        from transformers import AutoModel, AutoTokenizer, BitsAndBytesConfig

        if not self.model_dir.exists():
            raise FileNotFoundError(f"MiniCPM-o model directory not found: {self.model_dir}")

        logger.info("Loading MiniCPM-o 4.5 from %s (quant=%s, vision=%s)", self.model_dir, self.quantization, self.init_vision)
        kwargs = dict(
            trust_remote_code=True,
            attn_implementation="sdpa",
            torch_dtype=torch.bfloat16,
            init_vision=self.init_vision,
            init_audio=True,
            init_tts=True,
        )
        if self.quantization == "4bit":
            kwargs["quantization_config"] = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_compute_dtype=torch.bfloat16,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
                llm_int8_skip_modules=SKIP_MODULES,
            )
            kwargs["device_map"] = {"": 0}

        model = AutoModel.from_pretrained(str(self.model_dir), **kwargs)
        if self.quantization != "4bit":
            model = model.cuda()
        model.eval()

        self._tokenizer = AutoTokenizer.from_pretrained(str(self.model_dir), trust_remote_code=True)
        model.init_tts()
        self._model = model

        # Keep ref_audio + prompt light; cap max_new_tokens so replies stay kid-friendly (2-3 sentences)
        # Note: reset_session uses torch allocator headroom and NVML total used.
        ref_path = self.ref_audio_path
        if not ref_path.exists():
            fallback = self.model_dir / "assets" / "system_ref_audio.wav"
            if fallback.exists():
                ref_path = fallback
        if ref_path.exists():
            self._ref_audio_16k, _ = librosa.load(str(ref_path), sr=16000, mono=True, duration=4.5)
            logger.info("Loaded ref audio: %s (%.2fs)", ref_path, len(self._ref_audio_16k) / 16000.0)
        else:
            self._ref_audio_16k = None
            logger.warning("No ref_audio found; running without voice clone prompt")

        self._reset_session_sync(summary="")

    async def reset_session(self, summary: str = "") -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._reset_session_sync, summary)

    def _reset_session_sync(self, summary: str = "") -> None:
        with self._lock:
            self._reset_session_locked(summary)

    def _reset_session_locked(self, summary: str = "") -> None:
        import torch

        if self._model is None:
            return
        self._session_id = f"s-{uuid.uuid4().hex[:8]}"
        self._model.reset_session(reset_token2wav_cache=True)
        if self._ref_audio_16k is not None:
            self._model.init_token2wav_cache(prompt_speech_16k=self._ref_audio_16k)

        _ = summary
        prompt_text = f"{self.system_prompt}\n今天是{format_current_date()}。"

        # Keep reference audio strictly in init_token2wav_cache() for TTS voice cloning;
        # do NOT feed ref audio into the LLM system prompt or it may echo the reference words.
        self._model.streaming_prefill(
            session_id=self._session_id,
            msgs=[{"role": "system", "content": [prompt_text]}],
            omni_mode=False,
            is_last_chunk=True,
        )
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        self._dirty = False

    async def generate_reply(
        self,
        utterance_pcm16_16k: np.ndarray,
        turn_id: int,
        cancel_event: asyncio.Event,
        extra_context: str = "",
    ) -> AsyncIterator[EngineChunk]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Optional[EngineChunk]] = asyncio.Queue()

        def worker() -> None:
            t0 = time.perf_counter()
            got_first_audio = False
            try:
                if self._model is None:
                    raise RuntimeError("MiniCPM-o model is not loaded")
                audio_f32 = utterance_pcm16_16k.astype(np.float32) / 32768.0
                in_sr = 16000
                chunk_samples = in_sr
                total = audio_f32.size
                num_chunks = max(1, (total + chunk_samples - 1) // chunk_samples)

                with self._lock:
                    if self._dirty:
                        logger.info("Resetting dirty MiniCPM-o session before turn %d", turn_id)
                        self._reset_session_locked(summary="")

                    for idx in range(num_chunks):
                        if cancel_event.is_set():
                            self._dirty = True
                            return
                        s = idx * chunk_samples
                        e = min((idx + 1) * chunk_samples, total)
                        chunk = audio_f32[s:e]
                        is_last = idx == num_chunks - 1
                        if is_last and chunk.size < in_sr:
                            chunk = np.concatenate([chunk, np.zeros(in_sr - chunk.size, dtype=np.float32)])
                        if is_last and extra_context:
                            content = [
                                chunk,
                                (
                                    "（以下是刚联网查到的实时参考信息，请直接用自然亲切的中文口语简洁回答小朋友，"
                                    f"不要念括号或网址：{extra_context}）"
                                ),
                            ]
                        else:
                            content = [chunk]
                        self._model.streaming_prefill(
                            session_id=self._session_id,
                            msgs=[{"role": "user", "content": content}],
                            omni_mode=False,
                            is_last_chunk=is_last,
                        )

                    logger.info(
                        "[engine] turn=%d prefill done (chunks=%d, %.2fs)",
                        turn_id,
                        num_chunks,
                        time.perf_counter() - t0,
                    )
                    if cancel_event.is_set():
                        self._dirty = True
                        return

                    iter_gen = self._model.streaming_generate(
                        session_id=self._session_id,
                        generate_audio=True,
                        use_tts_template=True,
                        enable_thinking=False,
                        do_sample=True,
                        temperature=self.temperature,
                        max_new_tokens=self.max_new_tokens,
                        length_penalty=1.1,
                        repetition_penalty=1.15,
                    )
                    for wav_chunk, text_chunk in iter_gen:
                        if cancel_event.is_set():
                            self._dirty = True
                            logger.info("[engine] turn=%d cancelled mid-generate", turn_id)
                            return
                        pcm_np = None
                        if wav_chunk is not None:
                            if not got_first_audio:
                                got_first_audio = True
                                logger.info(
                                    "[engine] turn=%d first audio chunk in %.2fs",
                                    turn_id,
                                    time.perf_counter() - t0,
                                )
                            pcm_np = wav_chunk.detach().float().cpu().numpy().reshape(-1)
                        item = EngineChunk(
                            pcm_float32=pcm_np,
                            sample_rate=self.output_sample_rate,
                            text=text_chunk or "",
                            done=False,
                        )
                        loop.call_soon_threadsafe(queue.put_nowait, item)

                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    EngineChunk(pcm_float32=None, sample_rate=self.output_sample_rate, done=True),
                )
            except Exception as exc:
                self._dirty = True
                logger.exception("MiniCPM-o inference error on turn %d: %s", turn_id, exc)
                raise
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        future = loop.run_in_executor(self._executor, worker)
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=25.0)
                except asyncio.TimeoutError:
                    cancel_event.set()
                    self._dirty = True
                    logger.error("[engine] turn=%d timed out waiting for chunk", turn_id)
                    raise TimeoutError("MiniCPM-o chunk timeout")
                if item is None:
                    break
                yield item
                if item.done:
                    break
        finally:
            if not future.done():
                cancel_event.set()
            try:
                await asyncio.wait_for(future, timeout=3.0)
            except (Exception, asyncio.TimeoutError):
                pass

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

    async def close(self) -> None:
        self._executor.shutdown(wait=False)
