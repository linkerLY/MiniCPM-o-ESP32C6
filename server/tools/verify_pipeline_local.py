"""Local hardware smoke test for Scheme B (no cloud LLM API key required).

Verifies on real CPU + RTX 5060 Ti:
  1. SenseVoice-Small ONNX ASR on peppa_boring_toy.wav (latency + transcript)
  2. CAM++ ONNX Speaker ID embeddings (self-match vs cross-speaker separation)
  3. VoxCPM-0.5B streaming voice cloning on peppa_boring_toy.wav (TTFA, RTF, VRAM, output WAV)
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
import yaml

SERVER_DIR = Path(__file__).resolve().parent.parent
MINI_ROOT = SERVER_DIR.parent
sys.path.insert(0, str(SERVER_DIR))

from app.engines.pipeline.asr import build_asr_backend
from app.engines.pipeline.speaker_id import FamilySpeakerIdentifier
from app.engines.pipeline.tts import VoxCpmTts


def _load_pcm16(path: Path) -> tuple[np.ndarray, np.ndarray]:
    wav_f32, _ = librosa.load(str(path), sr=16000, mono=True)
    pcm16 = np.clip(wav_f32 * 32767.0, -32768.0, 32767.0).astype(np.int16)
    return wav_f32.astype(np.float32), pcm16


def main() -> int:
    cfg_path = SERVER_DIR / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    pcfg = cfg["pipeline"]

    ref_wav = (SERVER_DIR / pcfg["tts"]["ref_audio_path"]).resolve()
    print(f"=== 1. SenseVoice-Small ONNX ASR ({ref_wav.name}) ===")
    asr = build_asr_backend(pcfg["asr"], SERVER_DIR)
    t0 = time.perf_counter()
    asr.load()
    print(f"ASR load time: {(time.perf_counter() - t0):.2f}s (backend={asr.name})")

    ref_f32, ref_pcm16 = _load_pcm16(ref_wav)
    # Warm once, then measure
    _ = asr.transcribe_pcm16(ref_pcm16)
    t1 = time.perf_counter()
    transcript = asr.transcribe_pcm16(ref_pcm16)
    asr_ms = (time.perf_counter() - t1) * 1000.0
    print(f"ASR latency: {asr_ms:.1f} ms | audio_dur={ref_f32.size / 16000.0:.2f}s")
    print(f"TRANSCRIPT: {transcript}")

    print("\n=== 2. CAM++ ONNX Speaker ID ===")
    spk_cfg = dict(pcfg["speaker_id"])
    spk_cfg["speakers_file"] = str(MINI_ROOT / "logs" / "_verify_speakers_tmp.json")
    spk = FamilySpeakerIdentifier(spk_cfg, SERVER_DIR)
    t2 = time.perf_counter()
    spk.load()
    print(f"Speaker ID load time: {(time.perf_counter() - t2):.2f}s (ready={spk.is_ready})")

    if spk.is_ready:
        peppa_emb = spk.extract_embedding(ref_f32)
        half = ref_f32.size // 2
        e1 = spk.extract_embedding(ref_f32[:half])
        e2 = spk.extract_embedding(ref_f32[half:])
        self_sim = float(np.dot(e1, e2))
        print(f"Peppa split-half cosine similarity (same speaker): {self_sim:.4f}")
        for other_name in ("nezha.wav", "sunwukong.wav", "haimianbaobao.wav"):
            other_path = MINI_ROOT / "assets" / "ref_audio" / other_name
            if other_path.exists():
                other_f32, _ = _load_pcm16(other_path)
                o_emb = spk.extract_embedding(other_f32)
                print(f"Peppa vs {other_name}: cosine={float(np.dot(peppa_emb, o_emb)):.4f}")
        # Clean temp file if created
        tmp_spk = Path(spk_cfg["speakers_file"])
        if tmp_spk.exists():
            tmp_spk.unlink()

    print("\n=== 3. VoxCPM-0.5B Streaming Voice Cloning ===")
    tts = VoxCpmTts(pcfg["tts"], SERVER_DIR)
    t3 = time.perf_counter()
    tts.load(ref_text_override=pcfg["tts"].get("ref_text") or transcript)
    print(f"VoxCPM load+warmup: {(time.perf_counter() - t3):.2f}s | VRAM={tts.vram_used_gb():.2f} GB | sr={tts.sample_rate}")

    test_sentence = "嗨，你好呀！我是小猪佩奇，今天天气真不错，我们一起去跳泥坑吧！"
    t4 = time.perf_counter()
    ttfa_s = None
    chunks = []
    for ch in tts.synthesize_streaming(test_sentence):
        if ttfa_s is None:
            ttfa_s = time.perf_counter() - t4
        chunks.append(ch)
    gen_s = time.perf_counter() - t4
    if not chunks:
        print("[FAIL] VoxCPM returned zero chunks!")
        return 1
    full_wav = np.concatenate(chunks)
    audio_s = full_wav.size / float(tts.sample_rate)
    rtf = gen_s / max(audio_s, 1e-6)
    out_wav = MINI_ROOT / "logs" / "voxcpm_peppa_test.wav"
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_wav), full_wav, tts.sample_rate)
    print(
        f"VoxCPM TTFA={ttfa_s:.3f}s | total_gen={gen_s:.3f}s | audio={audio_s:.2f}s | "
        f"RTF={rtf:.3f} | VRAM={tts.vram_used_gb():.2f} GB | chunks={len(chunks)}"
    )
    print(f"Saved test audio: {out_wav}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
