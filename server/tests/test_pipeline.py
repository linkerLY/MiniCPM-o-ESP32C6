"""Unit & integration tests for Scheme B pipeline engine (no GPU or live API required)."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from typing import AsyncIterator, Iterator, Optional

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.audio_codec import encode_ima_adpcm
from app.engines.pipeline.asr import AsrBackend
from app.engines.pipeline.engine import PipelineEngine
from app.engines.pipeline.llm import LlmEvent, OpenAICompatibleLlm
from app.engines.pipeline.memory import PersistentMemoryStore
from app.engines.pipeline.speaker_id import FamilySpeakerIdentifier, SpeakerMatch
from app.engines.pipeline.text_splitter import StreamingSentenceSplitter, clean_for_tts
from app.engines.pipeline.tts import TtsBackend
from app.main import create_app
from app.protocol import FLAG_ADPCM, FLAG_DOWNLINK, pack_audio_frame, unpack_audio_frame


def test_clean_for_tts_and_splitter_eager_first():
    cleaned = clean_for_tts("**你好呀！**（开心）看这里 https://example.com 😊 - 测试 3.5 秒")
    assert "http" not in cleaned
    assert "开心" not in cleaned
    assert "**" not in cleaned
    assert "😊" not in cleaned
    assert "3.5" in cleaned

    sp = StreamingSentenceSplitter(first_sentence_min_chars=6, sentence_max_chars=30)
    # First chunk too short, hold
    assert sp.feed("嗨，") == []
    # Reaches >= 6 chars with comma -> eager split for first sentence!
    out1 = sp.feed("你好呀小宝贝，今天")
    assert len(out1) == 1
    assert "你好呀小宝贝" in out1[0]
    # Subsequent chunk with comma shouldn't split yet (under max_chars)
    assert sp.feed("天气真好，我们去") == []
    # Strong punctuation splits second sentence
    out2 = sp.feed("公园玩吧！")
    assert len(out2) == 1
    assert "公园玩吧" in out2[0]
    # Decimal dot should NOT split
    assert sp.feed("现在温度是 3.5 度") == []
    tail = sp.flush()
    assert tail == ["现在温度是 3.5 度"]


def test_speaker_id_enroll_match_margin_and_reload(tmp_path: Path):
    spk_file = tmp_path / "speakers.json"
    ident = FamilySpeakerIdentifier(
        {
            "enabled": True,
            "model_path": str(tmp_path / "unused.onnx"),
            "speakers_file": str(spk_file),
            "threshold": 0.65,
            "margin": 0.08,
            "min_audio_seconds": 0.5,
        },
        base_dir=tmp_path,
    )

    v_kid = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    v_dad = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)

    ident.enroll_embeddings("kid1", "乐乐", [v_kid], role="女儿", age="5岁", notes="喜欢恐龙")
    ident.enroll_embeddings("dad", "爸爸", [v_dad], role="爸爸")

    # Match clear kid voice
    m_kid = ident.match_embedding(np.array([0.98, 0.1, 0.0, 0.0], dtype=np.float32))
    assert m_kid.is_known
    assert m_kid.speaker_id == "kid1"
    assert m_kid.name == "乐乐"
    assert m_kid.score > 0.9

    # Reject ambiguous voice between kid and dad (margin < 0.08)
    m_ambig = ident.match_embedding(np.array([0.71, 0.70, 0.0, 0.0], dtype=np.float32))
    assert not m_ambig.is_known

    # Reject completely unknown orthogonal voice
    m_unk = ident.match_embedding(np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32))
    assert not m_unk.is_known

    # Verify fresh instance reloads persisted JSON
    ident2 = FamilySpeakerIdentifier(
        {"enabled": True, "speakers_file": str(spk_file), "threshold": 0.65, "margin": 0.08},
        base_dir=tmp_path,
    )
    listed = ident2.list_speakers()
    assert {s["speaker_id"] for s in listed} == {"kid1", "dad"}

    # Remove speaker
    assert ident2.remove_speaker("dad") is True
    assert {s["speaker_id"] for s in ident2.list_speakers()} == {"kid1"}


class _FakeSummaryLlm:
    async def complete_json(self, messages, timeout_s=20.0):
        return {
            "summary": "乐乐和佩奇聊了最喜欢的霸王龙绘本。",
            "family_facts": ["家里周末喜欢去公园野餐"],
            "speaker_facts": {"kid1": ["最喜欢霸王龙"], "爸爸": ["喜欢早起跑步"]},
        }


def test_persistent_memory_and_compaction(tmp_path: Path):
    mem_file = tmp_path / "memory.json"
    store = PersistentMemoryStore(
        {
            "enabled": True,
            "memory_file": str(mem_file),
            "max_recent_turns": 4,
            "summarize_after_turns": 6,
            "auto_extract_facts": True,
        },
        base_dir=tmp_path,
    )
    store.sync_speaker_metadata(
        [
            {"speaker_id": "kid1", "name": "乐乐", "role": "女儿", "age": "5岁", "notes": "爱笑"},
            {"speaker_id": "dad", "name": "爸爸", "role": "爸爸", "age": "", "notes": ""},
        ]
    )
    kid = SpeakerMatch(speaker_id="kid1", name="乐乐", role="女儿", age="5岁", notes="爱笑", score=0.9)
    for i in range(6):
        store.record_turn(kid, f"问题{i}", f"回答{i}")

    assert store.needs_summarization() is True
    ok = asyncio.run(store.compact_with_llm(_FakeSummaryLlm()))
    assert ok is True

    # Reload from disk and verify durable memory persisted
    reloaded = PersistentMemoryStore(
        {"enabled": True, "memory_file": str(mem_file), "max_recent_turns": 4, "summarize_after_turns": 6},
        base_dir=tmp_path,
    )
    prompt = reloaded.build_memory_prompt(kid)
    assert "乐乐" in prompt
    assert "霸王龙" in prompt
    assert "野餐" in prompt
    assert "早起跑步" in prompt
    # Only the newest keep_n turns remain verbatim
    assert len(reloaded.get_recent_messages()) < 12


def test_llm_sse_streaming_and_tool_call():
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "deepseek-flash"

        if call_count == 1:
            # First turn emits a tool call for get_current_time
            sse = (
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"get_current_time","arguments":"{}"}}]}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        # Second turn verifies tool result arrived and streams answer
        assert any(m.get("role") == "tool" for m in body["messages"])
        sse = (
            'data: {"choices":[{"delta":{"content":"现在是"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"下午时间，我们一起玩吧！"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    async def _run():
        llm = OpenAICompatibleLlm(
            {
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-flash",
                "api_key": "test-key",
                "enable_tools": True,
            }
        )
        llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        events = [ev async for ev in llm.stream_chat([{"role": "user", "content": "现在几点"}])]
        await llm.close()
        return events

    events = asyncio.run(_run())
    assert call_count == 2
    assert any("时间" in ev.web_context for ev in events)
    assert "".join(ev.text_delta for ev in events) == "现在是下午时间，我们一起玩吧！"


class _MockAsr(AsrBackend):
    name = "mock-asr"

    def load(self) -> None:
        return

    def transcribe_pcm16(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> str:
        return "佩奇现在几点啦"


class _MockSpk(FamilySpeakerIdentifier):
    def load(self) -> None:
        self.enroll_embeddings(
            "kid1", "乐乐", [np.array([1.0, 0.0], dtype=np.float32)], role="女儿", age="5岁"
        )

    def identify(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> SpeakerMatch:
        return SpeakerMatch(
            speaker_id="kid1", name="乐乐", role="女儿", age="5岁", score=0.88, margin=0.25
        )


class _MockLlm:
    model = "deepseek-flash-mock"

    async def stream_chat(self, messages, cancel_event=None) -> AsyncIterator[LlmEvent]:
        yield LlmEvent(web_context="时间: 2026年12月22日 16:00")
        for tok in ("乐乐你好呀，", "现在是下午四点啦，", "我们去跳泥坑吧！"):
            if cancel_event and cancel_event.is_set():
                return
            yield LlmEvent(text_delta=tok)
            await asyncio.sleep(0.01)

    async def complete_json(self, messages, timeout_s=20.0):
        return None

    async def close(self) -> None:
        return


class _MockTts(TtsBackend):
    name = "mock-voxcpm"
    sample_rate = 16000

    def load(self, ref_text_override: str = "") -> None:
        self.ref_text = ref_text_override

    def synthesize_streaming(self, text: str, cancel_event: Optional[threading.Event] = None) -> Iterator[np.ndarray]:
        t = np.arange(1600, dtype=np.float32) / 16000.0
        wav = 0.25 * np.sin(2 * np.pi * 440.0 * t)
        for _ in range(2):
            if cancel_event and cancel_event.is_set():
                return
            yield wav


def test_pipeline_gateway_end_to_end_and_no_auto_reset(tmp_path: Path):
    mem_file = tmp_path / "memory.json"
    spk_file = tmp_path / "speakers.json"
    cfg = {
        "server": {"device_token": "tok-p", "allow_anonymous": False},
        "engine": {"type": "pipeline", "max_reply_seconds": 30.0, "reset_every_turns": 2},
        "audio": {
            "device_sample_rate": 16000,
            "codec": "adpcm",
            "frame_ms": 20,
            "turn_silence_ms": 500,
            "default_rx_buf_bytes": 20480,
            "low_watermark_bytes": 2048,
        },
        "pipeline": {
            "max_reply_seconds": 30.0,
            "memory": {"enabled": True, "memory_file": str(mem_file), "max_recent_turns": 16, "summarize_after_turns": 30},
            "tts": {"ref_text": "这是测试参考台词"},
        },
    }
    engine = PipelineEngine(
        cfg,
        base_dir=tmp_path,
        asr=_MockAsr(),
        speaker_id=_MockSpk({"enabled": True, "speakers_file": str(spk_file)}, tmp_path),
        llm=_MockLlm(),
        tts=_MockTts(),
        memory=PersistentMemoryStore(cfg["pipeline"]["memory"], tmp_path),
    )
    app = create_app(config=cfg, engine=engine)

    t = np.arange(6400, dtype=np.float32) / 16000.0
    pcm = (0.3 * np.sin(2 * np.pi * 300.0 * t) * 32767.0).astype(np.int16)

    with TestClient(app) as client:
        assert client.get("/health").json()["engine"] == "pipeline-voxcpm-deepseek"
        assert client.get("/api/speakers").json()["supported"] is True

        with client.websocket_connect("/ws?device_id=c6-p&token=tok-p") as ws:
            assert json.loads(ws.receive_text())["type"] == "session.ready"
            assert json.loads(ws.receive_text())["state"] == "idle"
            ws.send_text(json.dumps({"type": "chat.start"}))
            assert json.loads(ws.receive_text())["state"] == "listening"

            # Run 5 consecutive turns (> reset_every_turns=2) and confirm cloud memory is NOT cleared
            for turn in range(1, 6):
                for i in range(20):
                    chunk = pcm[i * 320 : (i + 1) * 320]
                    pkt = pack_audio_frame(
                        turn_id=turn,
                        seq=i,
                        sample_count=320,
                        payload=encode_ima_adpcm(chunk),
                        downlink=False,
                        adpcm=True,
                        end=(i == 19),
                    )
                    ws.send_bytes(pkt)

                got_audio = 0
                got_end = False
                for _ in range(120):
                    msg = ws.receive()
                    if msg.get("bytes") is not None:
                        f = unpack_audio_frame(msg["bytes"])
                        assert f.flags & FLAG_DOWNLINK
                        assert f.flags & FLAG_ADPCM
                        got_audio += f.sample_count
                        ws.send_text(
                            json.dumps({"type": "playback.credit", "turn_id": f.turn_id, "free_bytes": 20480})
                        )
                    elif msg.get("text") is not None:
                        obj = json.loads(msg["text"])
                        if obj.get("type") == "audio.end":
                            got_end = True
                            break
                assert got_end, f"turn {turn} did not receive audio.end"
                assert got_audio >= 3200, f"turn {turn} received too little audio: {got_audio}"

        mem_info = client.get("/api/memory").json()["memory"]
        assert mem_info["recent_turn_count"] == 5
        assert mem_file.exists()


class _PunctAsr(AsrBackend):
    name = "punct-asr"

    def load(self) -> None:
        return

    def transcribe_pcm16(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> str:
        return "。。。！？"


class _FailIfCalledLlm:
    model = "should-not-be-called"

    async def stream_chat(self, messages, cancel_event=None) -> AsyncIterator[LlmEvent]:
        raise AssertionError("LLM must not be called for punctuation-only ASR")
        yield LlmEvent()

    async def close(self) -> None:
        return


def test_punctuation_only_asr_skipped_without_llm(tmp_path: Path):
    cfg = {
        "pipeline": {
            "max_reply_seconds": 10.0,
            "memory": {"enabled": False, "memory_file": str(tmp_path / "m.json")},
            "tts": {"ref_text": "参考"},
        }
    }
    engine = PipelineEngine(
        cfg,
        base_dir=tmp_path,
        asr=_PunctAsr(),
        speaker_id=_MockSpk({"enabled": False, "speakers_file": str(tmp_path / "s.json")}, tmp_path),
        llm=_FailIfCalledLlm(),
        tts=_MockTts(),
        memory=PersistentMemoryStore(cfg["pipeline"]["memory"], tmp_path),
    )

    async def _run():
        pcm = np.zeros(16000, dtype=np.int16)
        cancel = asyncio.Event()
        chunks = [c async for c in engine.generate_reply(pcm, 1, cancel)]
        await engine.close()
        return chunks

    chunks = asyncio.run(_run())
    assert chunks[-1].done is True
    assert all(c.pcm_float32 is None for c in chunks)
    assert chunks[0].user_transcript == ""

