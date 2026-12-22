"""Zero-VRAM internet context helper: CPU ASR (faster-whisper-tiny), live clock, Open-Meteo weather, Bing CN search."""

from __future__ import annotations

import asyncio
import datetime
import html as html_lib
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus

import httpx
import numpy as np

logger = logging.getLogger(__name__)

WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

TIME_KEYWORDS = (
    "几点", "时间", "几号", "星期几", "周几", "哪天", "今天是几",
)
WEATHER_KEYWORDS = (
    "天气", "下雨", "下雪", "温度", "几度", "冷不冷", "热不热",
    "晴天", "阴天", "刮风", "气温",
)
SEARCH_KEYWORDS = (
    "新闻", "最新", "热搜", "多少钱", "股价", "比分", "赢了",
    "是谁", "是什么", "为什么", "怎么", "哪里", "多大", "多高", "多远",
    "查一下", "搜一下", "帮我查", "联网", "百度", "今年", "昨天", "明天",
)

COMMON_CITIES = (
    "北京", "上海", "广州", "深圳", "杭州", "南京", "成都", "武汉",
    "西安", "重庆", "苏州", "天津", "长沙", "郑州", "青岛", "厦门",
    "哈尔滨", "沈阳", "济南", "福州", "合肥", "昆明", "宁波", "无锡",
    "大连", "东莞", "佛山", "珠海", "石家庄", "太原", "长春", "南昌",
    "南宁", "贵阳", "海口", "兰州", "银川", "西宁", "乌鲁木齐", "拉萨",
)

WMO_WEATHER_ZH = {
    0: "晴朗",
    1: "大部晴朗",
    2: "多云",
    3: "阴天",
    45: "有雾",
    48: "雾凇",
    51: "毛毛雨",
    53: "小雨",
    55: "较强毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "强阵雨",
    82: "暴雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷阵雨伴冰雹",
}

_CITY_REGEX = re.compile(
    r"([\u4e00-\u9fff]{2,4}?)(?:市)?(?:今天|明天|现在|最近)?(?:的)?(?:天气|下雨|下雪|温度|几度|气温)"
)
_ALGO_BLOCK_RE = re.compile(r'<li[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>(.*?)</li>', re.S | re.I)
_H2_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.S | re.I)
_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S | re.I)
_CAPTION_RE = re.compile(r'<div[^>]*class="[^"]*\bb_caption\b[^"]*"[^>]*>(.*?)</div>', re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"https?://\S+")
_WS_RE = re.compile(r"\s+")

_WEATHER_CACHE: dict[str, tuple[float, str]] = {}
_WEATHER_CACHE_TTL_S = 900.0  # 15 minutes


def format_current_date(now: Optional[datetime.datetime] = None) -> str:
    dt = now or datetime.datetime.now()
    return f"{dt.year}年{dt.month}月{dt.day}日 {WEEKDAYS_ZH[dt.weekday()]}"


def format_current_time(now: Optional[datetime.datetime] = None) -> str:
    dt = now or datetime.datetime.now()
    return f"{dt.year}年{dt.month}月{dt.day}日 {WEEKDAYS_ZH[dt.weekday()]} {dt.hour:02d}点{dt.minute:02d}分"


