"""Unit and live smoke tests for web_tools (CPU ASR, clock, Open-Meteo weather, Bing CN search)."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

SERVER_DIR = Path(__file__).resolve().parent.parent
MINI_ROOT = SERVER_DIR.parent
sys.path.insert(0, str(SERVER_DIR))

from app.web_tools import (  # noqa: E402
    CpuAsr,
    classify_intent,
    extract_city,
    fetch_weather,
    format_current_time,
    parse_bing_snippets,
    search_bing_cn,
)


def test_classify_intent():
    assert classify_intent("现在几点啦") == "time"
    assert classify_intent("今天星期几") == "time"
    assert classify_intent("明天北京会下雨吗") == "weather"
    assert classify_intent("今天冷不冷") == "weather"
    assert classify_intent("帮我查一下恐龙为什么灭绝") == "search"
    assert classify_intent("最新新闻是什么") == "search"
    assert classify_intent("给我讲一个小兔子的故事") == "none"
    assert classify_intent("") == "none"


def test_extract_city():
    assert extract_city("上海明天天气怎么样", default_city="北京") == "上海"
    assert extract_city("今天杭州下雨吗", default_city="北京") == "杭州"
    assert extract_city("外面冷不冷", default_city="北京") == "北京"


def test_format_current_time():
    txt = format_current_time()
    assert "年" in txt and "月" in txt and "日" in txt and "星期" in txt and "点" in txt


def test_parse_bing_snippets():
    sample_html = """
    <ol id="b_results">
      <li class="b_algo">
        <h2><a href="https://example.com">太阳系八大行星</a></h2>
        <div class="b_caption"><p>太阳系有<b>八大行星</b>，详情见 https://example.com/info 。</p></div>
      </li>
      <li class="b_algo">
        <h2><a href="https://example.org">天文知识</a></h2>
        <p>水星离太阳最近，海王星最远。</p>
      </li>
    </ol>
    """
    snippets = parse_bing_snippets(sample_html, max_items=3)
    assert len(snippets) == 2
    assert "太阳系八大行星" in snippets[0]
    assert "https://" not in snippets[0]
    assert "<b>" not in snippets[0]


def test_live_weather_beijing():
    summary = asyncio.run(fetch_weather("北京", default_city="北京", default_lat=39.9042, default_lon=116.4074, timeout_s=5.0))
    print("WEATHER:", summary)
    assert "北京" in summary and "°C" in summary


def test_live_bing_search():
    summary = asyncio.run(search_bing_cn("太阳系有几大行星", timeout_s=5.0))
    print("SEARCH:", summary)
    assert len(summary) > 10 and ("行星" in summary or "太阳" in summary)


def test_live_cpu_asr_nezha():
    import pytest

    model_dir = MINI_ROOT / "models" / "faster-whisper-tiny"
    wav_path = MINI_ROOT / "assets" / "ref_audio" / "nezha.wav"
    if not model_dir.exists() or not wav_path.exists():
        pytest.skip("Scheme A faster-whisper-tiny model or nezha.wav not present")
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        pytest.skip("faster-whisper not installed (Scheme B pipeline mode)")

    data, sr = sf.read(str(wav_path), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != 16000:
        import librosa

        data = librosa.resample(data, orig_sr=sr, target_sr=16000)
    pcm16 = np.clip(data * 32767.0, -32768, 32767).astype(np.int16)

    asr = CpuAsr(model_dir)
    asr.load()
    t0 = time.perf_counter()
    text = asr.transcribe_pcm16(pcm16)
    elapsed = time.perf_counter() - t0
    print(f"ASR ({elapsed:.2f}s): {text}")
    assert len(text) > 0
    assert elapsed < 3.0
