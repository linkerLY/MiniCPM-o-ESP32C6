"""M0 Benchmark: MiniCPM-o 4.5 pure-voice INT4 (bitsandbytes NF4) on RTX 5060 Ti 16 GB.

Records:
  - Load time & static/peak VRAM (PyTorch allocator + NVML)
  - Time to first audio chunk (TTFA)
  - Output text & 24 kHz WAV duration / RMS / peak
  - Session reset VRAM recovery
Outputs:
  - logs/m0_output.wav
  - docs/benchmark-m0.md
"""

from __future__ import annotations

import gc
import json
import sys
import time
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
import torch
from transformers import AutoModel, AutoTokenizer, BitsAndBytesConfig

MINI_ROOT = Path(__file__).resolve().parent.parent.parent
MODEL_DIR = MINI_ROOT / "models" / "MiniCPM-o-4_5"
OUT_WAV = MINI_ROOT / "logs" / "m0_output.wav"
REPORT_MD = MINI_ROOT / "docs" / "benchmark-m0.md"

SKIP_MODULES = [
    "vpm",
    "apm",
    "resampler",
    "audio_projection_layer",
    "audio_avg_pooler",
    "tts",
    "lm_head",
]


def nvml_used_gb() -> float:
    try:
        import pynvml

        pynvml.nvmlInit()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        info = pynvml.nvmlDeviceGetMemoryInfo(h)
        return info.used / (1024 ** 3)
    except Exception:
        return -1.0


def run_one_turn(
    model,
    session_id: str,
    user_audio_16k: np.ndarray,
    max_new_tokens: int = 256,
) -> dict:
    in_sr = 16000
    chunk_samples = in_sr
    total = len(user_audio_16k)
    num_chunks = (total + chunk_samples - 1) // chunk_samples

    t_start = time.perf_counter()
    for idx in range(num_chunks):
        s = idx * chunk_samples
        e = min((idx + 1) * chunk_samples, total)
        chunk = user_audio_16k[s:e]
        is_last = idx == num_chunks - 1
        if is_last and len(chunk) < in_sr:
            chunk = np.concatenate([chunk, np.zeros(in_sr - len(chunk), dtype=chunk.dtype)])
        model.streaming_prefill(
            session_id=session_id,
            msgs=[{"role": "user", "content": [chunk]}],
            omni_mode=False,
            is_last_chunk=is_last,
        )

    t_gen_start = time.perf_counter()
    t_first_audio = None
    audios = []
    texts = []
    iter_gen = model.streaming_generate(
        session_id=session_id,
        generate_audio=True,
        use_tts_template=True,
        enable_thinking=False,
        do_sample=True,
        max_new_tokens=max_new_tokens,
        length_penalty=1.1,
    )
    for wav_chunk, text_chunk in iter_gen:
        if t_first_audio is None and wav_chunk is not None:
            t_first_audio = time.perf_counter()
        if wav_chunk is not None:
            audios.append(wav_chunk.detach().float().cpu())
        if text_chunk:
            texts.append(text_chunk)

    t_end = time.perf_counter()
    wav_np = torch.cat(audios, dim=-1).reshape(-1).numpy() if audios else np.zeros(0, dtype=np.float32)
    rms = float(np.sqrt(np.mean(wav_np * wav_np))) if wav_np.size else 0.0
    peak = float(np.max(np.abs(wav_np))) if wav_np.size else 0.0
    return {
        "text": "".join(texts).strip(),
        "wav": wav_np,
        "duration_s": wav_np.size / 24000.0,
        "rms": rms,
        "peak": peak,
        "prefill_s": t_gen_start - t_start,
        "ttfa_s": (t_first_audio - t_gen_start) if t_first_audio else -1.0,
        "total_s": t_end - t_start,
        "torch_peak_gb": torch.cuda.max_memory_allocated() / (1024 ** 3),
        "nvml_used_gb": nvml_used_gb(),
    }