def classify_intent(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return "none"
    if any(k in cleaned for k in TIME_KEYWORDS):
        return "time"
    if any(k in cleaned for k in WEATHER_KEYWORDS):
        return "weather"
    if any(k in cleaned for k in SEARCH_KEYWORDS):
        return "search"
    return "none"


def extract_city(text: str, default_city: str = "北京") -> str:
    cleaned = (text or "").strip()
    for city in COMMON_CITIES:
        if city in cleaned:
            return city
    m = _CITY_REGEX.search(cleaned)
    if m:
        candidate = m.group(1)
        for prefix in ("请问", "今天", "明天", "现在", "查一下", "看看", "帮我", "一下"):
            if candidate.startswith(prefix):
                candidate = candidate[len(prefix) :]
        for bad in ("今天", "明天", "现在", "外面", "这里", "那里", "请问", "会不", "怎么", "什么"):
            if candidate == bad:
                candidate = ""
                break
        if len(candidate) >= 2:
            return candidate
    return default_city


def _strip_html(raw: str) -> str:
    text = _TAG_RE.sub(" ", raw or "")
    text = html_lib.unescape(text)
    text = _URL_RE.sub("", text)
    return _WS_RE.sub(" ", text).strip()


def parse_bing_snippets(page_html: str, max_items: int = 3) -> list[str]:
    results: list[str] = []
    for block in _ALGO_BLOCK_RE.findall(page_html or ""):
        title = ""
        snippet = ""
        hm = _H2_RE.search(block)
        if hm:
            title = _strip_html(hm.group(1))
        pm = _P_RE.search(block)
        if pm:
            snippet = _strip_html(pm.group(1))
        else:
            cm = _CAPTION_RE.search(block)
            if cm:
                snippet = _strip_html(cm.group(1))
        # Trim Bing leading date artifacts / boilerplate slightly
        parts = [p for p in (title, snippet) if p]
        if not parts:
            continue
        item = "：".join(parts) if len(parts) == 2 else parts[0]
        if item and item not in results:
            results.append(item)
        if len(results) >= max_items:
            break
    return results


async def fetch_weather(
    city: str,
    default_city: str = "北京",
    default_lat: float = 39.9042,
    default_lon: float = 116.4074,
    timeout_s: float = 3.5,
) -> str:
    target = (city or default_city).strip() or default_city
    now_mono = time.monotonic()
    cached = _WEATHER_CACHE.get(target)
    if cached and (now_mono - cached[0]) < _WEATHER_CACHE_TTL_S:
        return cached[1]

    headers = {"User-Agent": "Mozilla/5.0 (compatible; MiniCPMo-VoiceBuddy/1.0)"}
    async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=True, headers=headers) as client:
        lat, lon, resolved_name = default_lat, default_lon, default_city
        if target != default_city:
            geo_url = (
                "https://geocoding-api.open-meteo.com/v1/search"
                f"?name={quote_plus(target)}&count=1&language=zh&format=json"
            )
            geo_resp = await client.get(geo_url)
            geo_resp.raise_for_status()
            geo_data = geo_resp.json()
            hits = geo_data.get("results") or []
            if hits:
                lat = float(hits[0]["latitude"])
                lon = float(hits[0]["longitude"])
                resolved_name = str(hits[0].get("name") or target)
            else:
                resolved_name = default_city

        wx_url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat:.4f}&longitude={lon:.4f}"
            "&current=temperature_2m,weather_code"
            "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            "&timezone=auto&forecast_days=2"
        )
        wx_resp = await client.get(wx_url)
        wx_resp.raise_for_status()
        data = wx_resp.json()

    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    cur_temp = cur.get("temperature_2m")
    cur_code = int(cur.get("weather_code", 0))
    desc = WMO_WEATHER_ZH.get(cur_code, "晴间多云")

    tmax_list = daily.get("temperature_2m_max") or []
    tmin_list = daily.get("temperature_2m_min") or []
    pop_list = daily.get("precipitation_probability_max") or []

    parts = [f"{resolved_name}当前{desc}"]
    if cur_temp is not None:
        parts.append(f"气温{round(float(cur_temp))}°C")
    if tmin_list and tmax_list:
        parts.append(f"今日{round(float(tmin_list[0]))}到{round(float(tmax_list[0]))}°C")
    if pop_list and pop_list[0] is not None:
        parts.append(f"降水概率{int(pop_list[0])}%")
    if len(tmin_list) >= 2 and len(tmax_list) >= 2:
        parts.append(f"明天{round(float(tmin_list[1]))}到{round(float(tmax_list[1]))}°C")

    summary = "，".join(parts)
    _WEATHER_CACHE[target] = (now_mono, summary)
    return summary


async def search_bing_cn(query: str, timeout_s: float = 3.5, max_chars: int = 320) -> str:
    q = (query or "").strip()
    if not q:
        return ""
    url = f"https://cn.bing.com/search?q={quote_plus(q)}&setlang=zh-Hans"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=True, headers=headers) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        snippets = parse_bing_snippets(resp.text, max_items=3)

    if not snippets:
        return ""
    joined = "；".join(snippets)
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip("；，、 ") + "…"
    return joined


