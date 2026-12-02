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


def extract_reference(media: Path, out_dir: Path, repo: str = "",
                      voice_mode: str = "auto", preset: str = "") -> Tuple[Path, str]:
    """Return (reference audio, reference text). Raises RuntimeError if impossible."""
    if voice_mode == "preset":
        for item in list_voice_presets(repo):
            if item["id"] == preset or item["name"] == preset:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
                (Path(out_dir) / "reference.txt").write_text(item["text"], encoding="utf-8")
                return Path(item["audio"]), item["text"]
        raise RuntimeError(f"Ming 音色不存在：{preset}")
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

def list_voice_presets(repo: str) -> List[Dict[str, str]]:
    """读取 Ming 内置音色和 Studio 上传的音色。

    - data/voice_presets/voice_prompts.json
    - studio/data/uploads/index.json（Studio 里上传/定义过的音色）

    返回的 id 用于配置持久化；Studio 条目带 studio: 前缀，避免和内置同名。
    """
    root = Path(repo)
    presets: List[Dict[str, str]] = []
    prompts = root / "data" / "voice_presets" / "voice_prompts.json"
    if prompts.is_file():
        try:
            data = json.loads(prompts.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        for name, item in (data or {}).items():
            if not isinstance(item, dict):
                continue
            audio = root / "data" / "voice_presets" / str(item.get("audio", ""))
            text = str(item.get("text", "")).strip()
            if audio.is_file() and text:
                presets.append({"id": str(name), "name": str(name),
                                "text": text, "audio": str(audio), "source": "preset"})
    uploads = root / "studio" / "data" / "uploads" / "index.json"
    if uploads.is_file():
        try:
            data = json.loads(uploads.read_text(encoding="utf-8"))
        except Exception:
            data = []
        for item in (data or []):
            if not isinstance(item, dict):
                continue
            audio = uploads.parent / str(item.get("file", ""))
            text = str(item.get("transcript", "")).strip()
            if audio.is_file() and text:
                name = str(item.get("name") or item.get("filename") or item.get("id") or audio.stem)
                presets.append({"id": f"studio:{item.get('id', audio.stem)}",
                                "name": f"{name}（Studio）", "text": text,
                                "audio": str(audio), "source": "studio"})
    return presets
