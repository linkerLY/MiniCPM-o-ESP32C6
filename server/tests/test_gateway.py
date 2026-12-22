"""Unit & integration tests for protocol-v1 gateway using MockEngine."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.audio_codec import decode_ima_adpcm, encode_ima_adpcm, resample_float_to_int16
from app.engines.mock_engine import MockEngine
from app.main import create_app
from app.protocol import (
    FLAG_ADPCM,
    FLAG_DOWNLINK,
    ProtocolError,
    pack_audio_frame,
    unpack_audio_frame,
)


def test_adpcm_roundtrip_snr():
    rate = 16000
    t = np.arange(320, dtype=np.float32) / rate
    orig = (0.5 * np.sin(2 * np.pi * 440.0 * t) * 32767.0).astype(np.int16)
    encoded = encode_ima_adpcm(orig)
    assert len(encoded) == 4 + 160
    decoded = decode_ima_adpcm(encoded, orig.size)
    assert decoded.size == orig.size

    err = orig.astype(np.float64) - decoded.astype(np.float64)
    sig_pow = float(np.mean(orig.astype(np.float64) ** 2))
    noise_pow = float(np.mean(err ** 2))
    snr_db = 10.0 * np.log10(sig_pow / max(noise_pow, 1e-9))
    assert snr_db > 25.0, f"Unexpectedly low ADPCM SNR: {snr_db:.2f} dB"


def test_resample_24k_to_16k():
    t = np.arange(24000, dtype=np.float32) / 24000.0
    wave = 0.5 * np.sin(2 * np.pi * 500.0 * t)
    out = resample_float_to_int16(wave, 24000, 16000)
    assert abs(out.size - 16000) <= 2
    assert out.dtype == np.int16
    assert np.max(np.abs(out)) > 12000


def test_protocol_frame_pack_unpack_and_errors():
    payload = b"\x01\x02\x03\x04"
    pkt = pack_audio_frame(
        turn_id=7, seq=3, sample_count=320, payload=payload, downlink=True, adpcm=True, end=True
    )
    frame = unpack_audio_frame(pkt)
    assert frame.turn_id == 7
    assert frame.seq == 3
    assert frame.sample_count == 320
    assert frame.is_downlink and frame.is_adpcm and frame.is_end
    assert frame.payload == payload

    with pytest.raises(ProtocolError):
        unpack_audio_frame(b"short")
    with pytest.raises(ProtocolError):
        unpack_audio_frame(b"\x00\x00" + pkt[2:])


def test_mock_gateway_loopback_and_barge_in():
    cfg = {
        "server": {"device_token": "test-tok", "allow_anonymous": False},
        "engine": {"type": "mock", "max_reply_seconds": 10.0, "reset_every_turns": 2},
        "audio": {
            "device_sample_rate": 16000,
            "codec": "adpcm",
            "frame_ms": 20,
            "turn_silence_ms": 500,
            "default_rx_buf_bytes": 20480,
            "low_watermark_bytes": 2048,
        },
    }
    engine = MockEngine(mode="echo", chunk_ms=20)
    app = create_app(config=cfg, engine=engine)

    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["engine"] == "mock"

        with client.websocket_connect("/ws?device_id=t1&token=test-tok") as ws:
            ready = json.loads(ws.receive_text())
            assert ready["type"] == "session.ready"
            idle = json.loads(ws.receive_text())
            assert idle["type"] == "state.update" and idle["state"] == "idle"

            ws.send_text(json.dumps({"type": "chat.start"}))
            listening = json.loads(ws.receive_text())
            assert listening["state"] == "listening"

            # Send 400 ms (20 frames) of 440 Hz tone encoded as ADPCM (above 350 ms noise gate)
            t = np.arange(6400, dtype=np.float32) / 16000.0
            pcm = (0.3 * np.sin(2 * np.pi * 440.0 * t) * 32767.0).astype(np.int16)
            for i in range(20):
                chunk = pcm[i * 320 : (i + 1) * 320]
                pkt = pack_audio_frame(
                    turn_id=1,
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
            for _ in range(80):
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
            assert got_end
            assert got_audio >= 2880

            ws.send_text(json.dumps({"type": "chat.stop"}))
            states = []
            for _ in range(5):
                obj = json.loads(ws.receive_text())
                states.append(obj.get("state"))
                if obj.get("state") == "idle":
                    break
            assert "idle" in states
