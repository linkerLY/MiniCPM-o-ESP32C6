"""Streaming Chinese/bilingual sentence splitter and TTS text sanitizer."""

from __future__ import annotations

import re

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_STAGE_PAREN_RE = re.compile(r"（[^）]{0,40}）|\([^)]{0,40}\)|\[[^\]]{0,40}\]|【[^】]{0,40}】")
_MD_SYMBOL_RE = re.compile(r"[`*_~#<>|]+")
_BULLET_LINE_RE = re.compile(r"(?m)^\s*(?:[-*+•]|\d+[.)、])\s+")
_WS_RE = re.compile(r"\s+")
# Keep CJK, ASCII letters/digits, common punctuation, and decimal points.
_NON_SPEECH_RE = re.compile(
    r"[^\u4e00-\u9fff\u3400-\u4dbfa-zA-Z0-9\s，。！？；：、,.!?;:'\"“”‘’—…\-～~%°]+"
)
_REPEAT_PUNCT_RE = re.compile(r"([，。！？；：、,.!?;:])\1+")

_STRONG_BREAK = set("。！？!?；;\n")
_SOFT_BREAK = set("，,、：:")


def clean_for_tts(text: str) -> str:
    """Remove URLs, Markdown, stage directions, emojis, and non-speech symbols."""
    if not text:
        return ""
    s = _URL_RE.sub("", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _STAGE_PAREN_RE.sub("", s)
    s = _BULLET_LINE_RE.sub("", s)
    s = _MD_SYMBOL_RE.sub("", s)
    s = _NON_SPEECH_RE.sub("", s)
    s = _REPEAT_PUNCT_RE.sub(r"\1", s)
    s = _WS_RE.sub(" ", s).strip()
    # Strip stray leading punctuation
    s = s.lstrip("，,。！？!?；;：:、 ")
    return s


def _is_decimal_dot(buf: str, idx: int) -> bool:
    if buf[idx] != ".":
        return False
    prev_is_digit = idx > 0 and buf[idx - 1].isdigit()
    next_is_digit = idx + 1 < len(buf) and buf[idx + 1].isdigit()
    return prev_is_digit and next_is_digit


def _is_speakable(text: str) -> bool:
    return any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in text)


class StreamingSentenceSplitter:
    """Splits streamed LLM deltas into TTS-ready sentences.

    The first sentence splits eagerly on soft or strong punctuation once it has
    at least ``first_sentence_min_chars`` cleaned characters to minimize TTFA.
    Subsequent sentences split on strong punctuation, falling back to soft
    punctuation when the buffer exceeds ``sentence_max_chars``.
    """

    def __init__(
        self,
        first_sentence_min_chars: int = 6,
        sentence_max_chars: int = 60,
    ) -> None:
        self.first_sentence_min_chars = max(2, int(first_sentence_min_chars))
        self.sentence_max_chars = max(12, int(sentence_max_chars))
        self._buf = ""
        self._emitted_first = False

    def reset(self) -> None:
        self._buf = ""
        self._emitted_first = False

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        out: list[str] = []

        while True:
            split_idx = self._find_split_index()
            if split_idx < 0:
                break
            raw = self._buf[: split_idx + 1]
            self._buf = self._buf[split_idx + 1 :]
            cleaned = clean_for_tts(raw)
            if _is_speakable(cleaned):
                out.append(cleaned)
                self._emitted_first = True

        return out

    def flush(self) -> list[str]:
        raw = self._buf
        self._buf = ""
        cleaned = clean_for_tts(raw)
        if _is_speakable(cleaned):
            self._emitted_first = True
            return [cleaned]
        return []

    def _find_split_index(self) -> int:
        buf = self._buf
        n = len(buf)
        if n == 0:
            return -1

        min_chars = self.first_sentence_min_chars if not self._emitted_first else 4

        # 1. Eager split for first sentence on any strong or soft punctuation
        if not self._emitted_first:
            for i, ch in enumerate(buf):
                if ch in _STRONG_BREAK or ch in _SOFT_BREAK:
                    if len(clean_for_tts(buf[: i + 1])) >= min_chars:
                        return i
                elif ch == "." and not _is_decimal_dot(buf, i):
                    if i + 1 < n and buf[i + 1].isspace() and len(clean_for_tts(buf[: i + 1])) >= min_chars:
                        return i
            if n >= self.sentence_max_chars:
                return n - 1
            return -1

        # 2. Subsequent sentences: prefer strong punctuation
        for i, ch in enumerate(buf):
            if ch in _STRONG_BREAK:
                if len(clean_for_tts(buf[: i + 1])) >= min_chars:
                    return i
            elif ch == "." and not _is_decimal_dot(buf, i):
                if i + 1 < n and buf[i + 1].isspace() and len(clean_for_tts(buf[: i + 1])) >= min_chars:
                    return i

        # 3. Fallback: if buffer grew long, cut at the last soft punctuation
        if n >= self.sentence_max_chars:
            for i in range(n - 1, -1, -1):
                if buf[i] in _SOFT_BREAK and len(clean_for_tts(buf[: i + 1])) >= min_chars:
                    return i
            return n - 1

        return -1
