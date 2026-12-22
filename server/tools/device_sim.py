"""PC simulator acting as ESP32-C6 client over protocol-v1 WebSocket."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.audio_codec import decode_ima_adpcm, encode_ima_adpcm, resample_float_to_int16
from app.protocol import FLAG_ADPCM, pack_audio_frame, unpack_audio_frame


def make_test_tone(duration_s: float = 1.0, rate: int = 16000) -> np.ndarray:
    t = np.arange(int(duration_s * rate), dtype=np.float32) / rate
    wave = 0.25 * np.sin(2.0 * np.pi * 440.0 * t)
    return (wave * 32767.0).astype(np.int16)


async def run_sim(url: str, wav_path: str | None, out_path: str | None, codec: str, barge_in_after: float) -> None:
    if wav_path:
        data, sr = sf.read(wav_path, dtype="float32", always_2d=False)
        if data.ndim > 1:
            data = data.mean(axis=1)
        pcm = resample_float_to_int16(data, sr, 16000)
    else:
        pcm = make_test_tone(1.0, 16000)

    use_adpcm = codec == "adpcm"
    frame_samples = 320
    rx_pcm: list[np.ndarray] = []

    async with websockets.connect(url, max_size=None) as ws:
        ready = json.loads(await ws.recv())
        print("RECV:", ready)
        state_idle = json.loads(await ws.recv())
        print("RECV:", state_idle)

        await ws.send(
            json.dumps(
                {
                    "type": "session.hello",
                    "device_id": "sim-pc",
                    "sample_rate": 16000,
                    "codec": codec,
                    "rx_buf_bytes": 20480,
                }
            )
        )
        await ws.send(json.dumps({"type": "chat.start"}))

        t_send_done = 0.0
        t_first_audio = 0.0
        seq = 0
        turn_id = 1
        for offset in range(0, pcm.size, frame_samples):
            chunk = pcm[offset : offset + frame_samples]
            is_end = offset + frame_samples >= pcm.size
            payload = encode_ima_adpcm(chunk) if use_adpcm else chunk.astype("<i2").tobytes()
            pkt = pack_audio_frame(
                turn_id=turn_id,
                seq=seq,
                sample_count=int(chunk.size),
                payload=payload,
                downlink=False,
                adpcm=use_adpcm,
                end=is_end,
            )
            await ws.send(pkt)
            seq += 1
            await asyncio.sleep(0.01)

        t_send_done = time.perf_counter()
        print(f"Sent {seq} frames ({pcm.size} samples) as {codec}")

        barge_sent = False
        while True:
            msg = await asyncio.wait_for(ws.recv(), timeout=30.0)
            if isinstance(msg, bytes):
                frame = unpack_audio_frame(msg)
                if t_first_audio == 0.0:
                    t_first_audio = time.perf_counter()
                    print(f"First reply audio in {(t_first_audio - t_send_done)*1000:.1f} ms")
                if frame.payload:
                    if frame.flags & FLAG_ADPCM:
                        rx_pcm.append(decode_ima_adpcm(frame.payload, frame.sample_count))
                    else:
                        rx_pcm.append(np.frombuffer(frame.payload, dtype="<i2").copy())
                await ws.send(
                    json.dumps(
                        {
                            "type": "playback.credit",
                            "turn_id": frame.turn_id,
                            "free_bytes": 20480,
                            "played_ms": 0,
                        }
                    )
                )
                if barge_in_after > 0 and not barge_sent and (time.perf_counter() - t_first_audio) >= barge_in_after:
                    print(f"Sending barge_in for turn {frame.turn_id}")
                    await ws.send(json.dumps({"type": "barge_in", "turn_id": frame.turn_id}))
                    barge_sent = True
                    break
            else:
                obj = json.loads(msg)
                print("RECV:", obj)
                if obj.get("type") == "audio.end":
                    break
                if obj.get("type") == "error":
                    break

        await ws.send(json.dumps({"type": "chat.stop"}))

    if rx_pcm:
        full = np.concatenate(rx_pcm)
        print(f"Received {full.size} samples ({full.size / 16000:.2f} s)")
        if out_path:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            sf.write(out_path, full, 16000, subtype="PCM_16")
            print(f"Saved reply audio to {out_path}")
    else:
        print("No reply audio received")


def main() -> None:
    parser = argparse.ArgumentParser(description="ESP32-C6 protocol-v1 simulator")
    parser.add_argument("--url", default="ws://127.0.0.1:8765/ws?device_id=sim-pc&token=change-me-c6-home")
    parser.add_argument("--wav", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--codec", choices=["adpcm", "pcm16"], default="adpcm")
    parser.add_argument("--barge-in-after", type=float, default=0.0)
    args = parser.parse_args()
    asyncio.run(run_sim(args.url, args.wav, args.out, args.codec, args.barge_in_after))


if __name__ == "__main__":
    main()
