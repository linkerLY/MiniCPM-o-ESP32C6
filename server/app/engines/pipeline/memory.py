"""Atomic local JSON persistent long-term memory for family conversations."""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .llm import OpenAICompatibleLlm
    from .speaker_id import SpeakerMatch

logger = logging.getLogger(__name__)


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _dedup_append(target: list[str], new_items: list[str], max_items: int) -> bool:
    changed = False
    existing_norm = {s.strip().lower() for s in target}
    for raw in new_items:
        item = str(raw or "").strip()
        if not item:
            continue
        norm = item.lower()
        if norm in existing_norm:
            continue
        target.append(item)
        existing_norm.add(norm)
        changed = True
    if len(target) > max_items:
        del target[:-max_items]
        changed = True
    return changed


def _empty_state() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": "",
        "family_facts": [],
        "speaker_profiles": {},
        "session_summaries": [],
        "recent_turns": [],
    }


class PersistentMemoryStore:
    """Stores per-speaker profiles, family facts, summaries, and recent turns on disk."""

    def __init__(self, mem_cfg: dict, base_dir: Path) -> None:
        self.enabled = bool(mem_cfg.get("enabled", True))
        self.memory_file = (
            Path(base_dir) / str(mem_cfg.get("memory_file", "../data/memory.json"))
        ).resolve()
        self.max_recent_turns = max(4, int(mem_cfg.get("max_recent_turns", 16)))
        self.summarize_after_turns = max(
            self.max_recent_turns + 2,
            int(mem_cfg.get("summarize_after_turns", 20)),
        )
        self.auto_extract_facts = bool(mem_cfg.get("auto_extract_facts", True))
        self.max_family_facts = max(5, int(mem_cfg.get("max_family_facts", 30)))
        self.max_speaker_facts = max(3, int(mem_cfg.get("max_speaker_facts", 15)))
        self.max_summaries = max(2, int(mem_cfg.get("max_summaries", 12)))

        self._lock = threading.Lock()
        self._state: dict[str, Any] = _empty_state()
        self.load()

    def load(self) -> None:
        with self._lock:
            if not self.memory_file.exists():
                self._state = _empty_state()
                return
            try:
                with open(self.memory_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    state = _empty_state()
                    state.update(loaded)
                    if not isinstance(state.get("family_facts"), list):
                        state["family_facts"] = []
                    if not isinstance(state.get("speaker_profiles"), dict):
                        state["speaker_profiles"] = {}
                    if not isinstance(state.get("session_summaries"), list):
                        state["session_summaries"] = []
                    if not isinstance(state.get("recent_turns"), list):
                        state["recent_turns"] = []
                    self._state = state
                    logger.info(
                        "Loaded persistent memory: %s (facts=%d, speakers=%d, summaries=%d, recent=%d)",
                        self.memory_file,
                        len(self._state["family_facts"]),
                        len(self._state["speaker_profiles"]),
                        len(self._state["session_summaries"]),
                        len(self._state["recent_turns"]),
                    )
            except Exception as exc:
                logger.warning("Failed to load memory file %s: %s", self.memory_file, exc)
                self._state = _empty_state()

    def _save_locked(self) -> None:
        if not self.enabled:
            return
        self._state["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        _atomic_write_json(self.memory_file, self._state)

    def sync_speaker_metadata(self, profiles: list[dict]) -> None:
        """Mirror enrolled speaker metadata (name/role/age/notes) into memory profiles."""
        if not self.enabled:
            return
        changed = False
        with self._lock:
            sp_map = self._state["speaker_profiles"]
            for p in profiles:
                sid = str(p.get("speaker_id", "")).strip()
                if not sid:
                    continue
                entry = sp_map.get(sid)
                if not isinstance(entry, dict):
                    entry = {
                        "speaker_id": sid,
                        "name": p.get("name", sid),
                        "role": p.get("role", ""),
                        "age": p.get("age", ""),
                        "notes": p.get("notes", ""),
                        "facts": [],
                    }
                    sp_map[sid] = entry
                    changed = True
                else:
                    for k in ("name", "role", "age", "notes"):
                        val = p.get(k, "")
                        if entry.get(k) != val:
                            entry[k] = val
                            changed = True
                    if not isinstance(entry.get("facts"), list):
                        entry["facts"] = []
                        changed = True
            if changed:
                self._save_locked()

    def build_memory_prompt(self, current_speaker: Optional["SpeakerMatch"] = None) -> str:
        """Render concise long-term memory + current speaker identity for system prompt."""
        with self._lock:
            lines: list[str] = []

            if current_speaker and current_speaker.speaker_id != "unknown":
                desc_parts = [f"姓名：{current_speaker.name}"]
                if current_speaker.role:
                    desc_parts.append(f"身份：{current_speaker.role}")
                if current_speaker.age:
                    desc_parts.append(f"年龄：{current_speaker.age}")
                if current_speaker.notes:
                    desc_parts.append(f"备注：{current_speaker.notes}")
                lines.append("【当前说话人（声纹已识别）】" + "，".join(desc_parts))
            else:
                lines.append("【当前说话人】暂未匹配到已登记的家人声纹（可能是新朋友或声纹未录入）。")

            if self.enabled:
                family_facts = self._state.get("family_facts") or []
                if family_facts:
                    lines.append("【家庭共同记忆】" + "；".join(family_facts[-15:]))

                sp_map = self._state.get("speaker_profiles") or {}
                if sp_map:
                    sp_lines: list[str] = []
                    for sid, info in sp_map.items():
                        if not isinstance(info, dict):
                            continue
                        name = str(info.get("name") or sid)
                        role = str(info.get("role") or "")
                        facts = info.get("facts") or []
                        meta = f"{name}（{role}）" if role else name
                        if facts:
                            sp_lines.append(f"- {meta}：{'；'.join(facts[-8:])}")
                        elif info.get("notes"):
                            sp_lines.append(f"- {meta}：{info['notes']}")
                    if sp_lines:
                        lines.append("【家人档案与偏好】\n" + "\n".join(sp_lines))

                summaries = self._state.get("session_summaries") or []
                if summaries:
                    recent_sums = [
                        f"[{s.get('ts', '')[:10]}] {s.get('summary', '')}"
                        for s in summaries[-5:]
                        if s.get("summary")
                    ]
                    if recent_sums:
                        lines.append("【往期对话摘要】\n" + "\n".join(recent_sums))

            return "\n".join(lines).strip()

    def get_recent_messages(self) -> list[dict[str, str]]:
        """Convert recent turns into OpenAI chat messages."""
        with self._lock:
            turns = self._state.get("recent_turns") or []
            msgs: list[dict[str, str]] = []
            for t in turns[-self.max_recent_turns :]:
                u_text = str(t.get("user", "")).strip()
                a_text = str(t.get("assistant", "")).strip()
                spk_name = str(t.get("speaker_name", "")).strip()
                if u_text:
                    content = f"[{spk_name}] {u_text}" if spk_name else u_text
                    msgs.append({"role": "user", "content": content})
                if a_text:
                    if t.get("truncated"):
                        a_text = a_text + "（被对方打断）"
                    msgs.append({"role": "assistant", "content": a_text})
            return msgs

    def record_turn(
        self,
        speaker: Optional["SpeakerMatch"],
        user_text: str,
        assistant_text: str,
        truncated: bool = False,
    ) -> None:
        if not self.enabled:
            return
        u_clean = (user_text or "").strip()
        a_clean = (assistant_text or "").strip()
        if not u_clean and not a_clean:
            return
        entry = {
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "speaker_id": speaker.speaker_id if speaker else "unknown",
            "speaker_name": (
                speaker.name if (speaker and speaker.speaker_id != "unknown") else ""
            ),
            "user": u_clean,
            "assistant": a_clean,
            "truncated": bool(truncated),
        }
        with self._lock:
            self._state["recent_turns"].append(entry)
            self._save_locked()

    def needs_summarization(self) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            return len(self._state["recent_turns"]) >= self.summarize_after_turns

    def clear_short_term(self) -> None:
        """Clear recent verbatim turns without wiping durable long-term facts/profiles."""
        with self._lock:
            self._state["recent_turns"] = []
            if self.enabled:
                self._save_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "memory_file": str(self.memory_file),
                "updated_at": self._state.get("updated_at", ""),
                "family_facts": list(self._state.get("family_facts", [])),
                "speaker_profiles": dict(self._state.get("speaker_profiles", {})),
                "session_summaries": list(self._state.get("session_summaries", [])[-5:]),
                "recent_turn_count": len(self._state.get("recent_turns", [])),
            }

    async def compact_with_llm(self, llm_client: "OpenAICompatibleLlm") -> bool:
        """Summarize oldest turns beyond max_recent_turns and extract durable facts."""
        with self._lock:
            turns = self._state["recent_turns"]
            if len(turns) < self.summarize_after_turns:
                return False
            # Keep the newest half of max_recent_turns verbatim for smooth continuity
            keep_n = max(4, self.max_recent_turns // 2)
            overflow = list(turns[:-keep_n])
            sp_map_snap = {
                sid: str(info.get("name", sid))
                for sid, info in self._state["speaker_profiles"].items()
                if isinstance(info, dict)
            }

        if not overflow:
            return False

        transcript_lines = []
        for t in overflow:
            spk = t.get("speaker_name") or "未登记用户"
            if t.get("user"):
                transcript_lines.append(f"{spk}：{t['user']}")
            if t.get("assistant"):
                transcript_lines.append(f"佩奇：{t['assistant']}")
        transcript_text = "\n".join(transcript_lines)

        known_speakers_hint = (
            "，".join(f"{sid}={name}" for sid, name in sp_map_snap.items())
            if sp_map_snap
            else "无"
        )
        prompt = (
            "请把下面这段家庭语音对话压缩成简短的中文摘要，并提取值得长期记住的事实/偏好（如孩子名字、年龄、喜欢的东西、禁忌、家人近况等）。\n"
            f"已知家人ID映射：{known_speakers_hint}\n"
            "严格返回 JSON 对象，不要包含额外文字，格式：\n"
            '{"summary": "不超过120字的对话摘要", '
            '"family_facts": ["家庭共同事实1"], '
            '"speaker_facts": {"speaker_id或名字": ["个人偏好或事实1"]}}\n\n'
            f"对话记录：\n{transcript_text}"
        )

        result = await llm_client.complete_json(
            [
                {"role": "system", "content": "你是一个严谨的对话记忆整理助手，只输出合法 JSON。"},
                {"role": "user", "content": prompt},
            ],
            timeout_s=20.0,
        )
        if not isinstance(result, dict):
            logger.warning("Memory compaction returned no valid JSON; deferring")
            return False

        summary_text = str(result.get("summary", "")).strip()
        fam_facts = result.get("family_facts") if isinstance(result.get("family_facts"), list) else []
        spk_facts = result.get("speaker_facts") if isinstance(result.get("speaker_facts"), dict) else {}

        with self._lock:
            if summary_text:
                self._state["session_summaries"].append(
                    {
                        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                        "turn_count": len(overflow),
                        "summary": summary_text[:240],
                    }
                )
                if len(self._state["session_summaries"]) > self.max_summaries:
                    del self._state["session_summaries"][: -self.max_summaries]

            if self.auto_extract_facts:
                if fam_facts:
                    _dedup_append(self._state["family_facts"], fam_facts, self.max_family_facts)
                sp_map = self._state["speaker_profiles"]
                # Build name -> speaker_id reverse index
                name_to_sid = {
                    str(v.get("name", "")).strip(): sid
                    for sid, v in sp_map.items()
                    if isinstance(v, dict)
                }
                for key, items in spk_facts.items():
                    if not isinstance(items, list) or not items:
                        continue
                    sid = key if key in sp_map else name_to_sid.get(str(key).strip(), "")
                    if not sid:
                        continue
                    entry = sp_map[sid]
                    entry.setdefault("facts", [])
                    _dedup_append(entry["facts"], items, self.max_speaker_facts)

            # Remove only the exact compacted prefix (safe if new turns arrived concurrently)
            cur = self._state["recent_turns"]
            if len(cur) >= len(overflow):
                del cur[: len(overflow)]
            self._save_locked()

        logger.info(
            "Compacted %d turns into persistent memory (summary_len=%d, fam_facts=%d, ts=%.0f)",
            len(overflow),
            len(summary_text),
            len(fam_facts),
            time.time(),
        )
        return True
