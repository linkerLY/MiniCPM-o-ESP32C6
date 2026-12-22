"""CLI tool to enroll, list, test, and remove family speaker voiceprints.

Usage examples (run from MiniCPM-o/ directory):
  .venv\\Scripts\\python.exe server\\tools\\enroll_speaker.py add ^
      --id child_1 --name 乐乐 --role 女儿 --age 5岁 --notes 喜欢恐龙和画画 ^
      --wavs clip1.wav clip2.wav

  .venv\\Scripts\\python.exe server\\tools\\enroll_speaker.py add ^
      --id dad --name 爸爸 --role 爸爸 --dir assets\\speakers\\dad

  .venv\\Scripts\\python.exe server\\tools\\enroll_speaker.py list
  .venv\\Scripts\\python.exe server\\tools\\enroll_speaker.py test --wav check.wav
  .venv\\Scripts\\python.exe server\\tools\\enroll_speaker.py remove --id dad
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import librosa
import numpy as np
import yaml

SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_DIR))

from app.engines.pipeline.speaker_id import FamilySpeakerIdentifier

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}


def _load_identifier(config_path: Path) -> FamilySpeakerIdentifier:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    spk_cfg = cfg.get("pipeline", {}).get("speaker_id", {})
    ident = FamilySpeakerIdentifier(spk_cfg, base_dir=config_path.parent)
    ident.load()
    if not ident.is_ready:
        raise RuntimeError(
            f"Speaker ID model is not ready. Check path: {ident.model_path}\n"
            "Run scripts/download-pipeline-models.ps1 first."
        )
    return ident


def _load_audio_clips(wavs: list[str], audio_dir: str | None) -> list[tuple[Path, np.ndarray]]:
    paths: list[Path] = [Path(p) for p in (wavs or [])]
    if audio_dir:
        d = Path(audio_dir)
        if not d.is_dir():
            raise FileNotFoundError(f"Directory not found: {d}")
        for p in sorted(d.iterdir()):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                paths.append(p)
    if not paths:
        raise ValueError("Provide at least one audio file via --wavs or --dir")

    clips: list[tuple[Path, np.ndarray]] = []
    for p in paths:
        if not p.exists():
            raise FileNotFoundError(f"Audio file not found: {p}")
        wav, _ = librosa.load(str(p), sr=16000, mono=True)
        wav = np.asarray(wav, dtype=np.float32)
        if wav.size < 8000:
            print(f"[SKIP] {p.name} too short ({wav.size / 16000.0:.2f}s < 0.5s)")
            continue
        clips.append((p, wav))
    if not clips:
        raise ValueError("No valid audio clips (>= 0.5s) loaded")
    return clips


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage family speaker voiceprints (CAM++ ONNX).")
    parser.add_argument(
        "--config",
        type=Path,
        default=SERVER_DIR / "config.yaml",
        help="Path to server/config.yaml",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Enroll or update a family member's voiceprint")
    p_add.add_argument("--id", required=True, dest="speaker_id", help="Stable ID, e.g. child_1, dad, mom")
    p_add.add_argument("--name", required=True, help="Display name / nickname used in conversation")
    p_add.add_argument("--role", default="", help="Family role, e.g. 女儿 / 爸爸 / 妈妈 / 奶奶")
    p_add.add_argument("--age", default="", help="Optional age, e.g. 5岁")
    p_add.add_argument("--notes", default="", help="Optional notes/preferences")
    p_add.add_argument("--wavs", nargs="*", default=[], help="Audio file paths (16kHz not required)")
    p_add.add_argument("--dir", dest="audio_dir", default=None, help="Directory of audio clips")
    p_add.add_argument("--append", action="store_true", help="Append to existing voiceprint samples")

    sub.add_parser("list", help="List enrolled family speakers")

    p_test = sub.add_parser("test", help="Test speaker identification against an audio clip")
    p_test.add_argument("--wav", required=True, help="Path to audio clip to test")

    p_rm = sub.add_parser("remove", help="Remove an enrolled speaker")
    p_rm.add_argument("--id", required=True, dest="speaker_id", help="Speaker ID to remove")

    args = parser.parse_args()
    ident = _load_identifier(args.config)

    if args.cmd == "add":
        clips = _load_audio_clips(args.wavs, args.audio_dir)
        for p, w in clips:
            print(f"[LOAD] {p} ({w.size / 16000.0:.2f}s)")
        prof = ident.enroll_speaker(
            speaker_id=args.speaker_id,
            name=args.name,
            audio_clips_f32_16k=[w for _, w in clips],
            role=args.role,
            age=args.age,
            notes=args.notes,
            append=args.append,
        )
        print(
            f"[OK] Enrolled {prof.speaker_id} ({prof.name}, role={prof.role or '-'}, "
            f"samples={prof.sample_count}) -> {ident.speakers_file}"
        )
        return 0

    if args.cmd == "list":
        speakers = ident.list_speakers()
        print(f"Speakers file: {ident.speakers_file} ({len(speakers)} enrolled)")
        for sp in speakers:
            print(
                f"  - {sp['speaker_id']}: {sp['name']} | role={sp['role'] or '-'} "
                f"| age={sp['age'] or '-'} | samples={sp['sample_count']} | notes={sp['notes'] or '-'}"
            )
        return 0

    if args.cmd == "test":
        wav, _ = librosa.load(args.wav, sr=16000, mono=True)
        pcm16 = np.clip(wav * 32767.0, -32768.0, 32767.0).astype(np.int16)
        match = ident.identify(pcm16, sample_rate=16000)
        scores = ident.score_all(pcm16, sample_rate=16000)
        print(f"Audio: {args.wav} ({wav.size / 16000.0:.2f}s)")
        print(
            f"Threshold={ident.threshold:.2f}, Margin={ident.margin:.2f} => "
            f"Matched: {match.speaker_id} ({match.name}) score={match.score:.3f} margin={match.margin:.3f}"
        )
        for sid, name, sc in scores:
            print(f"  - {sid} ({name}): {sc:.4f}")
        return 0

    if args.cmd == "remove":
        ok = ident.remove_speaker(args.speaker_id)
        if ok:
            print(f"[OK] Removed speaker: {args.speaker_id}")
            return 0
        print(f"[MISS] Speaker not found: {args.speaker_id}")
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
