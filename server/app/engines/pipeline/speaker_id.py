"""Local CPU family speaker identification using sherpa-onnx CAM++ embeddings."""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        return arr
    return arr / norm


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


@dataclass
class SpeakerProfile:
    speaker_id: str
    name: str
    role: str = ""
    age: str = ""
    notes: str = ""
    mean_embedding: list[float] = field(default_factory=list)
    sample_embeddings: list[list[float]] = field(default_factory=list)
    sample_count: int = 0
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "speaker_id": self.speaker_id,
            "name": self.name,
            "role": self.role,
            "age": self.age,
            "notes": self.notes,
            "mean_embedding": self.mean_embedding,
            "sample_embeddings": self.sample_embeddings,
            "sample_count": self.sample_count,
            "updated_at": self.updated_at,
        }

    def public_meta(self) -> dict:
        return {
            "speaker_id": self.speaker_id,
            "name": self.name,
            "role": self.role,
            "age": self.age,
            "notes": self.notes,
            "sample_count": self.sample_count,
            "updated_at": self.updated_at,
        }


@dataclass
class SpeakerMatch:
    speaker_id: str = "unknown"
    name: str = "未识别家人"
    role: str = ""
    age: str = ""
    notes: str = ""
    score: float = 0.0
    margin: float = 0.0

    @property
    def is_known(self) -> bool:
        return self.speaker_id != "unknown"

    @property
    def display_label(self) -> str:
        if not self.is_known:
            return f"未知({self.score:.2f})" if self.score > 0 else "未知"
        return f"{self.name}({self.score:.2f})"