class CpuAsr:
    """Lightweight CPU-only ASR (0 GPU VRAM) using faster-whisper-tiny INT8."""

    def __init__(self, model_dir: Path, cpu_threads: int = 6) -> None:
        self.model_dir = Path(model_dir)
        self.cpu_threads = cpu_threads
        self._model = None

    def load(self) -> None:
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            str(self.model_dir),
            device="cpu",
            compute_type="int8",
            cpu_threads=self.cpu_threads,
        )

    def transcribe_pcm16(self, pcm16_16k: np.ndarray) -> str:
        if self._model is None or pcm16_16k is None or pcm16_16k.size == 0:
            return ""
        audio_f32 = pcm16_16k.astype(np.float32) / 32768.0
        segments, _ = self._model.transcribe(
            audio_f32,
            beam_size=1,
            language="zh",
            vad_filter=False,
        )
        return "".join(seg.text for seg in segments).strip()


class WebContextHelper:
    """Transcribes speech on CPU and fetches live time/weather/web snippets on demand."""

    def __init__(self, web_cfg: dict, base_dir: Path) -> None:
        self.cfg = web_cfg or {}
        self.base_dir = Path(base_dir)
        self.enabled = bool(self.cfg.get("enabled", False))
        self.asr_model_dir = (self.base_dir / str(self.cfg.get("asr_model_dir", "../models/faster-whisper-tiny"))).resolve()
        self.default_city = str(self.cfg.get("default_city", "北京"))
        self.default_lat = float(self.cfg.get("default_lat", 39.9042))
        self.default_lon = float(self.cfg.get("default_lon", 116.4074))
        self.timeout_s = float(self.cfg.get("timeout_seconds", 3.5))

        self._asr: Optional[CpuAsr] = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cpu-asr")

    async def load(self) -> None:
        if not self.enabled:
            logger.info("WebContextHelper disabled by config")
            return
        if not self.asr_model_dir.exists():
            logger.warning("CPU ASR model dir missing (%s); web search degraded", self.asr_model_dir)
            return
        asr = CpuAsr(self.asr_model_dir)
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._executor, asr.load)
            self._asr = asr
            logger.info("CPU ASR ready (0 VRAM): %s", self.asr_model_dir)
        except Exception as exc:
            logger.warning("Failed to load CPU ASR (%s); continuing offline-only", exc)
            self._asr = None

    async def build_context(self, pcm16_16k: np.ndarray) -> tuple[str, str]:
        if not self.enabled or self._asr is None or pcm16_16k is None or pcm16_16k.size < 3200:
            return "", ""

        loop = asyncio.get_running_loop()
        try:
            transcript = await asyncio.wait_for(
                loop.run_in_executor(self._executor, self._asr.transcribe_pcm16, pcm16_16k),
                timeout=3.0,
            )
        except Exception as exc:
            logger.debug("CPU ASR skipped/error: %s", exc)
            return "", ""

        intent = classify_intent(transcript)
        if intent == "none":
            return transcript, ""

        try:
            if intent == "time":
                return transcript, f"当前本地时间：{format_current_time()}"
            if intent == "weather":
                city = extract_city(transcript, self.default_city)
                wx = await fetch_weather(
                    city=city,
                    default_city=self.default_city,
                    default_lat=self.default_lat,
                    default_lon=self.default_lon,
                    timeout_s=self.timeout_s,
                )
                return transcript, f"当前时间：{format_current_time()}；天气：{wx}"
            if intent == "search":
                snippets = await search_bing_cn(transcript, timeout_s=self.timeout_s)
                if snippets:
                    return transcript, f"今天是{format_current_date()}；搜索结果：{snippets}"
                return transcript, f"今天是{format_current_date()}"
        except Exception as exc:
            logger.warning("Web context fetch failed (intent=%s, query=%s): %s", intent, transcript, exc)
            return transcript, ""

        return transcript, ""

    async def close(self) -> None:
        self._executor.shutdown(wait=False)
