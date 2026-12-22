"""OpenAI-compatible SSE streaming LLM client (DeepSeek V4.1 Flash) with Tool Calling."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

import httpx

from ...web_tools import fetch_weather, format_current_time, search_bing_cn

logger = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)

DEFAULT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": "获取当前实时本地日期、星期和时间（几点几分）。当用户问现在几点、今天几号、星期几时调用。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询指定城市今天的实时天气、气温、降水概率和明天预报。",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "中文城市名称，如 北京、上海、深圳；未指明则留空使用默认城市。",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索最新资讯、百科知识、新闻或需要实时核实的问题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "精炼的中文搜索关键词。",
                    }
                },
                "required": ["query"],
            },
        },
    },
]


@dataclass
class LlmEvent:
    text_delta: str = ""
    web_context: str = ""


def _build_chat_url(base_url: str) -> str:
    clean = (base_url or "https://api.deepseek.com/v1").rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


class OpenAICompatibleLlm:
    """Async streaming OpenAI-compatible chat completions client with tool calling."""

    def __init__(self, llm_cfg: dict, web_cfg: Optional[dict] = None) -> None:
        self.base_url = str(llm_cfg.get("base_url", "https://api.deepseek.com/v1"))
        self.chat_url = _build_chat_url(self.base_url)
        self.model = str(llm_cfg.get("model", "deepseek-flash"))
        self._explicit_api_key = str(llm_cfg.get("api_key", "") or "").strip()
        self.api_key_env = str(llm_cfg.get("api_key_env", "DEEPSEEK_API_KEY"))
        self.temperature = float(llm_cfg.get("temperature", 0.7))
        self.max_tokens = int(llm_cfg.get("max_tokens", 512))
        self.timeout_s = float(llm_cfg.get("timeout_seconds", 30.0))
        self.enable_tools = bool(llm_cfg.get("enable_tools", True))
        self.max_tool_rounds = max(0, int(llm_cfg.get("max_tool_rounds", 2)))
        self.extra_body = dict(llm_cfg.get("extra_body") or {})

        wcfg = web_cfg or {}
        self.default_city = str(wcfg.get("default_city", "北京"))
        self.default_lat = float(wcfg.get("default_lat", 39.9042))
        self.default_lon = float(wcfg.get("default_lon", 116.4074))
        self.web_timeout_s = float(wcfg.get("timeout_seconds", 3.5))

        self._client: Optional[httpx.AsyncClient] = None

    def resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key
        return os.environ.get(self.api_key_env, "").strip()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_s, connect=10.0),
                follow_redirects=True,
            )
        return self._client

    def _headers(self) -> dict[str, str]:
        api_key = self.resolve_api_key()
        if not api_key:
            raise RuntimeError(
                f"LLM API key missing. Set {self.api_key_env} env var or pipeline.llm.api_key in server/config.local.yaml"
            )
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

    async def execute_tool(self, name: str, raw_args: str) -> tuple[str, str]:
        """Run one tool call; returns (tool_output_for_llm, short_log_summary)."""
        try:
            args = json.loads(raw_args) if raw_args else {}
            if not isinstance(args, dict):
                args = {}
        except json.JSONDecodeError:
            args = {}

        try:
            if name == "get_current_time":
                now_str = format_current_time()
                return f"当前本地时间：{now_str}", f"时间: {now_str}"
            if name == "get_weather":
                city = str(args.get("city") or self.default_city).strip() or self.default_city
                wx = await fetch_weather(
                    city=city,
                    default_city=self.default_city,
                    default_lat=self.default_lat,
                    default_lon=self.default_lon,
                    timeout_s=self.web_timeout_s,
                )
                return wx, f"天气({city}): {wx}"
            if name == "web_search":
                query = str(args.get("query") or "").strip()
                if not query:
                    return "搜索关键词为空。", ""
                snippets = await search_bing_cn(query, timeout_s=self.web_timeout_s)
                if snippets:
                    return f"搜索“{query}”结果：{snippets}", f"搜索({query}): {snippets}"
                return f"没有找到关于“{query}”的明确搜索结果。", f"搜索({query}): 无结果"
            return f"未知工具：{name}", ""
        except Exception as exc:
            logger.warning("Tool %s failed: %s", name, exc)
            return f"工具 {name} 暂时不可用（{exc}）。", f"{name} 失败: {exc}"

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        cancel_event: Optional[asyncio.Event] = None,
    ) -> AsyncIterator[LlmEvent]:
        """Stream assistant text deltas, transparently executing OpenAI tool calls."""
        client = self._ensure_client()
        conv = [dict(m) for m in messages]
        headers = self._headers()

        for round_idx in range(self.max_tool_rounds + 1):
            if cancel_event and cancel_event.is_set():
                return

            payload: dict[str, Any] = {
                "model": self.model,
                "messages": conv,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "stream": True,
            }
            if self.extra_body:
                payload.update(self.extra_body)
            if self.enable_tools and round_idx < self.max_tool_rounds:
                payload["tools"] = DEFAULT_TOOLS
                payload["tool_choice"] = "auto"

            tool_calls_acc: dict[int, dict[str, str]] = {}
            text_acc: list[str] = []

            async with client.stream("POST", self.chat_url, headers=headers, json=payload) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace")
                    raise RuntimeError(f"LLM HTTP {resp.status_code}: {body[:300]}")

                async for line in resp.aiter_lines():
                    if cancel_event and cancel_event.is_set():
                        return
                    if not line:
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    content_delta = delta.get("content")
                    if content_delta:
                        text_acc.append(content_delta)
                        yield LlmEvent(text_delta=content_delta)

                    tc_list = delta.get("tool_calls") or []
                    for tc in tc_list:
                        idx = int(tc.get("index", 0))
                        slot = tool_calls_acc.setdefault(
                            idx, {"id": "", "name": "", "arguments": ""}
                        )
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])

            if not tool_calls_acc or round_idx >= self.max_tool_rounds:
                return

            # Append assistant tool-call turn and execute each tool call
            ordered_calls = [tool_calls_acc[k] for k in sorted(tool_calls_acc.keys())]
            conv.append(
                {
                    "role": "assistant",
                    "content": "".join(text_acc) or None,
                    "tool_calls": [
                        {
                            "id": tc["id"] or f"call_{i}",
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": tc["arguments"]},
                        }
                        for i, tc in enumerate(ordered_calls)
                    ],
                }
            )
            log_parts: list[str] = []
            for i, tc in enumerate(ordered_calls):
                if cancel_event and cancel_event.is_set():
                    return
                tool_out, summary = await self.execute_tool(tc["name"], tc["arguments"])
                if summary:
                    log_parts.append(summary)
                conv.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"] or f"call_{i}",
                        "content": tool_out,
                    }
                )
            if log_parts:
                yield LlmEvent(web_context="；".join(log_parts))

    async def complete_json(
        self,
        messages: list[dict[str, Any]],
        timeout_s: float = 20.0,
    ) -> Optional[dict]:
        """Non-streaming helper for background memory summarization/fact extraction."""
        try:
            headers = self._headers()
            headers["Accept"] = "application/json"
            client = self._ensure_client()
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": 0.2,
                "max_tokens": 600,
                "stream": False,
            }
            resp = await client.post(
                self.chat_url, headers=headers, json=payload, timeout=timeout_s
            )
            if resp.status_code >= 400:
                logger.warning("complete_json HTTP %d: %s", resp.status_code, resp.text[:200])
                return None
            data = resp.json()
            content = (
                ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            ).strip()
            if not content:
                return None
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                m = _JSON_BLOCK_RE.search(content)
                if m:
                    return json.loads(m.group(0))
                return None
        except Exception as exc:
            logger.warning("complete_json failed: %s", exc)
            return None

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