def main() -> None:
    if not MODEL_DIR.exists():
        print(f"ERROR: Model dir not found: {MODEL_DIR}", file=sys.stderr)
        sys.exit(1)

    OUT_WAV.parent.mkdir(parents=True, exist_ok=True)
    REPORT_MD.parent.mkdir(parents=True, exist_ok=True)

    ref_wav = MODEL_DIR / "assets" / "system_ref_audio.wav"
    if not ref_wav.exists():
        ref_wav = MINI_ROOT / "assets" / "ref_audio" / "default_ref.wav"
    user_wav = MODEL_DIR / "assets" / "system_ref_audio_2.wav"
    if not user_wav.exists():
        user_wav = ref_wav

    print(f"Loading MiniCPM-o 4.5 (pure voice, NF4 4-bit) from {MODEL_DIR} ...")
    print(f"NVML used before load: {nvml_used_gb():.2f} GB")

    bnb_cfg = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_compute_dtype=torch.bfloat16,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        llm_int8_skip_modules=SKIP_MODULES,
    )

    t0 = time.perf_counter()
    torch.cuda.reset_peak_memory_stats()
    model = AutoModel.from_pretrained(
        str(MODEL_DIR),
        trust_remote_code=True,
        quantization_config=bnb_cfg,
        device_map={"": 0},
        attn_implementation="sdpa",
        torch_dtype=torch.bfloat16,
        init_vision=False,
        init_audio=True,
        init_tts=True,
    )
    model.eval()
    _ = AutoTokenizer.from_pretrained(str(MODEL_DIR), trust_remote_code=True)
    model.init_tts()
    load_s = time.perf_counter() - t0
    static_alloc_gb = torch.cuda.memory_allocated() / (1024 ** 3)
    static_nvml_gb = nvml_used_gb()
    print(f"Loaded in {load_s:.1f}s | torch_alloc={static_alloc_gb:.2f} GB | nvml_used={static_nvml_gb:.2f} GB")

    ref_audio, _ = librosa.load(str(ref_wav), sr=16000, mono=True)
    user_audio, _ = librosa.load(str(user_wav), sr=16000, mono=True)
    print(f"ref_audio={ref_wav.name} ({len(ref_audio)/16000:.2f}s), user_audio={user_wav.name} ({len(user_audio)/16000:.2f}s)")

    sys_msg = {
        "role": "system",
        "content": [
            "模仿输入音频中的声音特征。",
            ref_audio,
            "你是一个温柔活泼的儿童语音好朋友，请用简洁易懂的中文口语回答，每次2到3句话。",
        ],
    }

    session_id = "bench-m0"
    model.reset_session(reset_token2wav_cache=True)
    model.init_token2wav_cache(prompt_speech_16k=ref_audio)
    model.streaming_prefill(
        session_id=session_id,
        msgs=[sys_msg],
        omni_mode=False,
        is_last_chunk=True,
    )

    turns = []
    for i in range(1, 4):
        print(f"--- Turn {i} ---")
        r = run_one_turn(model, session_id, user_audio, max_new_tokens=200)
        print(
            f"Turn {i}: prefill={r['prefill_s']:.2f}s TTFA={r['ttfa_s']:.2f}s total={r['total_s']:.2f}s "
            f"audio={r['duration_s']:.2f}s rms={r['rms']:.4f} peak={r['peak']:.4f} "
            f"torch_peak={r['torch_peak_gb']:.2f}GB nvml={r['nvml_used_gb']:.2f}GB"
        )
        print(f"  Text: {r['text']}")
        if i == 1 and r["wav"].size > 0:
            sf.write(str(OUT_WAV), r["wav"], 24000, subtype="PCM_16")
            print(f"  Saved {OUT_WAV}")
        turns.append({k: v for k, v in r.items() if k != "wav"})

    # Test session reset VRAM recovery
    model.reset_session(reset_token2wav_cache=True)
    gc.collect()
    torch.cuda.empty_cache()
    after_reset_alloc = torch.cuda.memory_allocated() / (1024 ** 3)
    after_reset_nvml = nvml_used_gb()
    print(f"After reset: torch_alloc={after_reset_alloc:.2f} GB | nvml_used={after_reset_nvml:.2f} GB")

    # Write Markdown benchmark report
    lines = [
        "# MiniCPM-o 4.5 M0 基准测试报告",
        "",
        f"- 测试时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 模型路径：`{MODEL_DIR}`",
        "- 量化方式：`bitsandbytes` NF4 4-bit（`init_vision=False, init_audio=True, init_tts=True`）",
        f"- 免量化模块：`{SKIP_MODULES}`",
        f"- GPU：`{torch.cuda.get_device_name(0)}`（CC `{torch.cuda.get_device_capability(0)}`）",
        f"- PyTorch：`{torch.__version__}`",
        "",
        "## 加载与显存",
        "",
        f"- 加载耗时：**{load_s:.1f} s**",
        f"- 静态显存（PyTorch 分配）：**{static_alloc_gb:.2f} GB**",
        f"- 静态显存（NVML 整卡）：**{static_nvml_gb:.2f} GB**",
        f"- 会话重置后显存（PyTorch 分配 / NVML）：**{after_reset_alloc:.2f} GB / {after_reset_nvml:.2f} GB**",
        "",
        "## 3 轮半双工实时语音测试",
        "",
        "| 轮次 | Prefill (s) | TTFA (s) | 总耗时 (s) | 输出时长 (s) | RMS | Peak | Torch 峰值 (GB) | NVML 整卡 (GB) | 回复文本 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for i, t in enumerate(turns, 1):
        txt = t["text"].replace("|", "/").replace("\n", " ")[:60]
        lines.append(
            f"| {i} | {t['prefill_s']:.2f} | {t['ttfa_s']:.2f} | {t['total_s']:.2f} | "
            f"{t['duration_s']:.2f} | {t['rms']:.4f} | {t['peak']:.4f} | "
            f"{t['torch_peak_gb']:.2f} | {t['nvml_used_gb']:.2f} | {txt} |"
        )
    lines.extend(["", f"首轮输出音频：`{OUT_WAV}`（24 kHz PCM16）"])
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote report: {REPORT_MD}")


if __name__ == "__main__":
    main()
