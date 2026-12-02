"""Dubbing timeline fitting, WAV assembly and secondary-track muxing."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import soundfile as sf

from core.config_utils import get_source_language, load_key_or
from core.subtitle_limits import measure

from .ming import MingProvider, TTSError
from .reference import extract_reference, resolve_voice


TABLE = Path("output/log/translation_results_for_subtitles.xlsx")
DUB_DIR = Path("output/dubbing")


def _join(left: str, right: str) -> str:
    left, right = str(left).strip(), str(right).strip()
    if not left:
        return right
    if not right:
        return left
    if left[-1].isascii() and right[0].isascii():
        return left + " " + right
    return left + right


def _tts_text(text: str) -> str:
    text = " ".join(str(text).split()).strip()
    text = text.rstrip("，,、；;：:")
    if text and text[-1] not in "。！？!?":
        text += "。"
    return text


def _join_tts(left: str, right: str) -> str:
    left, right = str(left).strip(), str(right).strip()
    if not left:
        return right
    if not right:
        return left
    if left[-1] in "。！？!?，,、；;：:":
        return left + right
    return left + "，" + right


def _fmt(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{int(s):02d},{int((s - int(s)) * 1000):03d}"


def _write_srt(rows: List[Dict[str, Any]], path: Path) -> None:
    blocks = []
    for i, row in enumerate(rows, 1):
        blocks.append(f"{i}\n{_fmt(row['start'])} --> {_fmt(row['end'])}\n"
                      f"{str(row['Translation']).strip()}")
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def _time_to_seconds(value: str) -> float:
    h, m, rest = value.strip().split(":")
    s, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _parse_srt(path: Path) -> List[Dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    rows = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        time_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if time_index is None:
            continue
        start_text, end_text = [part.strip() for part in lines[time_index].split("-->")]
        translation = " ".join(lines[time_index + 1:]).strip()
        if translation:
            rows.append({"Source": "", "Translation": translation,
                         "start": _time_to_seconds(start_text),
                         "end": _time_to_seconds(end_text)})
    return rows


def _media_duration(path: Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return 0.0


def _load_rows() -> List[Dict[str, Any]]:
    if not TABLE.is_file():
        raise RuntimeError("没有 translation_results_for_subtitles.xlsx，无法配音")
    df = pd.read_excel(TABLE)
    has_times = "start" in df.columns and "end" in df.columns
    if not has_times:
        for name in ("trans.srt", "trans_src.srt"):
            srt_path = Path("output") / name
            if srt_path.is_file():
                srt_rows = _parse_srt(srt_path)
                if len(srt_rows) == len(df):
                    for srt_row, (_, table_row) in zip(srt_rows, df.iterrows()):
                        srt_row["Source"] = str(table_row.get("Source", "")).strip()
                    return srt_rows
                if srt_rows:
                    return srt_rows
        raise RuntimeError("字幕表没有时间列，且找不到 trans.srt，无法配音")
    rows = []
    for _, row in df.iterrows():
        translation = str(row.get("Translation", "")).strip()
        if not translation:
            continue
        rows.append({
            "Source": str(row.get("Source", "")).strip(),
            "Translation": translation,
            "start": float(row["start"]),
            "end": float(row["end"]),
        })
    rows.sort(key=lambda item: item["start"])
    return rows


def _group_rows(rows: List[Dict[str, Any]], max_gap: float,
                max_chars: int = 36, max_seconds: float = 12.0) -> List[Dict[str, Any]]:
    groups: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for row in rows:
        if current is None:
            current = {**row, "rows": [row]}
            continue
        gap = float(row["start"]) - float(current["end"])
        joined = _join_tts(current["Translation"], row["Translation"])
        if (gap <= max_gap and measure(joined) <= max_chars
                and float(row["end"]) - float(current["start"]) <= max_seconds):
            current["Translation"] = joined
            current["Source"] = _join(current["Source"], row["Source"])
            current["end"] = row["end"]
            current["rows"].append(row)
        else:
            groups.append(current)
            current = {**row, "rows": [row]}
    if current:
        groups.append(current)
    return groups


def _tempo_filter(ratio: float) -> str:
    # atempo 0.5–2.0; our range is 1.0–1.15
    return f"atempo={max(0.5, min(2.0, ratio)):.4f}"


def _fit_audio(raw: Path, output: Path, ratio: float) -> None:
    if ratio <= 1.003:
        output.write_bytes(raw.read_bytes())
        return
    cmd = ["ffmpeg", "-y", "-i", str(raw), "-filter:a", _tempo_filter(ratio),
           "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(output)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"配音变速失败：{proc.stderr[-300:]}")


def _adjust_subtitles(groups: List[Dict[str, Any]], scheduled: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    adjusted: List[Dict[str, Any]] = []
    for group, timing in zip(groups, scheduled):
        old_start = float(group["start"])
        old_end = float(group["end"])
        new_start = float(timing["start"])
        new_end = float(timing["end"])
        old_span = max(0.01, old_end - old_start)
        new_span = max(0.01, new_end - new_start)
        for row in group["rows"]:
            start = new_start + (float(row["start"]) - old_start) / old_span * new_span
            end = new_start + (float(row["end"]) - old_start) / old_span * new_span
            adjusted.append({**row, "start": start, "end": max(start + 0.05, end)})
    return adjusted


def _read_samples(path: Path) -> tuple[np.ndarray, int]:
    data, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data, int(sr)


def _assemble(scheduled: List[Dict[str, Any]], sample_rate: int, path: Path) -> float:
    duration = max((float(item["end"]) for item in scheduled), default=0.0)
    total = int(np.ceil((duration + 0.2) * sample_rate))
    buffer = np.zeros(total, dtype=np.float32)
    for item in scheduled:
        data, sr = _read_samples(Path(item["audio"]))
        if sr != sample_rate:
            # resample with ffmpeg to the target rate
            tmp = Path(item["audio"]).with_suffix(".resampled.wav")
            proc = subprocess.run(
                ["ffmpeg", "-y", "-i", item["audio"], "-ar", str(sample_rate),
                 "-ac", "1", "-c:a", "pcm_s16le", str(tmp)],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                raise RuntimeError(f"配音重采样失败：{proc.stderr[-300:]}")
            data, sr = _read_samples(tmp)
        start = max(0, int(round(float(item["start"]) * sample_rate)))
        end = min(total, start + len(data))
        if end > start:
            buffer[start:end] += data[:end - start]
    sf.write(str(path), np.clip(buffer, -1.0, 1.0), sample_rate)
    return total / sample_rate


def _mux(final_video: Path, dub_wav: Path, output: Path) -> None:
    cmd = [
        "ffmpeg", "-y", "-i", str(final_video), "-i", str(dub_wav),
        "-map", "0:v:0", "-map", "0:a?", "-map", "1:a",
        "-c:v", "copy", "-c:a:0", "copy", "-c:a:1", "aac", "-b:a:1", "192k",
        "-metadata:s:a:0", "title=原音",
        "-metadata:s:a:1", "title=中文配音", "-metadata:s:a:1", "language=zho",
        "-disposition:a:0", "default", "-disposition:a:1", "0",
        "-shortest",
        str(output),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        # 原音编码（如 PCM）不一定能 copy 进 MP4，退化为全部 AAC
        fallback = [
            "ffmpeg", "-y", "-i", str(final_video), "-i", str(dub_wav),
            "-map", "0:v:0", "-map", "0:a?", "-map", "1:a",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-metadata:s:a:1", "title=中文配音", "-metadata:s:a:1", "language=zho",
            "-disposition:a:0", "default", "-disposition:a:1", "0",
            "-shortest",
            str(output),
        ]
        proc = subprocess.run(fallback, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"混流失败：{proc.stderr[-800:]}")


def run_dubbing_step(log: Callable[[str], None] = print) -> Optional[Path]:
    from core.step2_asr import find_media_file
    media, _ = find_media_file()
    return run_dubbing(Path(media), log=log)

def run_dubbing(media: Path, log: Callable[[str], None] = print) -> Optional[Path]:
    """Synthesize translation, fit timing, add a secondary audio track."""
    if not bool(load_key_or("dubbing.enabled", False)):
        return None
    if not TABLE.is_file():
        raise RuntimeError("没有字幕表，无法生成配音")
    repo = str(load_key_or("dubbing.ming_repo", "M:\\Ming-3.0-tts"))
    python = str(load_key_or("dubbing.ming_python",
                             "M:\\Ming-3.0-tts\\venv_tiny\\Scripts\\python.exe"))
    model = str(load_key_or("dubbing.model", "M:\\Ming-3.0-tts\\Ming-3.0-tts-0.5b"))
    device = str(load_key_or("dubbing.device", "cuda:0"))
    max_speedup = float(load_key_or("dubbing.max_speedup", 1.15))
    DUB_DIR.mkdir(parents=True, exist_ok=True)
    voice_mode = str(load_key_or("dubbing.voice_mode", "auto") or "auto")
    voice_preset = str(load_key_or("dubbing.voice_preset", "") or "")
    voice = resolve_voice(Path(media), repo, voice_mode, voice_preset)
    reference_text = voice.get("text", "")
    log(f"音色：{voice.get('ip') or Path(voice.get('audio', '')).name or '自动截取'}"
        f"（{reference_text[:20]}…）")

    rows = _load_rows()
    video_duration = _media_duration(Path(media))
    groups = _group_rows(rows, float(load_key_or("dubbing.merge_max_gap", 0.35)))
    log(f"配音分组：{len(rows)} 条字幕 → {len(groups)} 组")
    provider = MingProvider(repo, python, model, device, log=log)
    scheduled: List[Dict[str, Any]] = []
    try:
        provider.start()
        cursor = 0.0
        for index, group in enumerate(groups):
            text = _tts_text(str(group["Translation"]))
            raw = DUB_DIR / f"clip_{index:04d}.wav"
            duration = provider.synthesize(text, Path(voice["audio"]) if voice.get("audio") else None, reference_text, raw, task=voice.get("task", "TTS"), ip=voice.get("ip") or None)
            window = max(0.05, float(group["end"]) - float(group["start"]))
            if duration > max(10.0, window * 3.0):
                log(f"配音 {index + 1} 时长异常（{duration:.1f}s），重试一次")
                duration = provider.synthesize(text, Path(voice["audio"]) if voice.get("audio") else None, reference_text, raw, task=voice.get("task", "TTS"), ip=voice.get("ip") or None)
                if duration > max(10.0, window * 3.0):
                    raise RuntimeError(
                        f"配音时长异常：第 {index + 1} 组 {duration:.1f}s（字幕窗口 {window:.1f}s）"
                    )
            ratio = min(max_speedup, max(1.0, duration / window))
            fitted = DUB_DIR / f"clip_{index:04d}_fit.wav"
            _fit_audio(raw, fitted, ratio)
            fitted_duration = duration / ratio if ratio > 1.003 else duration
            nominal = float(group["start"])
            start = max(nominal, cursor)
            if video_duration > 0 and start + fitted_duration > video_duration:
                # 最后几组放不下时，向前借空隙，保证语音不被 -shortest 截断
                start = max(cursor, video_duration - fitted_duration)
            end = start + fitted_duration
            scheduled.append({"start": start, "end": end, "audio": str(fitted),
                              "duration": fitted_duration, "ratio": ratio,
                              "drift": start - nominal})
            cursor = end + 0.05
            if index % 5 == 0:
                log(f"配音 {index + 1}/{len(groups)}：{fitted_duration:.2f}s"
                    f"（语速 {ratio:.2f}×，偏移 {start - nominal:+.2f}s）")
    finally:
        provider.close()

    adjusted = _adjust_subtitles(groups, scheduled)
    _write_srt(adjusted, DUB_DIR / "dub.srt")
    sample_rate = provider.sample_rate or 44100
    dub_wav = DUB_DIR / "dub.wav"
    total = _assemble(scheduled, sample_rate, dub_wav)
    (DUB_DIR / "dubbing.json").write_text(json.dumps({
        "groups": len(groups), "rows": len(adjusted), "duration": total,
        "max_drift": max((abs(item["drift"]) for item in scheduled), default=0.0),
        "items": scheduled,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    final_video = Path("output/output_sub.mp4")
    if not final_video.is_file():
        final_video = Path(media)
    overwrite = bool(load_key_or("dubbing.overwrite_source", False))
    if overwrite:
        # 先写临时文件再替换，避免 ffmpeg 读写同一路径
        output = Path(media).with_suffix(".dubbing_tmp.mp4")
        _mux(final_video, dub_wav, output)
        os.replace(output, Path(media))
        log(f"配音已写入原视频：{media}（总时长 {total:.1f}s）")
        return Path(media)
    output = Path("output") / f"{Path(media).stem}.mp4"
    if output.resolve() == Path(media).resolve():
        output = Path("output") / f"{Path(media).stem}_voiced.mp4"
    _mux(final_video, dub_wav, output)
    log(f"配音副音轨已生成：{output}（总时长 {total:.1f}s）")
    return output