class FamilySpeakerIdentifier:
    """Identifies enrolled family members from 16 kHz mono audio on CPU (0 VRAM)."""

    def __init__(self, spk_cfg: dict, base_dir: Path) -> None:
        self.enabled = bool(spk_cfg.get("enabled", True))
        self.model_path = (
            Path(base_dir)
            / str(
                spk_cfg.get(
                    "model_path",
                    "../models/speaker_id/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
                )
            )
        ).resolve()
        self.speakers_file = (
            Path(base_dir) / str(spk_cfg.get("speakers_file", "../data/speakers.json"))
        ).resolve()
        self.num_threads = max(1, int(spk_cfg.get("num_threads", 2)))
        self.threshold = float(spk_cfg.get("threshold", 0.52))
        self.margin = float(spk_cfg.get("margin", 0.04))
        self.min_audio_seconds = float(spk_cfg.get("min_audio_seconds", 0.8))

        self._extractor = None
        self._lock = threading.Lock()
        self._profiles: dict[str, SpeakerProfile] = {}
        self._file_mtime: float = -1.0

    @property
    def is_ready(self) -> bool:
        return self.enabled and self._extractor is not None

    def load(self) -> None:
        """Load CAM++ ONNX extractor and enrolled speaker profiles."""
        self.reload_profiles(force=True)
        if not self.enabled:
            logger.info("FamilySpeakerIdentifier disabled by config")
            return
        if not self.model_path.exists():
            logger.warning(
                "Speaker ID model missing (%s); running without family speaker recognition",
                self.model_path,
            )
            self._extractor = None
            return

        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(self.model_path),
            num_threads=self.num_threads,
            debug=False,
            provider="cpu",
        )
        if not cfg.validate():
            raise RuntimeError(f"Invalid speaker embedding extractor config: {self.model_path}")
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        logger.info(
            "Family speaker ID ready (0 VRAM, dim=%d, enrolled=%d): %s",
            self._extractor.dim,
            len(self._profiles),
            self.model_path.name,
        )

    def reload_profiles(self, force: bool = False) -> None:
        if not self.speakers_file.exists():
            with self._lock:
                self._profiles = {}
                self._file_mtime = -1.0
            return
        try:
            mtime = self.speakers_file.stat().st_mtime
        except OSError:
            return
        if not force and mtime == self._file_mtime:
            return
        try:
            with open(self.speakers_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            speakers = raw.get("speakers", {}) if isinstance(raw, dict) else {}
            loaded: dict[str, SpeakerProfile] = {}
            for sid, info in speakers.items():
                if not isinstance(info, dict):
                    continue
                mean_emb = info.get("mean_embedding") or []
                sample_embs = info.get("sample_embeddings") or []
                if not mean_emb and sample_embs:
                    mean_emb = _l2_normalize(np.mean(np.array(sample_embs, dtype=np.float32), axis=0)).tolist()
                if not mean_emb:
                    continue
                loaded[str(sid)] = SpeakerProfile(
                    speaker_id=str(sid),
                    name=str(info.get("name") or sid),
                    role=str(info.get("role") or ""),
                    age=str(info.get("age") or ""),
                    notes=str(info.get("notes") or ""),
                    mean_embedding=[float(x) for x in mean_emb],
                    sample_embeddings=[[float(x) for x in e] for e in sample_embs],
                    sample_count=int(info.get("sample_count") or len(sample_embs) or 1),
                    updated_at=str(info.get("updated_at") or ""),
                )
            with self._lock:
                self._profiles = loaded
                self._file_mtime = mtime
            logger.info("Loaded %d enrolled family speakers from %s", len(loaded), self.speakers_file)
        except Exception as exc:
            logger.warning("Failed to reload speaker profiles (%s): %s", self.speakers_file, exc)

    def _save_profiles_locked(self) -> None:
        data = {
            "version": 1,
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "speakers": {sid: p.to_dict() for sid, p in self._profiles.items()},
        }
        _atomic_write_json(self.speakers_file, data)
        try:
            self._file_mtime = self.speakers_file.stat().st_mtime
        except OSError:
            pass

    def extract_embedding(self, pcm_f32_16k: np.ndarray, sample_rate: int = 16000) -> np.ndarray:
        if self._extractor is None:
            raise RuntimeError("Speaker embedding extractor is not loaded")
        wav = np.ascontiguousarray(pcm_f32_16k, dtype=np.float32).reshape(-1)
        if wav.size == 0:
            raise ValueError("Cannot extract speaker embedding from empty audio")
        stream = self._extractor.create_stream()
        stream.accept_waveform(sample_rate=sample_rate, waveform=wav)
        stream.input_finished()
        if not self._extractor.is_ready(stream):
            raise RuntimeError("Speaker embedding extractor stream not ready")
        emb = np.array(self._extractor.compute(stream), dtype=np.float32)
        return _l2_normalize(emb)

    def _score_embedding(self, emb: np.ndarray, profiles: dict[str, SpeakerProfile]) -> list[tuple[SpeakerProfile, float]]:
        norm_emb = _l2_normalize(emb)
        scored: list[tuple[SpeakerProfile, float]] = []
        for prof in profiles.values():
            mean_vec = _l2_normalize(np.asarray(prof.mean_embedding, dtype=np.float32))
            if mean_vec.size != norm_emb.size:
                continue
            score = float(np.dot(norm_emb, mean_vec))
            if prof.sample_embeddings:
                sample_dots = []
                for s_emb in prof.sample_embeddings:
                    s_vec = _l2_normalize(np.asarray(s_emb, dtype=np.float32))
                    if s_vec.size == norm_emb.size:
                        sample_dots.append(float(np.dot(norm_emb, s_vec)))
                if sample_dots:
                    score = max(score, 0.95 * max(sample_dots))
            scored.append((prof, score))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored

    def match_embedding(self, emb: np.ndarray) -> SpeakerMatch:
        """Match an already-computed embedding against enrolled profiles."""
        self.reload_profiles()
        with self._lock:
            profiles = dict(self._profiles)
        if not profiles:
            return SpeakerMatch()

        scored = self._score_embedding(emb, profiles)
        if not scored:
            return SpeakerMatch()

        best_prof, best_score = scored[0]
        second_score = scored[1][1] if len(scored) >= 2 else -1.0
        gap = best_score - second_score if len(scored) >= 2 else best_score

        if best_score < self.threshold:
            return SpeakerMatch(score=best_score, margin=gap)
        if len(scored) >= 2 and gap < self.margin:
            return SpeakerMatch(score=best_score, margin=gap)

        return SpeakerMatch(
            speaker_id=best_prof.speaker_id,
            name=best_prof.name,
            role=best_prof.role,
            age=best_prof.age,
            notes=best_prof.notes,
            score=best_score,
            margin=gap,
        )

    def identify(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> SpeakerMatch:
        """Identify speaker from 16 kHz mono PCM16 audio."""
        if not self.enabled or self._extractor is None:
            return SpeakerMatch()
        self.reload_profiles()
        if not self._profiles:
            return SpeakerMatch()
        if pcm16_16k is None or pcm16_16k.size < int(sample_rate * self.min_audio_seconds):
            return SpeakerMatch()

        try:
            audio_f32 = pcm16_16k.astype(np.float32) / 32768.0
            emb = self.extract_embedding(audio_f32, sample_rate=sample_rate)
            return self.match_embedding(emb)
        except Exception as exc:
            logger.debug("Speaker ID failed: %s", exc)
            return SpeakerMatch()

    def score_all(self, pcm16_16k: np.ndarray, sample_rate: int = 16000) -> list[tuple[str, str, float]]:
        """Return [(speaker_id, name, score), ...] sorted descending for diagnostics."""
        if self._extractor is None:
            raise RuntimeError("Speaker embedding extractor is not loaded")
        self.reload_profiles()
        audio_f32 = pcm16_16k.astype(np.float32) / 32768.0
        emb = self.extract_embedding(audio_f32, sample_rate=sample_rate)
        with self._lock:
            profiles = dict(self._profiles)
        return [(p.speaker_id, p.name, s) for p, s in self._score_embedding(emb, profiles)]

    def enroll_embeddings(
        self,
        speaker_id: str,
        name: str,
        embeddings: list[np.ndarray],
        role: str = "",
        age: str = "",
        notes: str = "",
        append: bool = False,
    ) -> SpeakerProfile:
        if not embeddings:
            raise ValueError("At least one embedding is required for enrollment")
        sid = str(speaker_id).strip()
        if not sid:
            raise ValueError("speaker_id must not be empty")
        norm_new = [_l2_normalize(e).tolist() for e in embeddings]
        self.reload_profiles()
        with self._lock:
            existing = self._profiles.get(sid) if append else None
            all_samples = (list(existing.sample_embeddings) if existing else []) + norm_new
            mean_vec = _l2_normalize(np.mean(np.asarray(all_samples, dtype=np.float32), axis=0))
            profile = SpeakerProfile(
                speaker_id=sid,
                name=str(name or sid).strip(),
                role=str(role or (existing.role if existing else "")).strip(),
                age=str(age or (existing.age if existing else "")).strip(),
                notes=str(notes or (existing.notes if existing else "")).strip(),
                mean_embedding=mean_vec.tolist(),
                sample_embeddings=all_samples,
                sample_count=len(all_samples),
                updated_at=datetime.datetime.now().isoformat(timespec="seconds"),
            )
            self._profiles[sid] = profile
            self._save_profiles_locked()
            return profile

    def enroll_speaker(
        self,
        speaker_id: str,
        name: str,
        audio_clips_f32_16k: list[np.ndarray],
        role: str = "",
        age: str = "",
        notes: str = "",
        append: bool = False,
    ) -> SpeakerProfile:
        if self._extractor is None:
            raise RuntimeError("Speaker embedding extractor is not loaded")
        embs = [self.extract_embedding(wav, sample_rate=16000) for wav in audio_clips_f32_16k]
        return self.enroll_embeddings(
            speaker_id=speaker_id,
            name=name,
            embeddings=embs,
            role=role,
            age=age,
            notes=notes,
            append=append,
        )

    def remove_speaker(self, speaker_id: str) -> bool:
        self.reload_profiles()
        with self._lock:
            if speaker_id not in self._profiles:
                return False
            del self._profiles[speaker_id]
            self._save_profiles_locked()
            return True

    def list_speakers(self) -> list[dict]:
        self.reload_profiles()
        with self._lock:
            return [p.public_meta() for p in self._profiles.values()]
