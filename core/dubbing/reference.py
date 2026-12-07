"""Pick a clean reference voice segment from the source video."""

from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.subprocess_utils import run_hidden


REFERENCE_MIN = 5.0
REFERENCE_MAX = 10.0


def ming_runtime_problem(repo: str, python: str = "", model: str = "") -> str:
    """返回 Ming 运行环境不可用的说明；一切正常时返回空串。

    Ming 的 venv / 模型 / 音色目录经常放在外置盘（本项目是 M: 的 USB SSD）。
    盘掉线时旧代码只会报「音色不存在」，看不出真正原因，这里给出可执行的提示。
    """
    if not repo:
        return "未配置 Ming-3.0-tts 目录（dubbing.ming_repo）"
    root = Path(repo)
    if not root.is_dir():
        return (f"Ming-3.0-tts 目录不存在：{repo}"
                "（该目录所在磁盘可能已断开/未挂载，例如 M: 移动硬盘掉线）")
    if python and not Path(python).is_file():
        return (f"Ming Python 不存在：{python}"
                "（Ming 所在磁盘可能已断开/未挂载）")
    if model and not Path(model).is_dir():
        return (f"Ming 模型目录不存在：{model}"
                "（Ming 所在磁盘可能已断开/未挂载）")
    return ""


def wait_for_ming(repo: str, python: str = "", model: str = "",
                  timeout: float = 0.0, log=print) -> None:
    """Ming 所在磁盘短暂掉线时先等它回来；``timeout<=0`` 表示不等待。"""
    issue = ming_runtime_problem(repo, python, model)
    if not issue:
        return
    if timeout <= 0:
        raise RuntimeError(issue)
    log(f"{issue}；最多等待 {int(timeout)} 秒…")
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        time.sleep(3.0)
        issue = ming_runtime_problem(repo, python, model)
        if not issue:
            log("Ming 运行环境已恢复，继续配音")
            return
    raise RuntimeError(f"{issue}；已等待 {int(timeout)} 秒仍不可用")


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
    proc = run_hidden(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not output.is_file():
        raise RuntimeError(f"截取音色参考失败：{proc.stderr[-500:]}")
    (out_dir / "reference.txt").write_text(text, encoding="utf-8")
    return output, text

def list_builtin_voices(repo: str) -> List[Dict[str, str]]:
    """读取 studio/catalog.py 的 BUILTIN_VOICES（32 个内置音色）。"""
    path = Path(repo) / "studio" / "catalog.py"
    if not path.is_file():
        return []
    try:
        spec = importlib.util.spec_from_file_location("_ming_studio_catalog", path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        voices = getattr(module, "BUILTIN_VOICES", []) or []
    except Exception:
        return []
    result = []
    for item in voices:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        name = str(item.get("name") or item.get("en") or item["id"])
        result.append({
            "id": f"builtin:{item['id']}",
            "name": f"{name}（内置）",
            "text": "",
            "audio": "",
            "source": "builtin",
            "task": "IP",
            "ip": str(item["id"]),
        })
    return result


def list_voice_presets(repo: str) -> List[Dict[str, str]]:
    """读取 Ming 内置音色、参考音色和 Studio 上传音色。"""
    root = Path(repo)
    presets: List[Dict[str, str]] = []
    # 32 个内置 premium voices（IP task）
    presets.extend(list_builtin_voices(repo))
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
                                "text": text, "audio": str(audio), "source": "preset",
                                "task": "TTS"})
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
                                "audio": str(audio), "source": "studio",
                                "task": "TTS"})
    return presets


def resolve_voice(media: Path, repo: str, voice_mode: str, preset: str) -> Dict[str, str]:
    """返回 {task, audio, text, ip}；auto 时从视频截取。"""
    if voice_mode != "preset":
        path, text = extract_reference(Path(media), Path("output/dubbing"))
        return {"task": "TTS", "audio": str(path), "text": text, "ip": ""}
    problem = ming_runtime_problem(repo)
    if problem:
        raise RuntimeError(problem)
    for item in list_voice_presets(repo):
        if item["id"] == preset or item["name"] == preset:
            return {"task": item.get("task", "TTS"), "audio": item.get("audio", ""),
                    "text": item.get("text", ""), "ip": item.get("ip", "")}
    raise RuntimeError(
        f"Ming 音色不存在：{preset}"
        f"（已从 {repo} 读取内置音色 {len(list_builtin_voices(repo))} 个、"
        "参考音色和 Studio 上传音色；若内置音色为 0，通常是 Ming 目录内容不完整）"
    )
