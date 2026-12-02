"""Pick a clean reference voice segment from the source video."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


REFERENCE_MIN = 5.0
REFERENCE_MAX = 10.0


def _segments() -> List[Dict[str, Any]]:
    path = Path("output/log/asr_segments.json")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            segments = data.get("segments", data) if isinstance(data, dict) else data
            return [s for s in segments if str(s.get("text", "")).strip()]
        except Exception:
            pass
    path = Path("output/log/utterances.json")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return [s for s in data.get("utterances", data) if str(s.get("text", "")).strip()]
        except Exception:
            pass
    return []


def _score(segment: Dict[str, Any]) -> float:
    start = float(segment.get("start", 0.0))
    end = float(segment.get("end", start))
    duration = end - start
    if duration <= 0:
        return -1.0
    if REFERENCE_MIN <= duration <= REFERENCE_MAX:
        return 100.0 - abs(duration - 8.0)
    if duration > REFERENCE_MAX:
        return 20.0 - (duration - REFERENCE_MAX) * 0.1
    return duration


def _audio_source(media: Path) -> Path:
    vocal = Path("output/audio/vocal.wav")
    if vocal.is_file() and vocal.stat().st_size > 1024:
        return vocal
    return media


def extract_reference(media: Path, out_dir: Path) -> Tuple[Path, str]:
    """Return (reference WAV, reference text). Raises RuntimeError if impossible."""
    segments = sorted(_segments(), key=_score, reverse=True)
    if not segments:
        raise RuntimeError("没有 ASR segment，无法自动选择音色参考")
    segment = segments[0]
    start = float(segment.get("start", 0.0))
    end = float(segment.get("end", start))
    text = str(segment.get("text", "")).strip()
    duration = end - start
    words = segment.get("words") or []
    if duration > REFERENCE_MAX and words:
        # pick a contiguous word window around the middle
        chosen = []
        window_start = None
        for word in words:
            w_start = float(word.get("start", start))
            if window_start is None:
                window_start = w_start
            chosen.append(word)
            if w_start - window_start >= 7.0:
                break
        if chosen:
            start = float(chosen[0].get("start", start))
            end = float(chosen[-1].get("end", end))
            text = "".join(str(w.get("word", "")) for w in chosen).strip()
    if not text:
        raise RuntimeError("选中的音色片段没有对应文本")
    out_dir.mkdir(parents=True, exist_ok=True)
    output = out_dir / "reference.wav"
    source = _audio_source(media)
    cmd = [
        "ffmpeg", "-y", "-ss", f"{max(0.0, start):.3f}", "-to", f"{max(start + 0.5, end):.3f}",
        "-i", str(source), "-vn", "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le",
        str(output),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not output.is_file():
        raise RuntimeError(f"截取音色参考失败：{proc.stderr[-500:]}")
    (out_dir / "reference.txt").write_text(text, encoding="utf-8")
    return output, text
