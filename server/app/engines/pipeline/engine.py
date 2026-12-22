"""Scheme B PipelineEngine: local SenseVoice ASR + CAM++ speaker ID + DeepSeek LLM + VoxCPM streaming TTS."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import AsyncIterator, Optional

import librosa
import numpy as np

from ...web_tools import format_current_date
from ..base import EngineChunk, OmniEngine
from .asr import AsrBackend, build_asr_backend
from .llm import OpenAICompatibleLlm
from .memory import PersistentMemoryStore
from .speaker_id import FamilySpeakerIdentifier, SpeakerMatch
from .text_splitter import StreamingSentenceSplitter
from .tts import TtsBackend, build_tts_backend

logger = logging.getLogger(__name__)


class PipelineEngine(OmniEngine):
    """Decoupled streaming voice pipeline behind the unified OmniEngine interface."""

    name = "pipeline-voxcpm-deepseek"
    output_sample_rate = 16000
    handles_asr_and_web = True
    auto_reset_enabled = False

    def __init__(
        self,
        config: dict,
        base_dir: Path,
        *,
        asr: Optional[AsrBackend] = None,
        speaker_id: Optional[FamilySpeakerIdentifier] = None,
        llm: Optional[OpenAICompatibleLlm] = None,
        tts: Optional[TtsBackend] = None,
        memory: Optional[PersistentMemoryStore] = None,
    ) -> None:
        self.full_cfg = config
        self.pipeline_cfg = config.get("pipeline", {})
        self.base_dir = Path(base_dir)

        self.preferred_max_reply_seconds = float(
            self.pipeline_cfg.get("max_reply_seconds", 45.0)
        )
        self.system_prompt = str(
            self.pipeline_cfg.get(
                "system_prompt",
                "你是小猪佩奇，一个天真可爱、活泼爱笑的儿童语音好朋友。请用自然亲切的中文口语聊天。",
            )
        ).strip()

        tts_cfg = self.pipeline_cfg.get("tts", {})
        self.empty_cache_after_turn = bool(tts_cfg.get("empty_cache_after_turn", True))
        self.first_sentence_min_chars = int(tts_cfg.get("first_sentence_min_chars", 6))
        self.sentence_max_chars = int(tts_cfg.get("sentence_max_chars", 60))
        self.ref_audio_path = (
            self.base_dir
            / str(tts_cfg.get("ref_audio_path", "../assets/ref_audio/peppa_boring_toy.wav"))
        ).resolve()
        self.configured_ref_text = str(tts_cfg.get("ref_text", "") or "").strip()

        self.asr: AsrBackend = asr or build_asr_backend(
            self.pipeline_cfg.get("asr", {}), self.base_dir
        )
        self.speaker_id: FamilySpeakerIdentifier = speaker_id or FamilySpeakerIdentifier(
            self.pipeline_cfg.get("speaker_id", {}), self.base_dir
        )
        self.llm: OpenAICompatibleLlm = llm or OpenAICompatibleLlm(
            self.pipeline_cfg.get("llm", {}),
            web_cfg=config.get("web_search", {}),
        )
        self.tts: TtsBackend = tts or build_tts_backend(tts_cfg, self.base_dir)
        self.memory: PersistentMemoryStore = memory or PersistentMemoryStore(
            self.pipeline_cfg.get("memory", {}), self.base_dir
        )

        self._cpu_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pipe-cpu")
        self._tts_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pipe-tts")
        self._compact_lock = asyncio.Lock()
        self._compact_tasks: set[asyncio.Task] = set()

    async def load(self) -> None:
        loop = asyncio.get_running_loop()

        # 1. Load CPU ears (ASR + CAM++ speaker ID) in parallel
        await asyncio.gather(
            loop.run_in_executor(self._cpu_executor, self.asr.load),
            loop.run_in_executor(self._cpu_executor, self.speaker_id.load),
        )
        self.memory.sync_speaker_metadata(self.speaker_id.list_speakers())

        # 2. Resolve reference audio transcript once if not provided in config
        ref_text = self.configured_ref_text
        if not ref_text and self.ref_audio_path.exists():
            ref_text = await loop.run_in_executor(
                self._cpu_executor, self._auto_transcribe_ref_audio
            )
            logger.info("Auto-transcribed ref audio (%s): %s", self.ref_audio_path.name, ref_text)

        # 3. Load & warm up local streaming voice-cloning TTS
        await loop.run_in_executor(self._tts_executor, self.tts.load, ref_text)
        self.output_sample_rate = int(self.tts.sample_rate)

        logger.info(
            "PipelineEngine ready | asr=%s | spk_enrolled=%d | llm=%s | tts=%s (sr=%d, VRAM=%.2f GB)",
            self.asr.name,
            len(self.speaker_id.list_speakers()),
            self.llm.model,
            self.tts.name,
            self.output_sample_rate,
            self.vram_used_gb(),
        )

    def _auto_transcribe_ref_audio(self) -> str:
        wav, _ = librosa.load(str(self.ref_audio_path), sr=16000, mono=True)
        pcm16 = np.clip(wav * 32767.0, -32768.0, 32767.0).astype(np.int16)
        return self.asr.transcribe_pcm16(pcm16, sample_rate=16000)

    def _build_messages(self, speaker: SpeakerMatch, user_text: str) -> list[dict]:
        memory_prompt = self.memory.build_memory_prompt(speaker)
        system_content = (
            f"{self.system_prompt}\n"
            f"今天是{format_current_date()}。\n"
            f"{memory_prompt}"
        ).strip()

        messages: list[dict] = [{"role": "system", "content": system_content}]
        messages.extend(self.memory.get_recent_messages())
        cur_content = f"[{speaker.name}] {user_text}" if speaker.is_known else user_text
        messages.append({"role": "user", "content": cur_content})
        return messages

    async def generate_reply(
        self,
        utterance_pcm16_16k: np.ndarray,
        turn_id: int,
        cancel_event: asyncio.Event,
        extra_context: str = "",
    ) -> AsyncIterator[EngineChunk]:
        _ = extra_context
        loop = asyncio.get_running_loop()
        t0 = time.perf_counter()

        # Stage 1: concurrent CPU ASR + family speaker ID
        asr_fut = loop.run_in_executor(
            self._cpu_executor, self.asr.transcribe_pcm16, utterance_pcm16_16k, 16000
        )
        spk_fut = loop.run_in_executor(
            self._cpu_executor, self.speaker_id.identify, utterance_pcm16_16k, 16000
        )
        transcript, speaker = await asyncio.gather(asr_fut, spk_fut)
        transcript = (transcript or "").strip()
        # Ignore punctuation-only non-speech (e.g. "。") without invoking LLM
        if transcript and not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in transcript):
            logger.info("[pipeline] turn=%d ignoring punctuation-only ASR: %r", turn_id, transcript)
            transcript = ""

        if speaker.is_known:
            self.memory.sync_speaker_metadata(self.speaker_id.list_speakers())

        logger.info(
            "[pipeline] turn=%d asr=%.0fms spk=%s text=%s",
            turn_id,
            (time.perf_counter() - t0) * 1000.0,
            speaker.display_label,
            transcript[:80],
        )

        # Emit immediate metadata chunk so DeviceSession logs [用户][说话人]
        yield EngineChunk(
            pcm_float32=None,
            sample_rate=self.output_sample_rate,
            text="",
            done=False,
            user_transcript=transcript,
            speaker_label=speaker.display_label,
        )

        if not transcript or cancel_event.is_set():
            yield EngineChunk(
                pcm_float32=None,
                sample_rate=self.output_sample_rate,
                text="",
                done=True,
            )
            return

        # Stage 2: concurrent LLM SSE -> sentence splitter -> TTS streaming worker -> audio_queue
        messages = self._build_messages(speaker, transcript)
        splitter = StreamingSentenceSplitter(
            first_sentence_min_chars=self.first_sentence_min_chars,
            sentence_max_chars=self.sentence_max_chars,
        )

        sentence_queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        audio_queue: asyncio.Queue[Optional[EngineChunk]] = asyncio.Queue()
        thread_cancel = threading.Event()
        llm_error: list[BaseException] = []
        tts_error: list[BaseException] = []
        spoken_sentences: list[str] = []
        full_reply_parts: list[str] = []
        was_cancelled = False

        async def llm_producer() -> None:
            try:
                async for ev in self.llm.stream_chat(messages, cancel_event=cancel_event):
                    if cancel_event.is_set():
                        thread_cancel.set()
                        return
                    if ev.web_context:
                        await audio_queue.put(
                            EngineChunk(
                                pcm_float32=None,
                                sample_rate=self.output_sample_rate,
                                web_context=ev.web_context,
                            )
                        )
                    if ev.text_delta:
                        full_reply_parts.append(ev.text_delta)
                        for sent in splitter.feed(ev.text_delta):
                            await sentence_queue.put(sent)
                if not cancel_event.is_set():
                    for sent in splitter.flush():
                        await sentence_queue.put(sent)
            except asyncio.CancelledError:
                thread_cancel.set()
            except Exception as exc:
                llm_error.append(exc)
                logger.exception("[pipeline] turn=%d LLM error: %s", turn_id, exc)
            finally:
                await sentence_queue.put(None)

        def tts_worker() -> None:
            first_audio_logged = False
            try:
                while not thread_cancel.is_set():
                    fut = asyncio.run_coroutine_threadsafe(sentence_queue.get(), loop)
                    try:
                        sentence = fut.result(timeout=60.0)
                    except Exception:
                        break
                    if sentence is None or thread_cancel.is_set():
                        break
                    spoken_sentences.append(sentence)
                    for wav_chunk in self.tts.synthesize_streaming(sentence, cancel_event=thread_cancel):
                        if thread_cancel.is_set():
                            break
                        if not first_audio_logged:
                            first_audio_logged = True
                            logger.info(
                                "[pipeline] turn=%d first TTS chunk in %.2fs",
                                turn_id,
                                time.perf_counter() - t0,
                            )
                        loop.call_soon_threadsafe(
                            audio_queue.put_nowait,
                            EngineChunk(
                                pcm_float32=wav_chunk,
                                sample_rate=self.output_sample_rate,
                                text="",
                            ),
                        )
            except Exception as exc:
                tts_error.append(exc)
                logger.exception("[pipeline] turn=%d TTS error: %s", turn_id, exc)
            finally:
                if self.empty_cache_after_turn:
                    self.tts.empty_cache()
                loop.call_soon_threadsafe(audio_queue.put_nowait, None)

        llm_task = asyncio.create_task(llm_producer())
        tts_future = loop.run_in_executor(self._tts_executor, tts_worker)

        try:
            while True:
                if cancel_event.is_set():
                    was_cancelled = True
                    thread_cancel.set()
                    break
                try:
                    item = await asyncio.wait_for(audio_queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                if item is None:
                    break
                yield item
        finally:
            if cancel_event.is_set():
                was_cancelled = True
            thread_cancel.set()
            if not llm_task.done():
                llm_task.cancel()
            try:
                await asyncio.wait_for(llm_task, timeout=1.0)
            except (Exception, asyncio.CancelledError, asyncio.TimeoutError):
                pass
            try:
                await asyncio.wait_for(tts_future, timeout=3.0)
            except (Exception, asyncio.TimeoutError):
                pass

        if llm_error and not spoken_sentences and not was_cancelled:
            raise llm_error[0]
        if tts_error and not was_cancelled:
            raise tts_error[0]

        reply_text = "".join(full_reply_parts).strip() if not was_cancelled else "".join(spoken_sentences).strip()
        if reply_text:
            self.memory.record_turn(
                speaker=speaker,
                user_text=transcript,
                assistant_text=reply_text,
                truncated=was_cancelled,
            )
            if self.memory.needs_summarization() and not was_cancelled:
                self._schedule_compaction()

        if not was_cancelled:
            yield EngineChunk(
                pcm_float32=None,
                sample_rate=self.output_sample_rate,
                text=reply_text,
                done=True,
            )

    def _schedule_compaction(self) -> None:
        async def _run() -> None:
            if self._compact_lock.locked():
                return
            async with self._compact_lock:
                try:
                    await self.memory.compact_with_llm(self.llm)
                except Exception as exc:
                    logger.warning("Background memory compaction failed: %s", exc)

        task = asyncio.create_task(_run())
        self._compact_tasks.add(task)
        task.add_done_callback(self._compact_tasks.discard)

    def list_speakers_info(self) -> list[dict]:
        return self.speaker_id.list_speakers()

    def get_memory_snapshot(self) -> dict:
        return self.memory.snapshot()

    async def reset_session(self, summary: str = "") -> None:
        _ = summary
        self.memory.clear_short_term()

    def vram_used_gb(self) -> float:
        return self.tts.vram_used_gb()

    async def close(self) -> None:
        for t in list(self._compact_tasks):
            t.cancel()
        await self.llm.close()
        self._cpu_executor.shutdown(wait=False)
        self._tts_executor.shutdown(wait=False)
