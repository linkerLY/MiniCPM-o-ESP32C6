"""Per-device WebSocket session manager with credit flow control and VRAM guard."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Optional

import numpy as np
from fastapi import WebSocket

from .audio_codec import decode_ima_adpcm, encode_ima_adpcm, resample_float_to_int16
from .engines.base import OmniEngine
from .web_tools import WebContextHelper
from .protocol import (
    FLAG_ADPCM,
    ProtocolError,
    pack_audio_frame,
    unpack_audio_frame,
)

logger = logging.getLogger(__name__)
chat_log = logging.getLogger("chat_live")


class DeviceSession:
    """Manages one active ESP32-C6 (or simulator) WebSocket conversation."""

    def __init__(
        self,
        websocket: WebSocket,
        device_id: str,
        engine: OmniEngine,
        config: dict,
        web_helper: Optional[WebContextHelper] = None,
    ) -> None:
        self.ws = websocket
        self.device_id = device_id
        self.session_id = f"s-{uuid.uuid4().hex[:8]}"
        self.engine = engine
        self.cfg = config
        self.web_helper = web_helper

        audio_cfg = config.get("audio", {})
        eng_cfg = config.get("engine", {})

        self.device_rate = int(audio_cfg.get("device_sample_rate", 16000))
        self.codec = str(audio_cfg.get("codec", "adpcm")).lower()
        self.frame_ms = int(audio_cfg.get("frame_ms", 20))
        self.frame_samples = self.device_rate * self.frame_ms // 1000
        self.turn_silence_ms = int(audio_cfg.get("turn_silence_ms", 1000))
        self.rx_buf_bytes = int(audio_cfg.get("default_rx_buf_bytes", 20480))
        self.low_watermark_bytes = int(audio_cfg.get("low_watermark_bytes", 2048))

        self.max_reply_seconds = float(eng_cfg.get("max_reply_seconds", 20.0))
        pref_max = getattr(engine, "preferred_max_reply_seconds", None)
        if pref_max is not None:
            self.max_reply_seconds = float(pref_max)
        self.reset_every_turns = int(eng_cfg.get("reset_every_turns", 8))
        self.vram_reset_threshold_gb = float(eng_cfg.get("vram_reset_threshold_gb", 12.5))

        self.chat_active = False
        self.state = "idle"
        self.turn_id = 0
        self.turns_since_reset = 0
        self.cancelled_up_to_turn = 0
        self.history_summaries: list[str] = []

        # Uplink buffer
        self._uplink_chunks: list[np.ndarray] = []
        self._uplink_turn_id = 0
        self._last_audio_ts = 0.0
        self._silence_task: Optional[asyncio.Task] = None

        # Active reply task & flow control
        self._reply_task: Optional[asyncio.Task] = None
        self._cancel_event = asyncio.Event()
        self._free_bytes = self.rx_buf_bytes
        self._credit_event = asyncio.Event()
        self._credit_event.set()
        self._send_lock = asyncio.Lock()

    async def send_json(self, payload: dict) -> None:
        async with self._send_lock:
            await asyncio.wait_for(
                self.ws.send_text(json.dumps(payload, ensure_ascii=False)),
                timeout=5.0,
            )

    async def send_bytes(self, data: bytes) -> None:
        async with self._send_lock:
            await asyncio.wait_for(self.ws.send_bytes(data), timeout=5.0)

    async def set_state(self, state: str, text_short: str = "") -> None:
        self.state = state
        await self.send_json(
            {"type": "state.update", "state": state, "text_short": text_short[:48]}
        )

    async def run(self) -> None:
        """Main receive loop for the WebSocket session."""
        await self.send_json(
            {
                "type": "session.ready",
                "session_id": self.session_id,
                "server_time": int(time.time()),
            }
        )
        await self.set_state("idle", "Ready")

        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("text") is not None:
                    await self._handle_json(msg["text"])
                elif msg.get("bytes") is not None:
                    await self._handle_binary(msg["bytes"])
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        if self._silence_task and not self._silence_task.done():
            self._silence_task.cancel()
        await self._cancel_active_reply()
        self._uplink_chunks.clear()

    async def _handle_json(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            await self.send_json({"type": "error", "code": "BAD_JSON", "message": "Invalid JSON"})
            return

        msg_type = data.get("type", "")
        if msg_type == "session.hello":
            self.codec = str(data.get("codec", self.codec)).lower()
            self.rx_buf_bytes = max(1024, int(data.get("rx_buf_bytes", self.rx_buf_bytes)))
            self._free_bytes = self.rx_buf_bytes
            self._credit_event.set()
            logger.info(
                "[%s] hello codec=%s rx_buf=%d", self.device_id, self.codec, self.rx_buf_bytes
            )
        elif msg_type == "chat.start":
            self.chat_active = True
            self._uplink_chunks.clear()
            await self.set_state("listening", "Listening")
            logger.info("[%s] chat.start", self.device_id)
            chat_log.info("[状态] %s 开始对话（监听中）", self.device_id)
        elif msg_type == "chat.stop":
            self.chat_active = False
            self._uplink_chunks.clear()
            if self._silence_task and not self._silence_task.done():
                self._silence_task.cancel()
            await self._cancel_active_reply()
            await self.set_state("idle", "Paused")
            logger.info("[%s] chat.stop", self.device_id)
            chat_log.info("[状态] %s 暂停对话（待机）", self.device_id)
        elif msg_type == "barge_in":
            req_turn = int(data.get("turn_id", self.turn_id))
            self.cancelled_up_to_turn = max(self.cancelled_up_to_turn, req_turn)
            await self._cancel_active_reply()
            self._free_bytes = self.rx_buf_bytes
            self._credit_event.set()
            if self.chat_active:
                await self.set_state("listening", "Listening")
            logger.info("[%s] barge_in turn=%d", self.device_id, req_turn)
            chat_log.info("[状态] %s 触发打断 (turn=%d)", self.device_id, req_turn)
        elif msg_type == "playback.credit":
            free = int(data.get("free_bytes", self.rx_buf_bytes))
            self._free_bytes = max(0, min(self.rx_buf_bytes, free))
            if self._free_bytes >= self.low_watermark_bytes:
                self._credit_event.set()
        elif msg_type == "ping":
            await self.send_json({"type": "pong", "ts": data.get("ts", int(time.time() * 1000))})
        else:
            logger.debug("[%s] ignored message type=%s", self.device_id, msg_type)

    async def _handle_binary(self, data: bytes) -> None:
        try:
            frame = unpack_audio_frame(data)
        except ProtocolError as exc:
            await self.send_json({"type": "error", "code": "BAD_FRAME", "message": str(exc)})
            return

        if not self.chat_active:
            return
        if frame.turn_id and frame.turn_id <= self.cancelled_up_to_turn:
            return

        # Decode payload into 16 kHz mono int16 PCM
        if frame.payload:
            if frame.flags & FLAG_ADPCM:
                pcm = decode_ima_adpcm(frame.payload, frame.sample_count)
            else:
                pcm = np.frombuffer(frame.payload, dtype="<i2").copy()
            if pcm.size > 0:
                self._uplink_chunks.append(pcm)
                self._uplink_turn_id = frame.turn_id
                self._last_audio_ts = time.monotonic()

        if frame.is_end:
            await self._commit_utterance()
        else:
            # Schedule fallback turn-end timer if client stops sending without FLAG_END
            if self._silence_task and not self._silence_task.done():
                self._silence_task.cancel()
            self._silence_task = asyncio.create_task(self._silence_watchdog())

    async def _silence_watchdog(self) -> None:
        try:
            await asyncio.sleep(self.turn_silence_ms / 1000.0 + 0.15)
            if self.chat_active and self._uplink_chunks:
                await self._commit_utterance()
        except asyncio.CancelledError:
            return

    async def _cancel_active_reply(self) -> None:
        self._cancel_event.set()
        self._credit_event.set()
        task = self._reply_task
        if task and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        self._reply_task = None

    async def _commit_utterance(self) -> None:
        if self._silence_task and not self._silence_task.done():
            self._silence_task.cancel()
        if not self._uplink_chunks:
            return

        chunks = self._uplink_chunks
        self._uplink_chunks = []
        utterance = np.concatenate(chunks)
        dur_s = utterance.size / self.device_rate
        rms = float(np.sqrt(np.mean(utterance.astype(np.float32) ** 2)))
        if utterance.size < int(self.device_rate * 0.35) or rms < 160.0:
            chat_log.info("[跳过] 静音/环境噪声 (%.2fs, rms=%.0f)", dur_s, rms)
            return
        logger.info(
            "[%s] commit turn=%d samples=%d (%.2fs) rms=%.1f",
            self.device_id,
            max(self.turn_id + 1, self._uplink_turn_id),
            utterance.size,
            dur_s,
            rms,
        )

        await self._cancel_active_reply()
        self.turn_id = max(self.turn_id + 1, self._uplink_turn_id)
        current_turn = self.turn_id
        self._cancel_event = asyncio.Event()
        self._reply_task = asyncio.create_task(self._run_reply(current_turn, utterance, rms))

    async def _run_reply(self, turn_id: int, utterance_pcm16_16k: np.ndarray, rms: float = 0.0) -> None:
        use_adpcm = self.codec == "adpcm"
        seq = 0
        total_out_samples = 0
        max_out_samples = int(self.max_reply_seconds * self.device_rate)
        reply_texts: list[str] = []
        pcm_tail = np.zeros(0, dtype=np.int16)
        t_turn_start = time.perf_counter()
        ttfa_s: Optional[float] = None

        try:
            self._free_bytes = self.rx_buf_bytes
            self._credit_event.set()
            speaking_sent = False
            await self.set_state("thinking", "Thinking")
            await self.send_json(
                {
                    "type": "audio.start",
                    "turn_id": turn_id,
                    "codec": "adpcm" if use_adpcm else "pcm16",
                    "sample_rate": self.device_rate,
                }
            )

            dur_s = utterance_pcm16_16k.size / self.device_rate
            handles_asr_and_web = bool(getattr(self.engine, "handles_asr_and_web", False))
            transcript = ""
            extra_context = ""
            logged_user = False
            logged_web = False
            if not handles_asr_and_web:
                if self.web_helper is not None and self.web_helper.enabled:
                    transcript, extra_context = await self.web_helper.build_context(utterance_pcm16_16k)
                    if rms > 0.0 and rms < 260.0 and len(transcript.strip()) < 2:
                        chat_log.info("[跳过] 低音量非语音 (%.2fs, rms=%.0f, asr=%s)", dur_s, rms, transcript.strip())
                        await self.send_json(
                            {"type": "audio.end", "turn_id": turn_id, "total_samples": 0}
                        )
                        if self.chat_active:
                            await self.set_state("listening", "Listening")
                        return
                    if extra_context:
                        logger.info(
                            "[%s] web_context turn=%d query=%s ctx=%s",
                            self.device_id,
                            turn_id,
                            transcript[:60],
                            extra_context[:160],
                        )
                        chat_log.info("[联网] %s", extra_context[:180])

                chat_log.info(
                    "[用户] %s (%.1fs, rms=%.0f)",
                    transcript.strip() or "<语音输入>",
                    dur_s,
                    rms,
                )

            reply_timeout_s = max(45.0, self.max_reply_seconds + 20.0)
            async with asyncio.timeout(reply_timeout_s):
                gen = self.engine.generate_reply(
                    utterance_pcm16_16k,
                    turn_id,
                    self._cancel_event,
                    extra_context=extra_context,
                )
                try:
                    async for chunk in gen:
                        if self._cancel_event.is_set() or not self.chat_active:
                            logger.info(
                                "[%s] turn=%d aborted (cancel=%s active=%s)",
                                self.device_id,
                                turn_id,
                                self._cancel_event.is_set(),
                                self.chat_active,
                            )
                            return
                        if handles_asr_and_web:
                            if not logged_user and (chunk.user_transcript or chunk.speaker_label):
                                logged_user = True
                                spk_prefix = f"[{chunk.speaker_label}] " if chunk.speaker_label else ""
                                transcript = chunk.user_transcript
                                chat_log.info(
                                    "[用户] %s%s (%.1fs, rms=%.0f)",
                                    spk_prefix,
                                    chunk.user_transcript.strip() or "<无语音>",
                                    dur_s,
                                    rms,
                                )
                            if not logged_web and chunk.web_context:
                                logged_web = True
                                logger.info(
                                    "[%s] web_context turn=%d query=%s ctx=%s",
                                    self.device_id,
                                    turn_id,
                                    transcript[:60],
                                    chunk.web_context[:160],
                                )
                                chat_log.info("[联网] %s", chunk.web_context[:180])
                        if chunk.text:
                            reply_texts.append(chunk.text)
                        if chunk.pcm_float32 is not None and chunk.pcm_float32.size > 0:
                            if not speaking_sent:
                                speaking_sent = True
                                ttfa_s = time.perf_counter() - t_turn_start
                                await self.set_state("speaking", "Speaking")
                            pcm16 = resample_float_to_int16(
                                chunk.pcm_float32, chunk.sample_rate, self.device_rate
                            )
                            if pcm_tail.size > 0:
                                pcm16 = np.concatenate([pcm_tail, pcm16])
                                pcm_tail = np.zeros(0, dtype=np.int16)

                            offset = 0
                            while offset + self.frame_samples <= pcm16.size:
                                if self._cancel_event.is_set() or not self.chat_active:
                                    logger.info(
                                        "[%s] turn=%d aborted mid-send (cancel=%s active=%s)",
                                        self.device_id,
                                        turn_id,
                                        self._cancel_event.is_set(),
                                        self.chat_active,
                                    )
                                    return
                                if total_out_samples >= max_out_samples:
                                    logger.info("[%s] turn=%d hit max_reply_seconds", self.device_id, turn_id)
                                    break
                                frame_pcm = pcm16[offset : offset + self.frame_samples]
                                offset += self.frame_samples
                                seq, total_out_samples = await self._send_paced_frame(
                                    turn_id, seq, total_out_samples, frame_pcm, use_adpcm, False
                                )
                            if total_out_samples >= max_out_samples:
                                break
                            pcm_tail = pcm16[offset:]
                finally:
                    await gen.aclose()

            # Flush remaining tail
            if pcm_tail.size > 0 and not self._cancel_event.is_set() and self.chat_active:
                seq, total_out_samples = await self._send_paced_frame(
                    turn_id, seq, total_out_samples, pcm_tail, use_adpcm, True
                )
            elif not self._cancel_event.is_set() and self.chat_active:
                end_pkt = pack_audio_frame(
                    turn_id=turn_id,
                    seq=seq,
                    sample_count=0,
                    payload=b"",
                    downlink=True,
                    adpcm=use_adpcm,
                    end=True,
                )
                await self.send_bytes(end_pkt)

            if not self._cancel_event.is_set() and self.chat_active:
                await self.send_json(
                    {
                        "type": "audio.end",
                        "turn_id": turn_id,
                        "total_samples": total_out_samples,
                    }
                )
                short = "".join(reply_texts).strip()
                if handles_asr_and_web and total_out_samples == 0 and not short:
                    chat_log.info("[跳过] 未识别到有效语音 (%.2fs, rms=%.0f)", dur_s, rms)
                    await self.set_state("listening", "Listening")
                    return

                logger.info(
                    "[%s] reply done turn=%d samples=%d (%.2fs) text=%s",
                    self.device_id,
                    turn_id,
                    total_out_samples,
                    total_out_samples / self.device_rate,
                    short[:120],
                )
                vram_gb = self.engine.vram_used_gb()
                chat_log.info(
                    "[回复] %s (首字 %.2fs, 音频 %.1fs, 显存 %.2f GB)",
                    short or "<无文本>",
                    ttfa_s or 0.0,
                    total_out_samples / self.device_rate,
                    vram_gb,
                )
                await self.set_state("listening", "Listening")

                # Periodic KV cache soft-reset / VRAM guard (do NOT re-inject verbatim past replies)
                if getattr(self.engine, "auto_reset_enabled", True):
                    self.turns_since_reset += 1
                    if (
                        self.turns_since_reset >= self.reset_every_turns
                        or vram_gb >= self.vram_reset_threshold_gb
                    ):
                        logger.info(
                            "[%s] soft-resetting engine (turns=%d, vram=%.2f GB)",
                            self.device_id,
                            self.turns_since_reset,
                            vram_gb,
                        )
                        chat_log.info("[状态] 自动清理显存缓存 (轮次=%d, 显存=%.2f GB)", self.turns_since_reset, vram_gb)
                        self.history_summaries.clear()
                        await self.engine.reset_session(summary="")
                        self.turns_since_reset = 0

        except asyncio.CancelledError:
            logger.info("[%s] turn=%d cancelled", self.device_id, turn_id)
            return
        except Exception as exc:
            logger.exception("[%s] reply error: %s", self.device_id, exc)
            chat_log.info("[错误] turn=%d: %s", turn_id, exc)
            try:
                await self.send_json({"type": "error", "code": "ENGINE_ERROR", "message": str(exc)})
                await self.send_json(
                    {
                        "type": "audio.end",
                        "turn_id": turn_id,
                        "total_samples": total_out_samples,
                    }
                )
                if self.chat_active:
                    await self.set_state("listening", "Listening")
            except Exception:
                pass

    async def _send_paced_frame(
        self,
        turn_id: int,
        seq: int,
        total_samples: int,
        frame_pcm: np.ndarray,
        use_adpcm: bool,
        end: bool,
    ) -> tuple[int, int]:
        payload = encode_ima_adpcm(frame_pcm) if use_adpcm else frame_pcm.astype("<i2").tobytes()
        pkt = pack_audio_frame(
            turn_id=turn_id,
            seq=seq,
            sample_count=int(frame_pcm.size),
            payload=payload,
            downlink=True,
            adpcm=use_adpcm,
            end=end,
        )

        # Wait briefly if reported RX buffer window is full
        if self._free_bytes < len(payload) + 16:
            self._credit_event.clear()
            try:
                await asyncio.wait_for(self._credit_event.wait(), timeout=0.15)
            except asyncio.TimeoutError:
                pass

        await self.send_bytes(pkt)
        self._free_bytes = max(0, self._free_bytes - len(payload))
        return seq + 1, total_samples + int(frame_pcm.size)
