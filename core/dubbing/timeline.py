"""Dubbing timeline fitting, WAV assembly and secondary-track muxing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import soundfile as sf

import easy_util as eu
from core.config_utils import get_source_language, load_key_or
from core.subtitle_limits import measure
from core.subprocess_utils import run_hidden
from core.task_runner import StopTask, TaskRunner
from core.vram_utils import detect_and_reclaim_main_process_vram

from .local_pool import (
    DEFAULT_MAX_AUTO_LOCAL_WORKERS,
    LocalAutoscaler,
    LocalRuntimePool,
    ResourceSnapshot,
    compute_vram_reserve_mb,
    estimate_worker_vram_mb,
    get_local_pool,
    is_cuda_fatal_error,
    is_cuda_oom_error,
    is_gpu_error,
    parse_local_workers,
    probe_gpu_metrics,
    recommend_local_workers,
)
from .ming import MingProvider, TTSError
from .reference import (
    infer_local_model_variant,
    resolve_colab_model_variant,
    resolve_voice,
    wait_for_ming,
)
from .scheduler import TTSJob, TTSScheduler, needs_remote_text_norm


TABLE = Path("output/log/translation_results_for_subtitles.xlsx")
DUB_DIR = Path("output/dubbing")
#: TTS 片段持久缓存：放在 output/ 之外，重跑（output/ 会被清空）也能复用。
#: 目录名用 voice_key 前缀，manifest 里再校验完整 voice_key（模型/音色变了就自动失效）。
TTS_CACHE_ROOT = Path(".cache") / "tts"

# 可以直接 copy 进 MP4 的音轨编码；其余（PCM / Vorbis / DTS…）单轨转 AAC，
# 否则成片要么混流失败、要么播放器放不出声。
MP4_AUDIO_CODECS = {"aac", "mp3", "mp2", "ac3", "eac3", "alac", "flac"}

#: 标准响度目标（integrated LUFS）：不再拿原音轨当参考，逐句和整轨都归一到这里。
#: -16 LUFS 接近手机/电脑/电视默认音量下的听感，也是在线视频常见的交付档位。
STANDARD_LUFS = -16.0
#: 目标响度的合理范围；超出说明填错了，clamp 到边界而不是给出 +15dB 之类离谱增益
LOUDNESS_RANGE = (-30.0, -14.0)
#: ebur128 对短于 400ms 的输入直接报绝对门限 -70 LUFS；低于该值一律视为“没测到”
LOUDNESS_GATE_FLOOR = -69.0
#: 太短的片段先循环补到这么长再测——否则单字/双字（<0.4s）会拿到 -70 LUFS，
#: 增益被顶到 +15dB，这正是短句配音普遍偏响的根因。
LOUDNESS_LOOP_SECONDS = 2.0
LOUDNESS_LOOP_MIN_SECONDS = 0.5
#: true peak 上限（-1.5 dBFS，线性 0.841）；limiter 只削峰，不做自动增益
LIMIT_LINEAR = 0.841
LIMITER = f"alimiter=level=false:limit={LIMIT_LINEAR}:attack=5:release=50:latency=true"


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


def _parse_srt(path: Path, layout: str = "trans") -> List[Dict[str, Any]]:
    """解析 SRT；layout 决定多行内容哪行是译文。

    - ``trans``：所有正文行都是译文（trans.srt / 用户手改的纯译文字幕）
    - ``trans_src``：第一行译文，其余为原文（trans_src.srt、归档顶层 <视频名>.srt）
    - ``src_trans``：第一行原文，其余为译文（src_trans.srt）
    """
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    rows = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        time_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if time_index is None:
            continue
        start_text, end_text = [part.strip() for part in lines[time_index].split("-->")]
        body = lines[time_index + 1:]
        if not body:
            continue
        if layout == "trans_src" and len(body) >= 2:
            source, translation = " ".join(body[1:]), body[0]
        elif layout == "src_trans" and len(body) >= 2:
            source, translation = body[0], " ".join(body[1:])
        else:
            source, translation = "", " ".join(body)
        translation = translation.strip()
        if translation:
            rows.append({"Source": source.strip(), "Translation": translation,
                         "start": _time_to_seconds(start_text),
                         "end": _time_to_seconds(end_text)})
    return rows


def _cjk_count(text: str) -> int:
    return sum(1 for ch in str(text) if "\u4e00" <= ch <= "\u9fff")


def _detect_srt_layout(path: Path) -> str:
    name = path.name.lower()
    if name == "src_trans.srt":
        return "src_trans"
    if name == "trans_src.srt":
        return "trans_src"
    if name == "trans.srt":
        return "trans"
    # 归档顶层 <视频名>.srt 是 trans_src 的拷贝；其余未知文件按中英文行判断
    if path.parent.name.lower() not in ("details", "output"):
        return "trans_src"
    try:
        first = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return "trans"
    bodies = [line.strip() for line in first if line.strip() and "-->" not in line and not line.strip().isdigit()]
    if len(bodies) >= 2:
        if _cjk_count(bodies[0]) > _cjk_count(bodies[1]):
            return "trans_src"
        if _cjk_count(bodies[1]) > _cjk_count(bodies[0]):
            return "src_trans"
    return "trans"


def load_subtitle_rows(path: Path, layout: Optional[str] = None) -> List[Dict[str, Any]]:
    """读取一个字幕文件（xlsx 表或 SRT），返回配音所需的行。

    SRT 支持纯译文、译文在上（归档顶层）与原文在上三种排版，供用户手改字幕
    后直接重新配音。
    """
    path = Path(path)
    if path.suffix.lower() in (".xlsx", ".xls"):
        frame = pd.read_excel(path)
        missing = [name for name in ("Translation", "start", "end") if name not in frame.columns]
        if missing:
            raise ValueError(f"{path.name} 缺少列：{', '.join(missing)}")
        rows = []
        for _, row in frame.iterrows():
            translation = str(row.get("Translation", "")).strip()
            if not translation:
                continue
            rows.append({
                "Source": str(row.get("Source", "")).strip(),
                "Translation": translation,
                "start": float(row["start"]),
                "end": float(row["end"]),
            })
        if not rows:
            raise ValueError(f"{path.name} 没有可用字幕行")
        return rows
    if path.suffix.lower() != ".srt":
        raise ValueError(f"不支持的字幕格式：{path.suffix}")
    rows = _parse_srt(path, layout or _detect_srt_layout(path))
    if not rows:
        raise ValueError(f"{path.name} 没有解析到字幕（请检查 SRT 格式）")
    for row in rows:
        if row["end"] <= row["start"]:
            row["end"] = row["start"] + 0.05
    return rows


def write_subtitle_table(rows: List[Dict[str, Any]], path: Optional[Path] = None) -> None:
    """把字幕行写成配音流程读取的 xlsx 表（默认 output/log/...）。"""
    target = Path(path or TABLE)
    target.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([
        {"Source": row.get("Source", ""), "Translation": row["Translation"],
         "start": float(row["start"]), "end": float(row["end"])}
        for row in rows
    ]).to_excel(target, index=False)


def subtitle_candidates(result_dir: Path) -> List[Dict[str, Any]]:
    """列出一个结果目录里可重新配音的字幕文件，按修改时间从新到旧。"""
    result = Path(result_dir)
    details = result / "details"
    known = (
        (details / "translation_results_for_subtitles.xlsx", None),
        (details / "trans.srt", "trans"),
        (details / "trans_src.srt", "trans_src"),
        (details / "src_trans.srt", "src_trans"),
        (details / "redub_source.srt", None),
    )
    candidates: List[Dict[str, Any]] = []
    seen = set()
    for path, layout in known:
        if path.is_file():
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                candidates.append({"path": path, "layout": layout,
                                   "mtime": path.stat().st_mtime})
    for path in sorted(result.glob("*.srt")):
        if path.name.lower() in ("src.srt", "trans.srt", "trans_src.srt", "src_trans.srt"):
            continue
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            candidates.append({"path": path, "layout": "trans_src",
                               "mtime": path.stat().st_mtime})
    candidates.sort(key=lambda item: item["mtime"], reverse=True)
    return candidates


def default_subtitle(result_dir: Path) -> Optional[Dict[str, Any]]:
    """重新配音默认用 details/trans.srt（纯译文）；缺失时再回退其他既有字幕。"""
    details = Path(result_dir) / "details"
    preferred = (
        (details / "trans.srt", "trans"),
        (details / "translation_results_for_subtitles.xlsx", None),
        (details / "trans_src.srt", "trans_src"),
        (details / "src_trans.srt", "src_trans"),
    )
    for path, layout in preferred:
        if path.is_file():
            return {"path": path, "layout": layout, "mtime": path.stat().st_mtime}
    candidates = subtitle_candidates(result_dir)
    return candidates[0] if candidates else None



def _media_duration(path: Path) -> float:
    proc = run_hidden(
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


def _fit_filter(ratio: float, gain_db: float) -> str:
    """先变速、再补增益、最后限幅（limiter 不自动抬电平）。"""
    filters: List[str] = []
    if ratio > 1.003:
        filters.append(_tempo_filter(ratio))
    if abs(gain_db) > 0.05:
        filters.append(f"volume={gain_db:.2f}dB")
    if filters:
        filters.append(LIMITER)
    return ",".join(filters)


def _fit_audio(raw: Path, output: Path, ratio: float, gain_db: float = 0.0) -> None:
    filters = _fit_filter(ratio, gain_db)
    if not filters:
        output.write_bytes(raw.read_bytes())
        return
    cmd = ["ffmpeg", "-y", "-i", str(raw), "-filter:a", filters,
           "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(output)]
    proc = run_hidden(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"配音变速/响度处理失败：{proc.stderr[-300:]}")


def _measure_loudness(path: Path, stream: Optional[str] = None) -> Optional[float]:
    """用 ffmpeg ebur128 测整段/单条音轨的 integrated LUFS；失败返回 None。"""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path)]
    if stream:
        cmd += ["-map", stream]
    cmd += ["-af", "ebur128=peak=true", "-f", "null", "-"]
    try:
        proc = run_hidden(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    values = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", proc.stderr)
    if not values:
        return None
    try:
        return float(values[-1])
    except ValueError:
        return None


def _loudness_gain(measured: Optional[float], target: float,
                   max_gain: float = 15.0) -> float:
    if measured is None:
        return 0.0
    return max(-max_gain, min(max_gain, target - measured))


def _resolve_loudness_mode(mode: Any, legacy_normalize: Any = None) -> str:
    """把配置解析成 ``standard`` / ``source`` / ``off``。

    - ``standard``（默认）：不参考原音轨，直接归一到标准响度；
    - ``source``：沿用旧行为，整轨对齐原音轨响度；
    - ``off``：不做任何响度处理。

    旧配置只有 ``dubbing.normalize_loudness`` 时按它映射（true→standard、
    false→off），避免升级后“看起来什么都没变”。
    """
    text = str(mode or "").strip().lower()
    aliases = {
        "standard": "standard", "auto": "standard", "normalize": "standard",
        "source": "source", "match_source": "source", "match-source": "source",
        "original": "source", "off": "off", "none": "off", "disabled": "off",
    }
    if text in aliases:
        return aliases[text]
    if legacy_normalize is not None:
        return "standard" if bool(legacy_normalize) else "off"
    return "standard"


def _clamp_loudness_target(value: Any) -> Optional[float]:
    """把配置里的目标响度转成合法 LUFS；``null`` / 不合法 / 非数字返回 None。"""
    try:
        lufs = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(lufs):
        return None
    return max(LOUDNESS_RANGE[0], min(LOUDNESS_RANGE[1], lufs))


def _loudness_target(mode: str, configured: Any,
                     source_lufs: Optional[float] = None) -> Optional[float]:
    """按模式决定最终目标响度。

    - ``standard``：只用配置值（缺省 -16 LUFS），**不看原音轨**；
    - ``source``：用原音轨测量值（``source_lufs``）；测不到时退回标准响度。
      这里故意忽略 ``configured``：设置页在 source 模式下会禁用“目标响度”，
      若还读它，禁用掉的控件就会悄悄盖掉“对齐原音”；
    - ``off``：返回 None，不做响度处理。
    """
    if mode == "off":
        return None
    if mode == "standard":
        return _clamp_loudness_target(configured) or STANDARD_LUFS
    if source_lufs is not None and source_lufs > LOUDNESS_GATE_FLOOR:
        clamped = _clamp_loudness_target(source_lufs)
        if clamped is not None:
            return clamped
    return STANDARD_LUFS


def _measure_clip_loudness(path: Path) -> Optional[float]:
    """测一条 TTS 片段的 integrated LUFS；过短片段先循环补齐再测。

    ffmpeg 的 ebur128 integrated 需要 ≥400ms 的 gated block，更短的输入会
    直接输出 -70 LUFS（绝对门限）。按这个值算增益会得到 +47dB，被 clamp 成
    +15dB——单字/双字配音因此成了整条音轨里最响的部分。循环拼接不改变这段
    语音的电平，却足够让 ebur128 给出可用结果，短句和长句才能落到同一响度。
    """
    try:
        info = sf.info(str(path))
        seconds = info.frames / max(1, info.samplerate)
    except Exception:  # noqa: BLE001 - 读不出时长就当最短处理
        seconds = 0.0
    temp: Optional[Path] = None
    try:
        target = Path(path)
        if seconds < LOUDNESS_LOOP_MIN_SECONDS:
            data, sample_rate = _read_samples(target)
            if len(data) == 0:
                return None
            repeats = max(1, min(64, int(np.ceil(
                LOUDNESS_LOOP_SECONDS / max(seconds, 0.02)))))
            temp = target.with_name(target.stem + "_lufs_loop.wav")
            sf.write(str(temp), np.tile(data, repeats), sample_rate)
            target = temp
        measured = _measure_loudness(target)
    finally:
        if temp is not None:
            try:
                temp.unlink()
            except OSError:
                pass
    # -70 LUFS 是 ebur128 的绝对门限，不是“这段很轻”：静音/过短都当没测到，
    # 不加增益（否则限幅器也救不回被 +15dB 顶爆的电平）。
    if measured is None or measured <= LOUDNESS_GATE_FLOOR:
        return None
    return measured


def _apply_track_gain(path: Path, gain_db: float) -> None:
    """整轨补增益并限幅；原地替换（先写临时文件，避免 ffmpeg 读写同一路径）。"""
    if abs(gain_db) < 0.05:
        return
    temp = path.with_name(path.stem + "_gain.wav")
    cmd = ["ffmpeg", "-y", "-i", str(path),
           "-filter:a", f"volume={gain_db:.2f}dB,{LIMITER}",
           "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(temp)]
    proc = run_hidden(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"配音整轨响度处理失败：{proc.stderr[-300:]}")
    os.replace(temp, path)


def _trim_edges(raw: Path, output: Path, lead_keep: float, trail_keep: float) -> float:
    """裁掉 TTS 首尾静音，只保留极短余量；返回裁剪后的时长。

    Ming 的每段合成都带 ~0.16s 首静音 + ~0.3s 尾静音。286 组累计能到 148s，
    既把配音整体推后，也让“开口”晚于字幕。裁掉后语音起点就是字幕起点。
    """
    data, sample_rate = _read_samples(raw)
    frame = max(1, int(sample_rate * 0.02))
    frames = len(data) // frame
    if frames <= 0:
        output.write_bytes(raw.read_bytes())
        return len(data) / max(1, sample_rate)
    rms = np.sqrt(np.mean(data[:frames * frame].reshape(frames, frame) ** 2, axis=1))
    peak = float(np.max(np.abs(data))) or 1e-9
    active = np.where(rms >= max(0.004, peak * 0.02))[0]
    if len(active) == 0:
        output.write_bytes(raw.read_bytes())
        return len(data) / max(1, sample_rate)
    lead = active[0] * frame
    trail = len(data) - (active[-1] + 1) * frame
    start = max(0, lead - int(lead_keep * sample_rate))
    end = min(len(data), len(data) - trail + int(trail_keep * sample_rate))
    if end - start < int(0.1 * sample_rate):
        output.write_bytes(raw.read_bytes())
        return len(data) / max(1, sample_rate)
    clipped = data[start:end].copy()
    fade = min(len(clipped) // 10, max(1, int(0.008 * sample_rate)))
    clipped[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
    clipped[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
    sf.write(str(output), clipped, sample_rate)
    return len(clipped) / max(1, sample_rate)


def _schedule_timing(groups: List[Dict[str, Any]], durations: List[float],
                     max_speedup: float, video_duration: float) -> List[Dict[str, Any]]:
    """按“下一句字幕起点”分配时间：每句在下一句出现前说完，避免误差累积。

    - 起点不早于字幕起点，也不早于上一句结束（不压音）；
    - 可用时间 = 下一句字幕起点 - 本句起点；不够才加速，上限 max_speedup；
    - 组间不再固定留 0.05s 缝——旧实现 286 组累计多出 14.3s。
    """
    scheduled: List[Dict[str, Any]] = []
    cursor = 0.0
    for index, group in enumerate(groups):
        nominal = float(group["start"])
        start = max(nominal, cursor)
        if index + 1 < len(groups):
            deadline = float(groups[index + 1]["start"])
        else:
            deadline = video_duration if video_duration > 0 else start + durations[index]
        if video_duration > 0:
            deadline = min(deadline, video_duration)
        available = max(0.05, deadline - start)
        ratio = min(max_speedup, max(1.0, durations[index] / available))
        fitted = durations[index] / ratio
        scheduled.append({
            "start": start,
            "end": start + fitted,
            "duration": fitted,
            "ratio": ratio,
            "drift": start - nominal,
        })
        cursor = start + fitted
    return scheduled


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


def _assemble(scheduled: List[Dict[str, Any]], sample_rate: int, path: Path,
              min_duration: float = 0.0) -> float:
    """将对齐后的配音片段按时间戳拼成整轨 WAV，并在末尾补齐静音至至少 min_duration。

    确保配音轨不短于视频时长（避免播放器在无配音尾段 seek 时因音轨 EOF 重置回开头），
    同时绝不截断超出 min_duration 的语音。
    """
    duration = max((float(item["end"]) for item in scheduled), default=0.0)
    target_duration = max(duration + 0.2, float(min_duration or 0.0))
    total = int(np.ceil(target_duration * sample_rate))
    buffer = np.zeros(total, dtype=np.float32)
    for item in scheduled:
        data, sr = _read_samples(Path(item["audio"]))
        if sr != sample_rate:
            # resample with ffmpeg to the target rate
            tmp = Path(item["audio"]).with_suffix(".resampled.wav")
            proc = run_hidden(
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


@dataclass(frozen=True)
class AudioTrack:
    """原视频里的一条音轨；`number` 从 1 开始，即播放器里的第几轨。"""

    number: int
    codec: str = ""
    channels: int = 0
    language: str = ""
    title: str = ""
    handler_name: str = ""
    default: bool = False


def _probe_audio_tracks(path: Path) -> List[AudioTrack]:
    """读取原视频的音轨列表，顺序与播放器里的音轨顺序一致。"""
    try:
        proc = run_hidden(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries",
             "stream=index,codec_name,channels:stream_tags=language,title"
             ",handler_name:stream_disposition=default",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError as error:
        raise RuntimeError("找不到 ffprobe，无法读取原视频音轨") from error
    if proc.returncode != 0:
        raise RuntimeError(f"读取原视频音轨失败：{proc.stderr.strip()[-300:]}")
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
    except ValueError as error:
        raise RuntimeError("读取原视频音轨失败：ffprobe 输出无法解析") from error
    tracks: List[AudioTrack] = []
    for number, stream in enumerate(streams, 1):
        tags = {str(key).lower(): str(value)
                for key, value in (stream.get("tags") or {}).items()}
        disposition = stream.get("disposition") or {}
        try:
            channels = int(stream.get("channels") or 0)
        except (TypeError, ValueError):
            channels = 0
        tracks.append(AudioTrack(
            number=number,
            codec=str(stream.get("codec_name") or ""),
            channels=channels,
            language=tags.get("language", ""),
            title=tags.get("title", ""),
            handler_name=tags.get("handler_name", ""),
            default=str(disposition.get("default") or "0") == "1",
        ))
    return tracks


def _as_track_number(value: Any, default: int) -> int:
    """把配置里的音轨号转成 ≥1 的整数；非法值回退到 default。"""
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else default


def _plan_track_layout(track_count: int, mode: str,
                       replace_track: Any = 2) -> Dict[str, Any]:
    """决定配音放在第几轨（从 1 开始）。

    - ``auto``：从第 2 轨起找第一个空位——原视频只有 1 条音轨时放第 2 轨；
      已有 N 条音轨时继续追加到第 N+1 轨，**不覆盖**任何原音轨；
    - ``replace``：替换第 ``replace_track`` 轨（默认 2），丢弃该轨内容；
      目标轨不存在时退回追加，并在 ``note`` 里说明。
    """
    count = max(0, int(track_count))
    wanted = _as_track_number(replace_track, 2)
    wanted_mode = str(mode or "auto").strip().lower()
    mode_name = "replace" if wanted_mode in ("replace", "overwrite") else "auto"
    if count <= 0:
        # 原视频没有音轨：配音只能当第 1 轨（不存在“第 2 轨空位”）
        return {"mode": mode_name, "slot": 1, "replaces": False,
                "dropped_track": None, "note": ""}
    if mode_name == "replace":
        if wanted > count:
            return {"mode": "replace", "slot": count + 1, "replaces": False,
                    "dropped_track": None,
                    "note": f"原视频只有 {count} 条音轨，没有第 {wanted} 轨；"
                            f"改为插入第 {count + 1} 轨"}
        return {"mode": "replace", "slot": wanted, "replaces": True,
                "dropped_track": wanted, "note": ""}
    return {"mode": "auto", "slot": count + 1, "replaces": False,
            "dropped_track": None, "note": ""}


def _plan_stream_order(tracks: List[AudioTrack],
                       plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按输出顺序列出每个音轨位置：原音轨或配音。"""
    slot = max(1, int(plan.get("slot", 1)))
    order: List[Dict[str, Any]] = [
        {"source": "original", "track": track} for track in tracks[: slot - 1]
    ]
    order.append({"source": "dub", "track": None})
    resume = slot if plan.get("replaces") else slot - 1
    order.extend({"source": "original", "track": track} for track in tracks[resume:])
    return order


def _mux_command(final_video: Path, dub_wav: Path, output: Path,
                 tracks: List[AudioTrack], plan: Dict[str, Any],
                 copy_audio: bool = True,
                 dub_min_duration: float = 0.0) -> List[str]:
    """按规划的音轨顺序拼 ffmpeg 命令；元数据/默认轨落在真正的配音轨上。"""
    order = _plan_stream_order(tracks, plan)
    dub_index = next(index for index, item in enumerate(order)
                     if item["source"] == "dub")
    originals = [index for index, item in enumerate(order)
                 if item["source"] == "original"]
    has_default_original = any(order[index]["track"].default for index in originals)

    cmd = ["ffmpeg", "-y", "-i", str(final_video), "-i", str(dub_wav),
           "-map", "0:v:0?"]
    for item in order:
        if item["source"] == "dub":
            cmd += ["-map", "1:a:0"]
        else:
            cmd += ["-map", f"0:a:{item['track'].number - 1}"]
    cmd += ["-c:v", "copy"]
    for index, item in enumerate(order):
        if item["source"] == "dub":
            cmd += [f"-c:a:{index}", "aac", f"-b:a:{index}", "192k"]
            if dub_min_duration and dub_min_duration > 0:
                cmd += [f"-filter:a:{index}", f"apad=whole_dur={float(dub_min_duration):.3f}"]
        elif copy_audio and item["track"].codec.lower() in MP4_AUDIO_CODECS:
            cmd += [f"-c:a:{index}", "copy"]
        else:
            # PCM/Vorbis/DTS 之类塞不进（或塞进去放不出）MP4，单轨转 AAC
            cmd += [f"-c:a:{index}", "aac", f"-b:a:{index}", "192k"]

    for index in originals:
        track = order[index]["track"]
        if track.language:
            cmd += [f"-metadata:s:a:{index}", f"language={track.language}"]
        if track.title:
            cmd += [f"-metadata:s:a:{index}", f"title={track.title}"]
        if track.handler_name:
            cmd += [f"-metadata:s:a:{index}", f"handler_name={track.handler_name}"]
        if has_default_original:
            disposition = "default" if track.default else "0"
        else:
            # 原音轨都没标默认时，保留第一条为默认，避免播放器随机挑轨
            disposition = "default" if index == originals[0] else "0"
        cmd += [f"-disposition:a:{index}", disposition]

    # 配音不抢占默认；除非原音轨被整条替换掉了（如替换第 1 轨）。
    # MP4 不保存 title，只能靠 handler_name 让播放器显示“中文配音”。
    cmd += [f"-metadata:s:a:{dub_index}", "title=中文配音",
            f"-metadata:s:a:{dub_index}", "handler_name=中文配音",
            f"-metadata:s:a:{dub_index}", "language=zho",
            f"-disposition:a:{dub_index}",
            "default" if not originals else "0",
            "-movflags", "+faststart",
            str(output)]
    return cmd


def _mux(final_video: Path, dub_wav: Path, output: Path,
         tracks: Optional[List[AudioTrack]] = None,
         plan: Optional[Dict[str, Any]] = None,
         dub_min_duration: float = 0.0) -> None:
    tracks = list(tracks or [])
    plan = plan or _plan_track_layout(len(tracks), "auto", 2)
    target_duration = float(dub_min_duration or 0.0)
    if target_duration <= 0 and final_video.is_file():
        target_duration = _media_duration(final_video)
    error = ""
    # 先尝试音轨直接 copy（不二次损失）；原音编码与 MP4 不兼容时整体转 AAC
    for copy_audio in (True, False):
        cmd = _mux_command(final_video, dub_wav, output, tracks, plan,
                           copy_audio, dub_min_duration=target_duration)
        proc = run_hidden(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        if proc.returncode == 0:
            return
        error = proc.stderr[-800:]
    raise RuntimeError(f"混流失败：{error}")


def run_dubbing_step(log: Callable[[str], None] = print) -> Optional[Path]:
    from core.step2_asr import find_media_file
    media, _ = find_media_file()
    return run_dubbing(Path(media), log=log)

def _audio_duration(path: Path) -> float:
    try:
        info = sf.info(str(path))
        return info.frames / max(1, info.samplerate)
    except Exception:  # noqa: BLE001
        return 0.0


def _tts_cache_key(text: str, voice_key: str) -> str:
    return hashlib.sha256(f"{voice_key}\n{text}".encode("utf-8")).hexdigest()


def _voice_cache_key(voice: Dict[str, Any], model: str) -> str:
    """TTS 缓存身份：模型 + 音色（ip/参考音频内容）+ 参考文本/任务。"""
    digest = hashlib.sha256()
    for part in ("ming", str(model), str(voice.get("ip") or ""),
                 str(voice.get("task") or ""), str(voice.get("text") or "")):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    audio = voice.get("audio")
    if audio:
        path = Path(audio)
        if path.is_file():
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
    return digest.hexdigest()


def _load_tts_manifest(cache_dir: Optional[Path], voice_key: str) -> Dict[str, Dict[str, Any]]:
    if not cache_dir:
        return {}
    path = Path(cache_dir) / "manifest.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if data.get("version") != 1 or data.get("voice_key") != voice_key:
        return {}
    entries: Dict[str, Dict[str, Any]] = {}
    for entry in data.get("entries") or []:
        key = str(entry.get("key") or "")
        clip = str(entry.get("clip") or "")
        if key and clip and (Path(cache_dir) / "clips" / clip).is_file():
            entries[key] = dict(entry)
    return entries


def _save_tts_manifest(directory: Path, voice_key: str,
                       entries: Dict[str, Dict[str, Any]]) -> None:
    payload = {
        "version": 1,
        "voice_key": voice_key,
        "entries": sorted(entries.values(), key=lambda item: item.get("key", "")),
    }
    path = Path(directory) / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：合成过程中随时会落盘，写到一半被崩溃打断也不能把旧 manifest 弄坏
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _store_cache_clip(directory: Path, key: str, source: Path) -> None:
    """把合成好的片段收进持久缓存（已存在则保留，内容由 voice_key+文本唯一确定）。"""
    target = Path(directory) / "clips" / f"{key}.wav"
    if target.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(source, target)
    except OSError:
        pass


def _load_tts_cache(cache_root: Path, cache_dir: Optional[Path],
                    voice_key: str) -> Dict[str, tuple]:
    """合并「持久缓存」和「上次结果目录」的 TTS manifest。

    返回 key -> (entry, 片段所在目录)。持久缓存优先，结果目录用于兼容旧版本
    只把 manifest 写进 details/dubbing 的情况。
    """
    merged: Dict[str, tuple] = {}
    roots = [Path(cache_root)]
    if cache_dir:
        roots.append(Path(cache_dir))
    for root in roots:
        for key, entry in _load_tts_manifest(root, voice_key).items():
            merged.setdefault(key, (entry, root))
    return merged


def _clean_char_count(text: str) -> int:
    return len(re.sub(r"\s+", "", str(text or "")))


class _RecentThroughputTracker:
    """线程安全的滑动窗口吞吐追踪器：用窗口墙钟跨度反映单卡/多卡合并吞吐（字/秒）。"""

    def __init__(self, total_chars: int, total_jobs: int) -> None:
        self._lock = threading.Lock()
        self._total_chars = max(0, int(total_chars))
        self._total_jobs = max(0, int(total_jobs))
        self._completed_jobs = 0
        self._completed_chars = 0
        self._events: deque[tuple[float, float, int]] = deque(maxlen=48)

    def record(self, chars: int, started_at: float, finished_at: float) -> tuple[int, int, float]:
        chars = max(0, int(chars))
        started_at = float(started_at)
        finished_at = max(started_at, float(finished_at))
        with self._lock:
            self._completed_jobs += 1
            self._completed_chars += chars
            self._events.append((started_at, finished_at, chars))
            rate = self._recent_rate_locked(now=finished_at)
            rem_chars = max(0, self._total_chars - self._completed_chars)
            return self._completed_jobs, rem_chars, rate

    def _recent_rate_locked(
        self,
        *,
        now: float,
        window_seconds: float = 90.0,
        min_samples: int = 2,
    ) -> float:
        if len(self._events) < min_samples:
            return 0.0
        cutoff = now - window_seconds
        recent = [ev for ev in self._events if ev[1] >= cutoff]
        if len(recent) < min_samples:
            recent = list(self._events)[-min_samples:]
        if len(recent) > 12:
            recent = recent[-12:]
        earliest = min(ev[0] for ev in recent)
        latest = max(ev[1] for ev in recent)
        span = max(0.5, latest - earliest)
        chars_sum = sum(ev[2] for ev in recent)
        if chars_sum <= 0:
            return 0.0
        return chars_sum / span

    def snapshot(self) -> tuple[int, int, int, float]:
        with self._lock:
            now = time.monotonic()
            rem = max(0, self._total_chars - self._completed_chars)
            rate = self._recent_rate_locked(now=now)
            return self._completed_jobs, self._completed_chars, rem, rate


def _merge_interval_seconds(intervals: List[tuple[float, float]]) -> float:
    """Return total wall-clock seconds covered by overlapping [start, end] intervals."""
    if not intervals:
        return 0.0
    ordered = sorted((float(s), max(float(s), float(e))) for s, e in intervals)
    total = 0.0
    cur_s, cur_e = ordered[0]
    for s, e in ordered[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    total += cur_e - cur_s
    return total


def _format_worker_label(worker_id: str) -> str:
    if worker_id == "local":
        return "本地"
    if worker_id.startswith("local-"):
        return f"本地-{worker_id[6:]}"
    return worker_id


def _synthesize_distributed(
    *,
    jobs: List[TTSJob],
    voice: Dict[str, Any],
    reference_text: str,
    use_local: bool,
    local_provider: Optional[MingProvider],
    colab_count: int,
    colab_variant: str,
    colab_accelerator: str,
    colab_shape: str,
    colab_git_url: str,
    colab_startup_timeout: float,
    colab_request_timeout: float,
    prefer_numeric_remote: bool,
    total_groups: int,
    initial_done: int,
    on_job_done: Callable[[TTSJob], None],
    log: Callable[[str], None],
    telemetry_out: Optional[Dict[str, Any]] = None,
    colab_config_loader: Optional[Callable[[], Dict[str, Any]]] = None,
    local_worker_factory: Optional[Callable[[str], MingProvider]] = None,
    local_workers_mode: str = "fixed",
    local_workers_target: int = 1,
    local_dynamic_scale: bool = False,
    local_max_workers: int = DEFAULT_MAX_AUTO_LOCAL_WORKERS,
    local_device: str = "cuda:0",
    local_model_path: str = "",
    local_variant: str = "0.5b",
    resource_probe: Optional[Callable[[], Optional[ResourceSnapshot]]] = None,
    autoscale_interval: float = 12.0,
    local_pool: Optional[LocalRuntimePool] = None,
    local_pool_signature: Optional[tuple] = None,
    low_vram_reserve: bool = False,
    max_clean_gpu_recovery_attempts: int = 4,
) -> tuple[int, Dict[str, int]]:
    """Run local and/or Colab TTS workers concurrently over a pull-based TTSScheduler."""
    log_lock = threading.Lock()

    def emit_log(msg: str) -> None:
        with log_lock:
            log(msg)

    cur_colab_count = max(0, int(colab_count))
    cur_colab_enabled = cur_colab_count > 0 or colab_config_loader is not None
    cur_colab_variant = colab_variant
    cur_colab_accelerator = colab_accelerator
    cur_colab_shape = colab_shape
    cur_colab_git_url = colab_git_url
    cur_colab_startup_timeout = colab_startup_timeout
    cur_colab_request_timeout = colab_request_timeout
    cur_prefer_numeric_remote = bool(prefer_numeric_remote) and cur_colab_enabled
    active_colab_sig = (
        cur_colab_variant,
        cur_colab_accelerator,
        cur_colab_shape,
        cur_colab_git_url,
    )

    scheduler = TTSScheduler(
        jobs,
        prefer_numeric_remote=cur_prefer_numeric_remote,
        log=emit_log,
    )

    use_local_factory = bool(use_local and local_worker_factory is not None)
    use_legacy_local = bool(use_local and not use_local_factory and local_provider is not None)
    if use_legacy_local:
        scheduler.register_worker("local", "local", "STARTING")

    job_chars_list = [_clean_char_count(job.text) for job in jobs]
    total_pending_chars = sum(job_chars_list)
    if use_local_factory:
        initial_local_hint = 1 if local_workers_mode == "auto" else max(1, int(local_workers_target or 1))
    elif use_legacy_local:
        initial_local_hint = 1
    else:
        initial_local_hint = 0
    expected_workers = initial_local_hint + (cur_colab_count if cur_colab_enabled else 0)
    tracker = _RecentThroughputTracker(total_pending_chars, len(jobs))
    local_tracker = _RecentThroughputTracker(total_pending_chars, len(jobs))
    telem_lock = threading.Lock()
    local_busy_intervals: List[tuple[float, float]] = []
    local_peak = {"value": 0}
    telem: Dict[str, Any] = {
        "local_boot_seconds": 0.0,
        "colab_boot_seconds": 0.0,
        "colab_cold_slots": 0,
        "local_synth_seconds": 0.0,
        "local_worker_seconds": 0.0,
        "local_synth_chars": 0,
        "local_synth_jobs": 0,
        "local_workers_peak": 0,
        "local_workers_mode": local_workers_mode,
        "remote_synth_seconds": 0.0,
        "remote_synth_chars": 0,
        "remote_synth_jobs": 0,
        "remote_gpu_stats": {},
        "pending_jobs": len(jobs),
        "pending_chars": total_pending_chars,
    }

    def active_worker_count() -> int:
        with scheduler._cond:  # noqa: SLF001
            return sum(
                1 for w in scheduler._workers.values()  # noqa: SLF001
                if w.get("state") in ("READY", "BUSY")
            )

    def report_progress_meta(phase: str) -> None:
        done_jobs, completed_chars, rem_chars, recent_rate = tracker.snapshot()
        fraction = min(0.99, (initial_done + done_jobs) / max(1, total_groups))
        active_now = active_worker_count()
        TaskRunner.report_subprogress(
            fraction,
            meta={
                "phase": phase,
                "pending_done": done_jobs,
                "pending_total": len(jobs),
                "completed_chars": completed_chars,
                "remaining_chars": rem_chars,
                "total_pending_chars": total_pending_chars,
                "recent_chars_per_sec": round(recent_rate, 3),
                "active_workers": active_now,
                "expected_workers": max(expected_workers, active_now),
                "cache_hits": initial_done,
            },
        )

    report_progress_meta("booting")

    sample_rates: List[int] = []
    sr_lock = threading.Lock()
    threads: List[threading.Thread] = []
    threads_lock = threading.Lock()

    def log_job_completed(
        worker_id: str,
        job: TTSJob,
        duration: float,
        *,
        elapsed: Optional[float] = None,
        infer_seconds: Optional[float] = None,
    ) -> None:
        done_now, remaining, worker_done = scheduler.progress_snapshot(worker_id)
        label = _format_worker_label(worker_id)
        grp = job.group_number or (job.index + 1)
        cache_note = f"（含缓存 {initial_done + done_now}/{total_groups}）" if initial_done > 0 else ""
        timing_note = ""
        if elapsed is not None and elapsed > 0:
            if not (worker_id == "local" or worker_id.startswith("local-")) and infer_seconds is not None and infer_seconds > 0:
                net = max(0.0, elapsed - infer_seconds)
                timing_note = f"｜耗时 {elapsed:.1f}s（推理 {infer_seconds:.1f}s / 传输 {net:.1f}s）"
            else:
                timing_note = f"｜耗时 {elapsed:.1f}s"
        emit_log(
            f"[{label}] 完成第 {grp} 组配音（{duration:.2f}s）{timing_note}｜"
            f"{label}已完成 {worker_done} 句，进度 {done_now}/{len(jobs)}，剩余 {remaining} 句{cache_note}"
        )

    probe_fn = resource_probe or (lambda: probe_gpu_metrics(local_device))
    measured_vram = (
        local_pool.get_measured_vram(local_pool_signature)
        if (local_pool is not None and local_pool_signature is not None)
        else None
    )
    per_worker_vram = (
        measured_vram
        if measured_vram is not None
        else estimate_worker_vram_mb(local_model_path, local_variant)
    )
    max_cap = max(1, int(local_max_workers if local_workers_mode == "auto" else max(1, local_workers_target)))
    autoscaler = LocalAutoscaler(
        per_worker_vram_mb=per_worker_vram,
        min_workers=1,
        max_workers=max_cap,
        low_vram_reserve=low_vram_reserve,
    )
    local_workers_lock = threading.Lock()
    local_boot_cond = threading.Condition(local_workers_lock)
    local_workers: Dict[str, Dict[str, Any]] = {}
    next_local_slot = {"value": 1}
    stop_scaler_event = threading.Event()
    local_standby_event = threading.Event()
    scaler_wake_event = threading.Event()
    recovery_state: Dict[str, Any] = {
        "consecutive_clean_faults": 0,
        "disable_cuda_graph": False,
        "recovered_once": False,
    }
    scaler_thread: Optional[threading.Thread] = None

    def _force_close_provider(target_provider: Any) -> None:
        if target_provider is None:
            return
        if hasattr(target_provider, "_poisoned"):
            target_provider._poisoned = True
        try:
            target_provider.close(timeout=1.0, force=True)
        except TypeError:
            try:
                target_provider.close()
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

    def _handle_local_gpu_fault(
        *,
        wid: str,
        label: str,
        provider: Any,
        entry: Optional[Dict[str, Any]],
        exc: Exception,
        job_index: Optional[int],
        job_output_path: Optional[Path],
    ) -> None:
        if job_output_path is not None:
            try:
                job_output_path.unlink(missing_ok=True)
            except OSError:
                pass
        _force_close_provider(provider)
        if local_pool is not None:
            local_pool.unregister_active(provider)

        err_msg = str(exc)
        fatal_cuda = is_cuda_fatal_error(err_msg)

        if job_index is not None:
            scheduler.requeue_on_infra_error(wid, job_index, err_msg)

        with local_workers_lock:
            if entry is not None:
                entry["state"] = "DEAD"
            remaining_local = sum(
                1 for e in local_workers.values()
                if e.get("state") in ("STARTING", "READY", "BUSY")
                and not e["retire_event"].is_set()
            )
            local_boot_cond.notify_all()
        scheduler.set_worker_state(wid, "DEAD")

        new_cap = autoscaler.record_gpu_fault(
            remaining_local + 1,
            kind=("cuda_fatal" if fatal_cuda else "oom"),
        )
        kind_label = "CUDA 上下文异常" if fatal_cuda else "显存不足（OOM）"
        has_more_jobs = scheduler.has_unfinished_jobs()

        if remaining_local > 0:
            emit_log(
                f"[{label}] 触发{kind_label}，已立即销毁该 worker 并释放显存"
                f"（本地并发上限暂降至 {new_cap}），任务已无损重派"
            )
            should_probe_shed = (
                local_workers_mode == "auto"
                or local_dynamic_scale
                or resource_probe is not None
                or fatal_cuda
            )
            if should_probe_shed:
                snap = probe_fn()
                if snap is not None:
                    allow_zero = bool(
                        use_local_factory
                        and snap.vram_free_mb < max(autoscaler.vram_critical_mb, 512.0)
                    )
                    shed = autoscaler.compute_shed_count(
                        snap, remaining_local, allow_zero=allow_zero
                    )
                    for _ in range(shed):
                        if not retire_one_local_worker(
                            f"突发 GPU 压力（空闲显存 {snap.vram_free_mb / 1024.0:.1f} GB），主动释放本地 worker",
                            allow_zero=allow_zero,
                        ):
                            break
            with local_workers_lock:
                still_alive = any(
                    e.get("state") in ("STARTING", "READY", "BUSY")
                    and not e["retire_event"].is_set()
                    for e in local_workers.values()
                )
            if not still_alive and use_local_factory and has_more_jobs:
                local_standby_event.set()
                scaler_wake_event.set()
            return

        # No local worker remains active.
        if not use_local_factory:
            emit_log(f"[{label}] {kind_label}：{err_msg}")
            if not scheduler.any_local_alive() and not scheduler.any_remote_alive():
                scheduler.abort(RuntimeError(f"本地配音引擎失败：{err_msg}"))
            return

        if not has_more_jobs:
            return

        snap_now = probe_fn()
        need_mb = (
            autoscaler.per_worker_vram_mb + autoscaler.recovery_vram_reserve_mb(snap_now.vram_total_mb)
            if snap_now is not None
            else 0.0
        )
        vram_tight = snap_now is not None and snap_now.vram_free_mb < need_mb
        with local_workers_lock:
            if not vram_tight:
                recovery_state["consecutive_clean_faults"] += 1
                clean_faults = int(recovery_state["consecutive_clean_faults"])
                if fatal_cuda and clean_faults >= 2 and not recovery_state["disable_cuda_graph"]:
                    recovery_state["disable_cuda_graph"] = True
                    emit_log(
                        "[本地调度] 连续发生 CUDA 上下文异常，后续恢复将临时关闭 CUDA Graph 以提升稳定性"
                    )
            else:
                clean_faults = 0

        if not vram_tight and clean_faults > max(1, int(max_clean_gpu_recovery_attempts)):
            if not scheduler.any_remote_alive():
                scheduler.abort(RuntimeError(f"本地 GPU 连续异常且无法恢复：{err_msg}"))
            else:
                emit_log(
                    f"[{label}] 本地 GPU 连续异常 {clean_faults} 次，暂时停用本地算力，交由 Colab 完成剩余任务"
                )
            return

        local_standby_event.set()
        scaler_wake_event.set()
        if scheduler.any_remote_alive():
            emit_log(
                f"[{label}] 触发{kind_label}，已释放全部本地 worker 腾出 GPU 资源；"
                "当前由 Colab 继续合成，待 GPU 资源空闲后自动恢复本地 worker"
            )
        elif vram_tight and snap_now is not None:
            emit_log(
                f"[{label}] 检测到 GPU 资源紧张（空闲显存 {snap_now.vram_free_mb / 1024.0:.1f}/"
                f"{snap_now.vram_total_mb / 1024.0:.1f} GB），已主动让出全部本地 worker，"
                "待资源空闲后自动恢复并重跑任务"
            )
        else:
            emit_log(
                f"[{label}] 触发{kind_label}，已清理坏上下文并释放显存，正在自动重建本地 worker 重试"
            )

    def _run_one_local_worker(
        wid: str,
        provider: MingProvider,
        retire_event: threading.Event,
        entry: Optional[Dict[str, Any]] = None,
    ) -> None:
        label = _format_worker_label(wid)
        worker_gpu_faulted = False
        if use_local_factory and hasattr(provider, "defer_cuda_error_recovery"):
            provider.defer_cuda_error_recovery = True
        if local_pool is not None:
            local_pool.register_active(provider)
        try:
            eu.check_cancel()
            already_running = bool(
                getattr(provider, "process", None) is not None and provider.process.poll() is None
            ) or bool(getattr(provider, "is_alive", lambda: False)())
            before_snap = (
                probe_fn()
                if (local_workers_mode == "auto" and use_local_factory and not already_running)
                else None
            )
            boot_t0 = time.monotonic()
            provider.start()
            boot_dt = max(0.0, time.monotonic() - boot_t0)
            with telem_lock:
                telem["local_boot_seconds"] = round(max(telem["local_boot_seconds"], boot_dt), 3)
            if before_snap is not None:
                after_snap = probe_fn()
                if after_snap is not None:
                    delta_mb = after_snap.vram_used_mb - before_snap.vram_used_mb
                    if delta_mb >= 1000.0:
                        autoscaler.update_measured_worker_vram(delta_mb)
                        if local_pool is not None and local_pool_signature is not None:
                            local_pool.record_measured_vram(local_pool_signature, delta_mb)
            with sr_lock:
                sample_rates.append(getattr(provider, "sample_rate", 44100) or 44100)
            with local_workers_lock:
                if entry is not None:
                    entry["state"] = "READY"
                live_cnt = sum(
                    1 for e in local_workers.values()
                    if e.get("state") in ("READY", "BUSY")
                ) if local_workers else 1
                local_peak["value"] = max(local_peak["value"], live_cnt)
                local_boot_cond.notify_all()
            scheduler.set_worker_state(wid, "READY")
            if cur_colab_enabled:
                emit_log(f"[{label}] 本地算力就绪，开始优先处理普通配音任务（与 Colab 部署并行）")
            else:
                emit_log(f"[{label}] 本地算力就绪，开始合成配音")
            while True:
                if retire_event.is_set():
                    break
                job = scheduler.claim_next(
                    wid,
                    "local",
                    cancel_check=eu.check_cancel,
                    stop_check=retire_event.is_set,
                )
                if job is None:
                    break
                with local_workers_lock:
                    if entry is not None:
                        entry["state"] = "BUSY"
                scheduler.set_worker_state(wid, "BUSY")
                try:
                    t0 = time.monotonic()
                    duration = provider.synthesize_with_retry(
                        job.text,
                        Path(voice["audio"]) if voice.get("audio") else None,
                        reference_text,
                        job.output_path,
                        task=voice.get("task", "TTS"),
                        ip=voice.get("ip") or None,
                    )
                    if duration > max(10.0, job.window * 3.0):
                        emit_log(f"[{label}] 配音 {job.index + 1} 时长异常（{duration:.1f}s），重试一次")
                        duration = provider.synthesize_with_retry(
                            job.text,
                            Path(voice["audio"]) if voice.get("audio") else None,
                            reference_text,
                            job.output_path,
                            task=voice.get("task", "TTS"),
                            ip=voice.get("ip") or None,
                        )
                        if duration > max(10.0, job.window * 3.0):
                            scheduler.report_failure(
                                wid,
                                job.index,
                                f"配音时长异常：{duration:.1f}s（字幕窗口 {job.window:.1f}s）",
                                retryable=False,
                            )
                            break
                    try:
                        valid_file = (
                            duration > 0
                            and job.output_path.is_file()
                            and job.output_path.stat().st_size > 0
                        )
                    except OSError:
                        valid_file = False
                    if not valid_file:
                        try:
                            job.output_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise TTSError("生成的配音音频为空或损坏")
                    t1 = time.monotonic()
                    job.duration = float(duration)
                    on_job_done(job)
                    scheduler.report_success(wid, job.index, duration)
                    with local_workers_lock:
                        recovery_state["consecutive_clean_faults"] = 0
                    if not scheduler.has_unfinished_jobs():
                        scaler_wake_event.set()
                    log_job_completed(wid, job, duration, elapsed=max(0.0, t1 - t0))
                    jchars = job_chars_list[job.index] if job.index < len(job_chars_list) else _clean_char_count(job.text)
                    with telem_lock:
                        local_busy_intervals.append((t0, t1))
                        telem["local_synth_chars"] += jchars
                        telem["local_synth_jobs"] += 1
                    local_tracker.record(jchars, t0, t1)
                    tracker.record(jchars, t0, t1)
                    report_progress_meta("synthesizing")
                except StopTask as exc:
                    scheduler.abort(exc)
                    break
                except Exception as exc:  # noqa: BLE001
                    if is_gpu_error(str(exc)):
                        worker_gpu_faulted = True
                        _handle_local_gpu_fault(
                            wid=wid,
                            label=label,
                            provider=provider,
                            entry=entry,
                            exc=exc,
                            job_index=job.index,
                            job_output_path=job.output_path,
                        )
                        break
                    emit_log(f"[{label}] 第 {job.index + 1} 组失败：{exc}")
                    retryable = isinstance(exc, TTSError)
                    scheduler.report_failure(wid, job.index, str(exc), retryable=retryable)
                    if not retryable:
                        break
                finally:
                    with local_workers_lock:
                        if entry is not None and entry.get("state") == "BUSY":
                            entry["state"] = "READY"
                    if scheduler._workers.get(wid, {}).get("state") == "BUSY":  # noqa: SLF001
                        scheduler.set_worker_state(wid, "READY")
            with local_workers_lock:
                if entry is not None and entry.get("state") in ("STARTING", "READY", "BUSY"):
                    entry["state"] = "RETIRED"
            if scheduler._workers.get(wid, {}).get("state") in ("STARTING", "READY", "BUSY"):  # noqa: SLF001
                scheduler.set_worker_state(wid, "RETIRED")
        except StopTask as exc:
            scheduler.abort(exc)
        except Exception as exc:  # noqa: BLE001
            if is_gpu_error(str(exc)):
                worker_gpu_faulted = True
                _handle_local_gpu_fault(
                    wid=wid,
                    label=label,
                    provider=provider,
                    entry=entry,
                    exc=exc,
                    job_index=None,
                    job_output_path=None,
                )
            else:
                emit_log(f"[{label}] 本地配音引擎异常：{exc}")
                with local_workers_lock:
                    if entry is not None:
                        entry["state"] = "DEAD"
                    local_boot_cond.notify_all()
                scheduler.set_worker_state(wid, "DEAD")
                if not scheduler.any_local_alive() and not scheduler.any_remote_alive():
                    scheduler.abort(RuntimeError(f"本地配音引擎失败：{exc}"))
        finally:
            sig_matches = (
                local_pool_signature is None
                or len(local_pool_signature) < 5
                or bool(getattr(provider, "cuda_graph", local_pool_signature[4])) == bool(local_pool_signature[4])
            )
            park_warm = (
                local_pool is not None
                and local_pool_signature is not None
                and sig_matches
                and not retire_event.is_set()
                and not worker_gpu_faulted
                and (entry is None or entry.get("state") != "DEAD")
                and not getattr(provider, "_poisoned", False)
                and not getattr(provider, "_crashed", False)
                and not isinstance(scheduler.fatal_error, StopTask)
            )
            if park_warm:
                kept = local_pool.checkin(local_pool_signature, [provider])
                if kept == 0:
                    _force_close_provider(provider)
            else:
                _force_close_provider(provider)
            if local_pool is not None:
                local_pool.unregister_active(provider)
            scheduler.notify_all()

    def spawn_local_worker(
        forced_id: Optional[str] = None,
        existing_provider: Optional[MingProvider] = None,
    ) -> threading.Thread:
        assert local_worker_factory is not None
        with local_workers_lock:
            parsed_slot = None
            if forced_id and forced_id.startswith("local-"):
                try:
                    parsed_slot = int(forced_id[6:])
                except ValueError:
                    parsed_slot = None
            if parsed_slot is not None and parsed_slot >= 1:
                slot_num = parsed_slot
                next_local_slot["value"] = max(next_local_slot["value"], slot_num + 1)
            else:
                slot_num = next_local_slot["value"]
                next_local_slot["value"] += 1
            wid = forced_id or f"local-{slot_num}"
            retire_event = threading.Event()
            if existing_provider is not None:
                provider = existing_provider
                if hasattr(provider, "log"):
                    provider.log = emit_log
            else:
                provider = local_worker_factory(wid)
                if recovery_state["disable_cuda_graph"] and hasattr(provider, "cuda_graph"):
                    provider.cuda_graph = False
            entry: Dict[str, Any] = {
                "slot": slot_num,
                "provider": provider,
                "thread": None,
                "retire_event": retire_event,
                "state": "STARTING",
            }
            local_workers[wid] = entry
        scheduler.clear_worker_failures(wid)
        scheduler.register_worker(wid, "local", "STARTING")
        thread = threading.Thread(
            target=_run_one_local_worker,
            args=(wid, provider, retire_event, entry),
            name=f"tts-{wid}",
            daemon=True,
        )
        with local_workers_lock:
            entry["thread"] = thread
        with threads_lock:
            threads.append(thread)
        thread.start()
        return thread

    def retire_one_local_worker(reason: str, *, allow_zero: bool = False) -> bool:
        chosen_wid = ""
        chosen_slot = 0
        min_keep = 0 if allow_zero else 1
        with local_workers_lock:
            candidates = [
                (wid, e)
                for wid, e in local_workers.items()
                if e.get("state") in ("STARTING", "READY", "BUSY")
                and not e["retire_event"].is_set()
            ]
            if len(candidates) <= min_keep:
                return False
            candidates.sort(
                key=lambda item: (
                    0 if item[1].get("state") == "READY" else (1 if item[1].get("state") == "BUSY" else 2),
                    -int(item[1].get("slot") or 0),
                )
            )
            chosen_wid, chosen_entry = candidates[0]
            chosen_slot = int(chosen_entry.get("slot") or 0)
            chosen_entry["retire_event"].set()
        scheduler.notify_all()
        label = f"本地-{chosen_slot}" if chosen_wid.startswith("local-") else _format_worker_label(chosen_wid)
        emit_log(f"[{label}] 动态缩容：{reason}")
        return True

    warm_started = 0

    def run_local_scaler() -> None:
        nonlocal expected_workers
        try:
            try:
                detect_and_reclaim_main_process_vram(
                    threshold_mb=128.0,
                    log=emit_log,
                    reason="配音启动前显存检测",
                )
            except Exception:  # noqa: BLE001
                pass
            if local_workers_mode == "auto":
                snap = probe_fn()
                _, local_pending = scheduler.pending_stats()
                if warm_started == 0:
                    initial_target, rec_reason = recommend_local_workers(
                        snap,
                        pending_jobs=local_pending,
                        per_worker_vram_mb=per_worker_vram,
                        max_workers=max_cap,
                        low_vram_reserve=low_vram_reserve,
                    )
                    emit_log(f"[本地调度] {rec_reason}")
                else:
                    if snap is not None:
                        vram_reserve = compute_vram_reserve_mb(
                            snap.vram_total_mb, low_reserve=low_vram_reserve
                        )
                        usable_extra = max(0.0, snap.vram_free_mb - vram_reserve)
                        extra_vram = int(usable_extra // max(1500.0, autoscaler.per_worker_vram_mb))
                        extra_ram = (
                            max_cap
                            if snap.ram_avail_mb <= 0
                            else int(max(0.0, snap.ram_avail_mb - 3072.0) // 2500.0)
                        )
                        by_jobs = 1 if local_pending <= 3 else max(1, local_pending // 3)
                        by_temp = 1 if snap.temp_c >= 80.0 else (2 if snap.temp_c >= 75.0 else max_cap)
                        initial_target = max(
                            warm_started,
                            min(
                                max_cap,
                                warm_started + min(extra_vram, extra_ram),
                                max(warm_started, min(by_jobs, by_temp)),
                            ),
                        )
                        if initial_target > warm_started:
                            emit_log(
                                f"[本地调度] 复用 {warm_started} 个热 worker，空闲显存 "
                                f"{snap.vram_free_mb / 1024.0:.1f}/{snap.vram_total_mb / 1024.0:.1f} GB"
                                f"（单实例 {autoscaler.per_worker_vram_mb / 1024.0:.1f} GB），"
                                f"补齐至 {initial_target} 个本地并发 worker"
                            )
                    else:
                        initial_target = warm_started
            else:
                initial_target = max(1, int(local_workers_target or 1))
            expected_workers = max(warm_started, initial_target) + (cur_colab_count if cur_colab_enabled else 0)

            start_slot = max(2, warm_started + 1)
            for slot_idx in range(start_slot, initial_target + 1):
                # Stagger startup: wait until previous local worker finishes loading weights
                with local_boot_cond:
                    while (
                        not stop_scaler_event.is_set()
                        and not local_standby_event.is_set()
                        and scheduler.has_unfinished_jobs()
                    ):
                        any_booting = any(
                            e.get("state") == "STARTING" for e in local_workers.values()
                        )
                        any_alive = any(
                            e.get("state") in ("STARTING", "READY", "BUSY")
                            for e in local_workers.values()
                        )
                        if not any_alive or not any_booting:
                            break
                        local_boot_cond.wait(timeout=0.05)
                if stop_scaler_event.is_set() or local_standby_event.is_set() or not scheduler.has_unfinished_jobs():
                    break
                with local_workers_lock:
                    alive_now = sum(
                        1 for e in local_workers.values()
                        if e.get("state") in ("STARTING", "READY", "BUSY")
                    )
                if alive_now <= 0:
                    break
                _, local_pending = scheduler.pending_stats()
                if local_pending < slot_idx:
                    break
                if local_workers_mode == "auto":
                    if slot_idx > autoscaler.effective_max_workers:
                        break
                    snap2 = probe_fn()
                    if snap2 is not None:
                        vram_reserve = compute_vram_reserve_mb(
                            snap2.vram_total_mb, low_reserve=low_vram_reserve
                        )
                        if snap2.vram_free_mb < (autoscaler.per_worker_vram_mb + vram_reserve) or snap2.temp_c >= 80.0:
                            emit_log(
                                f"[本地调度] 当前空闲显存 {snap2.vram_free_mb / 1024.0:.1f} GB / "
                                f"温度 {snap2.temp_c:.0f}°C，不再继续拉起第 {slot_idx} 个 worker"
                            )
                            break
                spawn_local_worker()

            last_standby_log_at = -1e9
            while not stop_scaler_event.is_set() and scheduler.has_unfinished_jobs():
                with local_workers_lock:
                    need_fixed_topup = (
                        local_workers_mode != "auto"
                        and recovery_state["recovered_once"]
                        and sum(
                            1 for e in local_workers.values()
                            if e.get("state") in ("STARTING", "READY", "BUSY")
                            and not e["retire_event"].is_set()
                        ) < min(max(1, int(local_workers_target or 1)), autoscaler.effective_max_workers)
                    )
                if not (
                    (local_workers_mode == "auto" and local_dynamic_scale)
                    or local_standby_event.is_set()
                    or need_fixed_topup
                ):
                    scaler_wake_event.wait(timeout=0.5)
                    scaler_wake_event.clear()
                    continue

                if local_standby_event.is_set():
                    wait_seconds = min(max(0.05, float(autoscale_interval)), 5.0)
                else:
                    wait_seconds = max(0.05, float(autoscale_interval))
                deadline = time.monotonic() + wait_seconds
                while (
                    not stop_scaler_event.is_set()
                    and not scaler_wake_event.is_set()
                    and scheduler.has_unfinished_jobs()
                ):
                    remaining_wait = deadline - time.monotonic()
                    if remaining_wait <= 0:
                        break
                    scaler_wake_event.wait(min(0.25, remaining_wait))
                scaler_wake_event.clear()
                if stop_scaler_event.is_set() or not scheduler.has_unfinished_jobs():
                    break

                with local_workers_lock:
                    active_cnt = sum(
                        1 for e in local_workers.values()
                        if e.get("state") in ("STARTING", "READY", "BUSY")
                        and not e["retire_event"].is_set()
                    )
                    booting_cnt = sum(
                        1 for e in local_workers.values()
                        if e.get("state") == "STARTING"
                    )

                if active_cnt <= 0:
                    if not local_standby_event.is_set():
                        break
                    snap = probe_fn()
                    if snap is not None and snap.vram_free_mb < (
                        autoscaler.per_worker_vram_mb + autoscaler.recovery_vram_reserve_mb(snap.vram_total_mb)
                    ):
                        try:
                            reclaimed = detect_and_reclaim_main_process_vram(
                                threshold_mb=256.0,
                                log=emit_log,
                                reason="GPU 待机恢复前主进程显存回收",
                            )
                        except Exception:  # noqa: BLE001
                            reclaimed = 0.0
                        if reclaimed > 0.0:
                            snap = probe_fn()
                    if snap is not None:
                        ok, msg = autoscaler.evaluate_standby_recovery(snap)
                        if ok:
                            local_standby_event.clear()
                            with local_workers_lock:
                                recovery_state["recovered_once"] = True
                            emit_log(f"[本地调度] {msg}")
                            spawn_local_worker()
                        elif msg and (time.monotonic() - last_standby_log_at) >= 30.0:
                            last_standby_log_at = time.monotonic()
                            emit_log(f"[本地调度] 等待 GPU 资源空闲恢复（{msg}）…")
                    else:
                        with local_workers_lock:
                            clean_faults = int(recovery_state["consecutive_clean_faults"])
                        if clean_faults <= max(1, int(max_clean_gpu_recovery_attempts)):
                            local_standby_event.clear()
                            with local_workers_lock:
                                recovery_state["recovered_once"] = True
                            emit_log("[本地调度] 尝试重建本地配音 worker 恢复合成…")
                            spawn_local_worker()
                        elif not scheduler.any_remote_alive():
                            scheduler.abort(RuntimeError("本地 GPU 连续异常且无法恢复"))
                            break
                    continue

                if local_workers_mode != "auto":
                    if (
                        recovery_state["recovered_once"]
                        and booting_cnt == 0
                        and active_cnt < min(max(1, int(local_workers_target or 1)), autoscaler.effective_max_workers)
                    ):
                        snap = probe_fn()
                        if snap is not None:
                            need_mb = autoscaler.per_worker_vram_mb + autoscaler.recovery_vram_reserve_mb(
                                snap.vram_total_mb
                            )
                            if snap.vram_free_mb >= need_mb and snap.temp_c < 75.0:
                                emit_log(
                                    f"[本地调度] GPU 资源充足（空闲显存 {snap.vram_free_mb / 1024.0:.1f} GB），"
                                    f"恢复并发拉起第 {active_cnt + 1} 个本地 worker"
                                )
                                spawn_local_worker()
                        else:
                            with local_workers_lock:
                                clean_faults = int(recovery_state["consecutive_clean_faults"])
                            if clean_faults == 0:
                                spawn_local_worker()
                    continue

                if not local_dynamic_scale:
                    continue

                _, local_pending = scheduler.pending_stats()
                _, _, _, local_rate = local_tracker.snapshot()
                snap = probe_fn()
                if snap is not None and snap.vram_free_mb < (autoscaler.per_worker_vram_mb + autoscaler.vram_reserve_mb):
                    try:
                        reclaimed = detect_and_reclaim_main_process_vram(
                            threshold_mb=256.0,
                            log=emit_log,
                            reason="配音动态扩容显存回收",
                        )
                    except Exception:  # noqa: BLE001
                        reclaimed = 0.0
                    if reclaimed > 0.0:
                        snap = probe_fn()
                decision = autoscaler.evaluate(
                    snap,
                    active_workers=active_cnt,
                    booting_workers=booting_cnt,
                    pending_local_jobs=local_pending,
                    local_chars_per_sec=local_rate,
                )
                if decision.action == "scale_up":
                    emit_log(f"[本地调度] {decision.reason}")
                    spawn_local_worker()
                elif decision.action == "scale_down":
                    for _ in range(max(1, int(decision.delta or 1))):
                        if not retire_one_local_worker(decision.reason):
                            break
        except Exception as exc:  # noqa: BLE001
            emit_log(f"[本地调度] 动态扩缩容线程异常：{exc}")

    pool = None
    if cur_colab_enabled:
        from .colab_pool import get_colab_pool

        pool = get_colab_pool()
    active_remote_slots: Dict[str, tuple[Any, threading.Thread]] = {}
    colab_acquire_thread: Optional[threading.Thread] = None

    def prune_and_alive_remote_ids() -> set[str]:
        with threads_lock:
            dead_ids = [
                wid
                for wid, (slot_obj, thread_obj) in active_remote_slots.items()
                if not thread_obj.is_alive()
                or getattr(slot_obj, "status", "ready") in ("error", "released")
            ]
            for wid in dead_ids:
                active_remote_slots.pop(wid, None)
            return set(active_remote_slots.keys())

    def spawn_remote_worker(
        slot,
        *,
        pre_warm_ids: Optional[set[str]] = None,
        acquire_t0: Optional[float] = None,
    ) -> None:
        wid = slot.slot_id
        with threads_lock:
            existing = active_remote_slots.get(wid)
            if existing is not None and existing[0] is slot and existing[1].is_alive():
                return

        gpu_key = str(getattr(slot, "gpu_name", "") or getattr(slot, "accelerator", "") or cur_colab_accelerator or "GPU").upper()
        if wid not in (pre_warm_ids or set()):
            slot_boot = float(getattr(slot, "last_boot_seconds", 0.0) or 0.0)
            if slot_boot <= 0.0 and acquire_t0 is not None:
                slot_boot = max(0.0, time.monotonic() - acquire_t0)
            with telem_lock:
                telem["colab_cold_slots"] += 1
                telem["colab_boot_seconds"] = round(max(telem["colab_boot_seconds"], slot_boot), 3)
        with sr_lock:
            sample_rates.append(slot.sample_rate or 44100)
        scheduler.clear_worker_failures(wid)
        scheduler.register_worker(wid, "remote", "READY")

        def run_remote() -> None:
            my_slot = slot
            consecutive_failures = 0

            def is_current_slot() -> bool:
                with threads_lock:
                    entry = active_remote_slots.get(wid)
                    return entry is not None and entry[0] is my_slot

            try:
                while True:
                    if getattr(my_slot, "status", "ready") in ("error", "released"):
                        if is_current_slot():
                            scheduler.set_worker_state(wid, "DEAD")
                        break
                    job = scheduler.claim_next(wid, "remote", cancel_check=eu.check_cancel)
                    if job is None:
                        break
                    if getattr(my_slot, "status", "ready") in ("error", "released"):
                        scheduler.release_job(wid, job.index)
                        if is_current_slot():
                            scheduler.set_worker_state(wid, "DEAD")
                        break
                    scheduler.set_worker_state(wid, "BUSY")
                    try:
                        t0 = time.monotonic()
                        duration = my_slot.synthesize(
                            job.text,
                            voice,
                            job.output_path,
                            cancel_check=eu.check_cancel,
                        )
                        if duration > max(10.0, job.window * 3.0):
                            emit_log(f"[{wid}] 配音 {job.index + 1} 时长异常（{duration:.1f}s），重试一次")
                            duration = my_slot.synthesize(
                                job.text,
                                voice,
                                job.output_path,
                                cancel_check=eu.check_cancel,
                            )
                            if duration > max(10.0, job.window * 3.0):
                                scheduler.report_failure(
                                    wid,
                                    job.index,
                                    f"配音时长异常：{duration:.1f}s（字幕窗口 {job.window:.1f}s）",
                                    retryable=False,
                                )
                                break
                        t1 = time.monotonic()
                        dt = max(0.0, t1 - t0)
                        job.duration = float(duration)
                        on_job_done(job)
                        scheduler.report_success(wid, job.index, duration)
                        log_job_completed(
                            wid,
                            job,
                            duration,
                            elapsed=dt,
                            infer_seconds=getattr(my_slot, "last_infer_seconds", None),
                        )
                        consecutive_failures = 0
                        jchars = job_chars_list[job.index] if job.index < len(job_chars_list) else _clean_char_count(job.text)
                        with telem_lock:
                            telem["remote_synth_seconds"] = round(telem["remote_synth_seconds"] + dt, 3)
                            telem["remote_synth_chars"] += jchars
                            telem["remote_synth_jobs"] += 1
                            gstat = telem["remote_gpu_stats"].setdefault(
                                gpu_key, {"seconds": 0.0, "chars": 0, "jobs": 0}
                            )
                            gstat["seconds"] = round(float(gstat["seconds"]) + dt, 3)
                            gstat["chars"] = int(gstat["chars"]) + jchars
                            gstat["jobs"] = int(gstat["jobs"]) + 1
                        tracker.record(jchars, t0, t1)
                        report_progress_meta("synthesizing")
                    except StopTask as exc:
                        scheduler.abort(exc)
                        break
                    except Exception as exc:  # noqa: BLE001
                        consecutive_failures += 1
                        emit_log(f"[{wid}] 第 {job.index + 1} 组失败：{exc}")
                        scheduler.report_failure(wid, job.index, str(exc), retryable=True)
                        if getattr(my_slot, "status", "ready") in ("error", "released") or consecutive_failures >= 3:
                            if getattr(my_slot, "status", "ready") not in ("error", "released"):
                                emit_log(
                                    f"[{wid}] 连续 {consecutive_failures} 句合成失败，"
                                    "停用该远程实例并交由其余算力处理"
                                )
                                my_slot.status = "error"
                            if is_current_slot():
                                scheduler.set_worker_state(wid, "DEAD")
                            break
                    finally:
                        if getattr(my_slot, "status", "ready") not in ("error", "released") and is_current_slot():
                            scheduler.set_worker_state(wid, "READY")
            except StopTask as exc:
                scheduler.abort(exc)
            except Exception as exc:  # noqa: BLE001
                emit_log(f"[{wid}] 远端 worker 异常：{exc}")
                if is_current_slot():
                    scheduler.set_worker_state(wid, "DEAD")
            finally:
                with threads_lock:
                    entry = active_remote_slots.get(wid)
                    if entry is not None and entry[0] is my_slot:
                        active_remote_slots.pop(wid, None)

        thread = threading.Thread(target=run_remote, name=f"tts-{wid}", daemon=True)
        with threads_lock:
            active_remote_slots[wid] = (slot, thread)
            threads.append(thread)
        thread.start()
        report_progress_meta("synthesizing")

    def on_remote_failed(slot_id: str, exc: Exception) -> None:
        if slot_id not in prune_and_alive_remote_ids():
            scheduler.set_worker_state(slot_id, "DEAD")
        if not use_local:
            # In colab_only mode, if all remote slots died, abort with the first error.
            with scheduler._cond:  # noqa: SLF001
                if not scheduler._any_remote_alive_locked():  # noqa: SLF001
                    scheduler.abort(RuntimeError(f"Colab 实例启动失败：{exc}"))

    def launch_colab_acquire(*, is_recovery: bool = False) -> threading.Thread:
        nonlocal active_colab_sig, colab_acquire_thread
        count = cur_colab_count
        variant = cur_colab_variant
        accelerator = cur_colab_accelerator
        shape = cur_colab_shape
        git_url = cur_colab_git_url
        startup_timeout = cur_colab_startup_timeout
        request_timeout = cur_colab_request_timeout
        active_colab_sig = (variant, accelerator, shape, git_url)

        target_ids = [f"colab-{i}" for i in range(1, count + 1)]
        alive_now = prune_and_alive_remote_ids()
        for rid in target_ids:
            if rid not in alive_now:
                scheduler.register_worker(rid, "remote", "STARTING")

        pre_warm_ids: set[str] = set()
        try:
            for snap in getattr(pool, "snapshot", lambda: [])() or ():
                if isinstance(snap, dict) and snap.get("status") in ("ready", "busy") and snap.get("slot_id"):
                    pre_warm_ids.add(str(snap["slot_id"]))
        except Exception:
            pre_warm_ids = set()
        acquire_t0 = time.monotonic()

        def run_acquire() -> None:
            try:
                pool.acquire_workers(
                    count=count,
                    model_variant=variant,
                    accelerator=accelerator,
                    shape=shape,
                    git_url=git_url,
                    startup_timeout=startup_timeout,
                    request_timeout=request_timeout,
                    log=emit_log,
                    cancel_check=eu.check_cancel,
                    on_worker_ready=lambda slot, _pw=pre_warm_ids, _t0=acquire_t0: spawn_remote_worker(
                        slot, pre_warm_ids=_pw, acquire_t0=_t0
                    ),
                    on_worker_failed=on_remote_failed,
                )
                # Mark any pre-registered remote IDs still in STARTING (e.g. reused slot with
                # a different ID) as DEAD so local workers don't wait forever on a phantom slot.
                with scheduler._cond:  # noqa: SLF001
                    for rid in target_ids:
                        if scheduler._workers.get(rid, {}).get("state") == "STARTING":  # noqa: SLF001
                            scheduler._workers[rid]["state"] = "DEAD"  # noqa: SLF001
                    scheduler._cond.notify_all()  # noqa: SLF001
            except StopTask as exc:
                scheduler.abort(exc)
            except Exception as exc:  # noqa: BLE001
                if not use_local:
                    scheduler.abort(exc)
                else:
                    if is_recovery:
                        emit_log(f"⚠ 重新拉起 Colab 实例失败（{exc}），继续由当前可用算力处理")
                    else:
                        emit_log(f"⚠ Colab 启动失败（{exc}），全部任务转由本地处理")
                    alive_after = prune_and_alive_remote_ids()
                    for rid in target_ids:
                        if rid not in alive_after:
                            scheduler.set_worker_state(rid, "DEAD")
                    with scheduler._cond:  # noqa: SLF001
                        if (
                            not scheduler.any_local_alive()
                            and not scheduler._any_remote_alive_locked()  # noqa: SLF001
                        ):
                            scheduler.abort(RuntimeError(f"本地与 Colab 算力均启动失败：{exc}"))

        t = threading.Thread(target=run_acquire, name="colab-acquire", daemon=True)
        colab_acquire_thread = t
        t.start()
        return t

    def maybe_recover_colab_on_resume() -> None:
        nonlocal cur_colab_enabled, cur_colab_count, cur_colab_variant
        nonlocal cur_colab_accelerator, cur_colab_shape, cur_colab_git_url
        nonlocal cur_colab_startup_timeout, cur_colab_request_timeout
        nonlocal cur_prefer_numeric_remote, expected_workers

        if not scheduler.has_unfinished_jobs():
            return
        if colab_acquire_thread is not None and colab_acquire_thread.is_alive():
            return

        if colab_config_loader is not None:
            try:
                live = colab_config_loader() or {}
            except Exception:  # noqa: BLE001
                live = {}
            if "enabled" in live:
                cur_colab_enabled = bool(live["enabled"])
            if "colab_count" in live:
                cur_colab_count = max(1, min(4, int(live["colab_count"] or 1)))
            if "colab_variant" in live and live["colab_variant"]:
                cur_colab_variant = str(live["colab_variant"])
            if "colab_accelerator" in live and live["colab_accelerator"]:
                cur_colab_accelerator = str(live["colab_accelerator"])
            if "colab_shape" in live and live["colab_shape"]:
                cur_colab_shape = str(live["colab_shape"])
            if "colab_git_url" in live and live["colab_git_url"]:
                cur_colab_git_url = str(live["colab_git_url"])
            if "colab_startup_timeout" in live and live["colab_startup_timeout"] is not None:
                cur_colab_startup_timeout = float(live["colab_startup_timeout"])
            if "colab_request_timeout" in live and live["colab_request_timeout"] is not None:
                cur_colab_request_timeout = float(live["colab_request_timeout"])
            if "prefer_numeric_remote" in live:
                cur_prefer_numeric_remote = bool(live["prefer_numeric_remote"])
                scheduler.set_prefer_numeric_remote(cur_prefer_numeric_remote)

        expected_workers = initial_local_hint + (cur_colab_count if cur_colab_enabled else 0)
        if not cur_colab_enabled or cur_colab_count <= 0:
            return

        alive_remotes = prune_and_alive_remote_ids()
        new_sig = (
            cur_colab_variant,
            cur_colab_accelerator,
            cur_colab_shape,
            cur_colab_git_url,
        )
        if len(alive_remotes) < cur_colab_count or new_sig != active_colab_sig:
            if len(alive_remotes) == 0:
                emit_log(
                    f"任务已继续：检测到当前无可用 Colab 实例，正在按设置重新拉起 "
                    f"{cur_colab_count} 个实例（{cur_colab_accelerator} / {cur_colab_variant}）…"
                )
            elif len(alive_remotes) < cur_colab_count:
                emit_log(
                    f"任务已继续：当前仅 {len(alive_remotes)}/{cur_colab_count} 个 Colab 实例在线，"
                    f"正在补齐缺失实例（{cur_colab_accelerator} / {cur_colab_variant}）…"
                )
            else:
                emit_log(
                    f"任务已继续：检测到 Colab 配置已变更，正在按新设置重建 "
                    f"{cur_colab_count} 个实例（{cur_colab_accelerator} / {cur_colab_variant}）…"
                )
            launch_colab_acquire(is_recovery=True)

    local_busy_marked = False
    colab_busy_marked = False
    try:
        if local_pool is not None:
            local_pool.mark_busy()
            local_busy_marked = True

        if use_local_factory:
            warm_providers = (
                local_pool.checkout(
                    local_pool_signature,
                    max_count=(max(1, int(local_workers_target)) if local_workers_mode == "fixed" else max_cap),
                )
                if (local_pool is not None and local_pool_signature is not None)
                else []
            )
            warm_started = len(warm_providers)
            if warm_started > 0:
                emit_log(f"[本地调度] 复用 {warm_started} 个已预热的本地 worker（免重新加载模型与 CUDA Graph）")
                for wp in warm_providers:
                    spawn_local_worker(forced_id=getattr(wp, "worker_id", None) or None, existing_provider=wp)
            else:
                first_id = "local" if (local_workers_mode == "fixed" and local_workers_target <= 1) else "local-1"
                spawn_local_worker(forced_id=first_id)
            scaler_thread = threading.Thread(target=run_local_scaler, name="tts-local-scaler", daemon=True)
            scaler_thread.start()
        elif use_legacy_local:
            assert local_provider is not None
            legacy_retire = threading.Event()
            local_peak["value"] = 1
            local_thread = threading.Thread(
                target=_run_one_local_worker,
                args=("local", local_provider, legacy_retire, None),
                name="tts-local",
                daemon=True,
            )
            with threads_lock:
                threads.append(local_thread)
            local_thread.start()

        if pool is not None:
            pool.mark_busy()
            colab_busy_marked = True

        last_resume_count = TaskRunner.current_resume_count()
        if pool is not None and cur_colab_enabled and cur_colab_count > 0:
            launch_colab_acquire(is_recovery=False)

        # Wait for all spawned worker threads (local + remotes + acquire + scaler) to finish.
        while True:
            try:
                eu.check_cancel()
            except StopTask as exc:
                scheduler.abort(exc)
                raise
            cur_resume = TaskRunner.current_resume_count()
            if cur_resume > last_resume_count:
                last_resume_count = cur_resume
                if pool is not None:
                    maybe_recover_colab_on_resume()
            with threads_lock:
                pending = [t for t in threads if t.is_alive()]
            if colab_acquire_thread is not None and colab_acquire_thread.is_alive():
                pending.append(colab_acquire_thread)
            if scaler_thread is not None and scaler_thread.is_alive():
                pending.append(scaler_thread)
            if not pending:
                break
            pending[0].join(timeout=0.2)
    finally:
        stop_scaler_event.set()
        scaler_wake_event.set()
        with local_boot_cond:
            local_boot_cond.notify_all()
        if scaler_thread is not None and scaler_thread.is_alive():
            scaler_thread.join(timeout=2.0)
        if colab_busy_marked and pool is not None:
            pool.mark_idle(log=emit_log)
        if local_busy_marked and local_pool is not None:
            local_pool.mark_idle(log=emit_log)

    if scheduler.fatal_error is not None:
        raise scheduler.fatal_error
    if scheduler.completed_count() < len(jobs):
        raise RuntimeError(
            f"配音未完成：仅完成 {scheduler.completed_count()}/{len(jobs)} 组（本地与 Colab 算力均已中止）"
        )
    with telem_lock:
        telem["local_synth_seconds"] = round(_merge_interval_seconds(local_busy_intervals), 3)
        telem["local_worker_seconds"] = round(
            sum(max(0.0, e - s) for s, e in local_busy_intervals), 3
        )
        telem["local_workers_peak"] = local_peak["value"]
        telem["local_workers_mode"] = local_workers_mode
    if telemetry_out is not None:
        with telem_lock:
            telemetry_out.update(telem)
    return (sample_rates[0] if sample_rates else 44100), scheduler.worker_stats()


def run_dubbing(media: Path, log: Callable[[str], None] = print,
                overwrite: Optional[bool] = None,
                cache_dir: Optional[Path] = None) -> Optional[Path]:
    """Synthesize translation, fit timing, and mux into the planned audio track.

    overwrite=None 时读配置 `dubbing.overwrite_source`；重新配音可显式覆盖该行为。
    cache_dir 指向上次结果里的 `details/dubbing`：文本+音色相同的句子直接复用 TTS。
    """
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
    execution_mode = str(load_key_or("dubbing.execution_mode", "local") or "local").strip().lower()
    if execution_mode not in ("local", "hybrid", "colab_only"):
        execution_mode = "local"
    use_colab = execution_mode in ("hybrid", "colab_only")
    use_local = execution_mode in ("local", "hybrid")
    colab_only = execution_mode == "colab_only"

    local_variant = infer_local_model_variant(model)
    local_workers_mode, local_workers_fixed = parse_local_workers(
        load_key_or("dubbing.local_workers", "auto")
    )
    local_dynamic_scale = bool(load_key_or("dubbing.local_dynamic_scale", True))
    low_vram_reserve = bool(load_key_or("dubbing.low_vram_reserve", False))
    cuda_graph = bool(load_key_or("dubbing.cuda_graph", True))
    use_distributed_path = use_colab or (
        use_local and (local_workers_mode == "auto" or local_workers_fixed > 1)
    )
    colab_variant = resolve_colab_model_variant(
        model,
        str(load_key_or("dubbing.colab.model_variant", "follow_local") or "follow_local"),
    )
    colab_accelerator = str(load_key_or("dubbing.colab.accelerator", "auto") or "auto")
    colab_shape = str(load_key_or("dubbing.colab.shape", "standard") or "standard")
    colab_count = max(1, min(4, int(load_key_or("dubbing.colab.instance_count", 1) or 1)))
    prefer_numeric_remote = bool(load_key_or("dubbing.colab.prefer_numeric_remote", True))
    colab_git_url = str(load_key_or(
        "dubbing.colab.ming_git_url", "https://github.com/inclusionAI/Ming-3.0-tts.git"
    ) or "https://github.com/inclusionAI/Ming-3.0-tts.git")
    colab_startup_timeout = float(load_key_or("dubbing.colab.startup_timeout_seconds", 900) or 900)
    colab_request_timeout = float(load_key_or("dubbing.colab.request_timeout_seconds", 180) or 180)

    DUB_DIR.mkdir(parents=True, exist_ok=True)
    voice_mode = str(load_key_or("dubbing.voice_mode", "auto") or "auto")
    voice_preset = str(load_key_or("dubbing.voice_preset", "") or "")
    # Ming 的 venv/模型/音色目录常放在外置盘上（本项目是 M: 的 USB SSD）。
    # 盘短暂掉线时先等它回来；仅 Colab 模式下不阻塞于本地 python/model。
    drive_wait = float(load_key_or("dubbing.drive_wait_seconds", 120) or 0)
    if use_local:
        wait_for_ming(repo, python, model, timeout=drive_wait, log=log)
    voice = resolve_voice(
        Path(media),
        repo,
        voice_mode,
        voice_preset,
        allow_builtin_fallback=colab_only,
    )
    reference_text = voice.get("text", "")
    log(f"音色：{voice.get('ip') or Path(voice.get('audio', '')).name or '自动截取'}"
        f"（{reference_text[:20]}…）")
    if use_local:
        cg_label = "CUDA Graph 开" if cuda_graph else "CUDA Graph 关"
        reserve_note = "，极低显存预留" if low_vram_reserve else ""
        if local_workers_mode == "auto":
            dyn_label = "动态扩缩容" if local_dynamic_scale else "仅启动择优"
            log(f"本地算力：自动并发（{dyn_label}，{cg_label}{reserve_note}）")
        else:
            log(f"本地算力：固定 {local_workers_fixed} 并发（{cg_label}{reserve_note}）")
    if use_colab:
        mode_label = "仅 Colab" if colab_only else "本地 + Colab 负载均衡"
        log(f"配音算力：{mode_label}（权重 {colab_variant}，实例数 {colab_count}，规格 {colab_accelerator}）")
    cache_model_id = model if (not use_colab or colab_variant == local_variant) else f"{model}+colab:{colab_variant}"
    voice_key = _voice_cache_key(voice, cache_model_id)
    cache_root = TTS_CACHE_ROOT / voice_key[:32]
    cache = _load_tts_cache(cache_root, cache_dir, voice_key)
    clips_dir = DUB_DIR / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    used_cache: Dict[str, Dict[str, Any]] = {}
    cache_hits = 0
    if cache:
        sources = str(cache_root)
        if cache_dir:
            sources += f" + {cache_dir}"
        log(f"TTS 缓存：找到 {len(cache)} 条可复用片段（{sources}）")

    rows = _load_rows()
    video_duration = _media_duration(Path(media))
    final_video = Path("output/output_sub.mp4")
    if not final_video.is_file():
        final_video = Path(media)
    tracks = _probe_audio_tracks(final_video)
    plan = _plan_track_layout(len(tracks),
                              str(load_key_or("dubbing.track_mode", "auto") or "auto"),
                              load_key_or("dubbing.replace_track", 2))
    if plan["note"]:
        log(f"音轨：{plan['note']}")
    log(f"音轨：原视频 {len(tracks)} 条 → 配音写入第 {plan['slot']} 条"
        + ("（替换该轨，原内容丢弃）" if plan["replaces"] else "（原音轨保留）"))
    if plan["replaces"] and plan["slot"] == 1:
        log("⚠ 正在替换第 1 音轨：原声会被丢弃，只剩配音")
    loudness_mode = _resolve_loudness_mode(
        load_key_or("dubbing.loudness_mode", None),
        load_key_or("dubbing.normalize_loudness", None))
    configured_target = _clamp_loudness_target(
        load_key_or("dubbing.loudness_target", None))
    source_lufs: Optional[float] = None
    if loudness_mode == "source":
        original = next((track for track in tracks if track.default),
                        tracks[0] if tracks else None)
        if original is not None:
            source_lufs = _measure_loudness(
                final_video, f"0:a:{original.number - 1}")
        if source_lufs is None or source_lufs <= LOUDNESS_GATE_FLOOR:
            log("响度：读不到原音轨响度，改用标准响度")
    target_lufs = _loudness_target(loudness_mode, configured_target, source_lufs)
    if target_lufs is None:
        log("响度：不处理（沿用 TTS 原始电平，句间音量差会保留）")
    elif loudness_mode == "source":
        log(f"响度：目标 {target_lufs:.1f} LUFS（对齐原音轨）；逐句归一到同一目标")
    elif configured_target is not None:
        log(f"响度：目标 {target_lufs:.1f} LUFS（设置值）；逐句归一到同一目标")
    else:
        log(f"响度：目标 {target_lufs:.1f} LUFS（标准响度，不参考原音轨）；"
            "逐句归一到同一目标")
    groups = _group_rows(rows, float(load_key_or("dubbing.merge_max_gap", 0.35)))
    log(f"配音分组：{len(rows)} 条字幕 → {len(groups)} 组")
    trim_lead = float(load_key_or("dubbing.trim_lead", 0.05))
    trim_trail = float(load_key_or("dubbing.trim_trail", 0.08))
    retry_attempts = int(load_key_or("dubbing.tts_retry_attempts", 3) or 3)
    start_timeout = float(load_key_or("dubbing.start_timeout_seconds", 900) or 0)
    request_timeout = float(load_key_or("dubbing.tts_timeout_seconds", 300) or 0)

    def make_local_provider(worker_id: str = "local") -> MingProvider:
        return MingProvider(
            repo,
            python,
            model,
            device,
            log=log,
            worker_id=worker_id,
            cuda_graph=cuda_graph,
            drive_wait=drive_wait,
            retry_attempts=retry_attempts,
            start_timeout=start_timeout,
            request_timeout=request_timeout,
        )

    local_pool_sig = (str(Path(repo)), str(python), str(model), str(device), bool(cuda_graph))
    local_pool_obj = get_local_pool() if use_local else None
    provider = None
    single_pool_busy = False
    single_worker_ok = False
    scheduled: List[Dict[str, Any]] = []
    cache_lock = threading.Lock()
    manifest_lock = threading.Lock()
    worker_stats: Dict[str, int] = {}
    numeric_remote_count = 0
    detected_sample_rate = 44100
    total_chars = sum(_clean_char_count(str(group["Translation"])) for group in groups)
    telemetry: Dict[str, Any] = {
        "execution_mode": execution_mode,
        "local_variant": local_variant,
        "local_workers_mode": local_workers_mode if use_local else None,
        "local_workers_peak": 1 if (use_local and not use_distributed_path) else 0,
        "cuda_graph": bool(cuda_graph) if use_local else False,
        "colab_variant": colab_variant if use_colab else None,
        "colab_accelerator": colab_accelerator if use_colab else None,
        "colab_count": colab_count if use_colab else 0,
        "local_boot_seconds": 0.0,
        "colab_boot_seconds": 0.0,
        "colab_cold_slots": 0,
        "local_synth_seconds": 0.0,
        "local_worker_seconds": 0.0,
        "local_synth_chars": 0,
        "local_synth_jobs": 0,
        "remote_synth_seconds": 0.0,
        "remote_synth_chars": 0,
        "remote_synth_jobs": 0,
        "remote_gpu_stats": {},
        "post_seconds": 0.0,
        "pending_jobs": 0,
        "pending_chars": 0,
        "total_chars": total_chars,
        "cache_hits": 0,
    }

    def flush_cache() -> None:
        """增量落盘 TTS 缓存：长时间合成中途崩溃也能复用已完成的片段。"""
        with manifest_lock:
            with cache_lock:
                snapshot = dict(used_cache)
            for directory in (cache_root, DUB_DIR):
                try:
                    _save_tts_manifest(directory, voice_key, snapshot)
                except OSError as error:  # noqa: BLE001 - 缓存写失败不应中断配音
                    log(f"[warn] 写入 TTS 缓存失败：{type(error).__name__}: {error}")

    # 全部句子都在缓存里时不必启动 TTS 引擎：省一次模型加载，也能在
    # Ming 的 venv 暂时不可用（盘慢）时把已合成过的任务直接收尾。
    need_tts = any(
        _tts_cache_key(_tts_text(str(group["Translation"])), voice_key) not in cache
        for group in groups)
    try:
        # 暂停：在启动引擎前也能停住；停止：直接抛 StopTask（还没开始合成，无损失）
        eu.check_cancel()
        if use_local and need_tts:
            try:
                detect_and_reclaim_main_process_vram(
                    threshold_mb=128.0,
                    log=log,
                    reason="进入配音前显存检测",
                )
            except Exception:  # noqa: BLE001
                pass
        durations: List[float] = []
        trimmed_paths: List[Path] = []
        clip_gains: List[float] = []

        if not use_distributed_path:
            pending_total = 0
            pending_total_chars = 0
            for group in groups:
                text = _tts_text(str(group["Translation"]))
                key = _tts_cache_key(text, voice_key)
                if key not in cache:
                    pending_total += 1
                    pending_total_chars += _clean_char_count(text)
            telemetry["pending_jobs"] = pending_total
            telemetry["pending_chars"] = pending_total_chars
            local_tracker = _RecentThroughputTracker(pending_total_chars, pending_total)
            local_pre_hits = len(groups) - pending_total
            TaskRunner.report_subprogress(
                min(0.99, local_pre_hits / max(1, len(groups))),
                meta={
                    "phase": "booting" if need_tts else "synthesizing",
                    "pending_done": 0,
                    "pending_total": pending_total,
                    "completed_chars": 0,
                    "remaining_chars": pending_total_chars,
                    "total_pending_chars": pending_total_chars,
                    "recent_chars_per_sec": 0.0,
                    "active_workers": 0,
                    "expected_workers": 1,
                    "cache_hits": local_pre_hits,
                },
            )
            if need_tts:
                assert local_pool_obj is not None
                local_pool_obj.mark_busy()
                single_pool_busy = True
                warm = local_pool_obj.checkout(local_pool_sig, max_count=1)
                boot_t0 = time.monotonic()
                if warm:
                    provider = warm[0]
                    if hasattr(provider, "log"):
                        provider.log = log
                    log("[本地] 复用已预热的本地 worker（免重新加载模型与 CUDA Graph）")
                else:
                    provider = make_local_provider("local")
                    local_pool_obj.register_active(provider)
                    provider.start()
                if warm:
                    local_pool_obj.register_active(provider)
                telemetry["local_boot_seconds"] = round(max(0.0, time.monotonic() - boot_t0), 3)
                detected_sample_rate = provider.sample_rate or 44100
            else:
                log("TTS 缓存全部命中，跳过配音引擎启动")
            for index, group in enumerate(groups):
                # 暂停时在这里阻塞、停止时抛 StopTask：当前这一句已经合成完（上一轮），
                # 所以“暂停/停止”都表现为「做完当前这句再停」；已完成的片段会在
                # finally 里落盘到 TTS 缓存，下次继续时直接复用，不会重配。
                eu.check_cancel()
                text = _tts_text(str(group["Translation"]))
                raw = DUB_DIR / f"clip_{index:04d}.wav"
                window = max(0.05, float(group["end"]) - float(group["start"]))
                key = _tts_cache_key(text, voice_key)
                cached = cache.get(key)
                if cached:
                    entry, source_root = cached
                    source_clip = Path(source_root) / "clips" / str(entry.get("clip") or "")
                    if source_clip.is_file():
                        shutil.copy2(source_clip, raw)
                        duration = float(entry.get("duration") or _audio_duration(raw))
                        target_clip = clips_dir / f"{key}.wav"
                        if not target_clip.is_file():
                            shutil.copy2(raw, target_clip)
                        _store_cache_clip(cache_root, key, raw)
                        used_cache[key] = {**entry, "clip": f"{key}.wav", "duration": duration}
                        cache_hits += 1
                    else:
                        cached = None
                if not cached:
                    assert provider is not None
                    synth_t0 = time.monotonic()
                    single_gpu_faults = 0
                    single_disable_cg = False
                    single_vram_est = estimate_worker_vram_mb(model, local_variant)
                    while True:
                        eu.check_cancel()
                        try:
                            duration = provider.synthesize_with_retry(
                                text, Path(voice["audio"]) if voice.get("audio") else None,
                                reference_text, raw, task=voice.get("task", "TTS"),
                                ip=voice.get("ip") or None)
                            if duration > max(10.0, window * 3.0):
                                log(f"配音 {index + 1} 时长异常（{duration:.1f}s），重试一次")
                                duration = provider.synthesize_with_retry(
                                    text, Path(voice["audio"]) if voice.get("audio") else None,
                                    reference_text, raw, task=voice.get("task", "TTS"),
                                    ip=voice.get("ip") or None)
                                if duration > max(10.0, window * 3.0):
                                    raise RuntimeError(
                                        f"配音时长异常：第 {index + 1} 组 {duration:.1f}s（字幕窗口 {window:.1f}s）"
                                    )
                            try:
                                valid_file = duration > 0 and raw.is_file() and raw.stat().st_size > 0
                            except OSError:
                                valid_file = False
                            if not valid_file:
                                try:
                                    raw.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                raise TTSError("生成的配音音频为空或损坏")
                            break
                        except TTSError as gpu_exc:
                            if not is_gpu_error(str(gpu_exc)):
                                raise
                            try:
                                raw.unlink(missing_ok=True)
                            except OSError:
                                pass
                            if hasattr(provider, "_poisoned"):
                                provider._poisoned = True
                            try:
                                provider.close(timeout=1.0, force=True)
                            except TypeError:
                                provider.close()
                            except Exception:  # noqa: BLE001
                                pass
                            if local_pool_obj is not None:
                                local_pool_obj.unregister_active(provider)

                            snap = probe_gpu_metrics(device)
                            reserve_mb = compute_vram_reserve_mb(
                                snap.vram_total_mb if snap is not None else 0.0,
                                low_reserve=low_vram_reserve,
                            )
                            need_mb = single_vram_est + reserve_mb
                            vram_tight = snap is not None and snap.vram_free_mb < need_mb
                            if vram_tight:
                                log(
                                    f"[本地] 检测到 GPU 资源紧张（空闲显存 "
                                    f"{snap.vram_free_mb / 1024.0:.1f}/{snap.vram_total_mb / 1024.0:.1f} GB），"
                                    "已释放配音进程，等待资源空闲后自动恢复并重试当前句…"
                                )
                                ready_streak = 0
                                while ready_streak < 2:
                                    eu.check_cancel()
                                    for _ in range(12):
                                        eu.check_cancel()
                                        time.sleep(0.25)
                                    snap_wait = probe_gpu_metrics(device)
                                    if snap_wait is None:
                                        break
                                    reserve_wait = compute_vram_reserve_mb(
                                        snap_wait.vram_total_mb, low_reserve=low_vram_reserve
                                    )
                                    if snap_wait.vram_free_mb >= (single_vram_est + reserve_wait) and snap_wait.temp_c < 80.0:
                                        ready_streak += 1
                                    else:
                                        ready_streak = 0
                            else:
                                single_gpu_faults += 1
                                if is_cuda_fatal_error(str(gpu_exc)) and single_gpu_faults >= 2:
                                    single_disable_cg = True
                                if single_gpu_faults > 4:
                                    raise
                                log(
                                    f"[本地] 触发 GPU 异常（{single_gpu_faults}/4），"
                                    "已销毁坏上下文并重启配音引擎重试当前句"
                                )
                            provider = make_local_provider("local")
                            if single_disable_cg and hasattr(provider, "cuda_graph"):
                                provider.cuda_graph = False
                            if local_pool_obj is not None:
                                local_pool_obj.register_active(provider)
                            provider.start()
                            detected_sample_rate = getattr(provider, "sample_rate", 44100) or 44100
                    synth_t1 = time.monotonic()
                    jchars = _clean_char_count(text)
                    telemetry["local_synth_seconds"] = round(
                        telemetry["local_synth_seconds"] + max(0.0, synth_t1 - synth_t0), 3
                    )
                    telemetry["local_synth_chars"] += jchars
                    telemetry["local_synth_jobs"] += 1
                    local_tracker.record(jchars, synth_t0, synth_t1)
                    clip_name = f"{key}.wav"
                    shutil.copy2(raw, clips_dir / clip_name)
                    _store_cache_clip(cache_root, key, raw)
                    used_cache[key] = {"key": key, "text": text, "clip": clip_name,
                                       "duration": duration}
                post_clip_t0 = time.monotonic()
                trimmed = DUB_DIR / f"clip_{index:04d}_trim.wav"
                trimmed_duration = _trim_edges(raw, trimmed, trim_lead, trim_trail)
                durations.append(trimmed_duration)
                trimmed_paths.append(trimmed)
                measured = _measure_clip_loudness(trimmed) if target_lufs is not None else None
                gain = _loudness_gain(measured, target_lufs) if measured is not None else 0.0
                clip_gains.append(gain)
                telemetry["post_seconds"] = round(
                    telemetry["post_seconds"] + max(0.0, time.monotonic() - post_clip_t0), 3
                )
                if not cached:
                    log(
                        f"[本地] 完成第 {index + 1} 组配音（{duration:.2f}s → 裁剪后 "
                        f"{trimmed_duration:.2f}s）｜进度 {index + 1}/{len(groups)}，"
                        f"剩余 {len(groups) - (index + 1)} 句"
                        + (f"，响度 {measured:.1f} LUFS，补 {gain:+.1f}dB" if measured is not None else "")
                    )
                elif index % 10 == 0:
                    log(f"配音合成 {index + 1}/{len(groups)}：{duration:.2f}s → 裁剪后 "
                        f"{trimmed_duration:.2f}s（缓存）"
                        + (f"，响度 {measured:.1f} LUFS，补 {gain:+.1f}dB" if measured is not None else ""))
                if index % 10 == 0:
                    flush_cache()
                done_jobs, completed_chars, rem_chars, recent_rate = local_tracker.snapshot()
                TaskRunner.report_subprogress(
                    min(0.99, (index + 1) / max(1, len(groups))),
                    meta={
                        "phase": "synthesizing",
                        "pending_done": done_jobs,
                        "pending_total": pending_total,
                        "completed_chars": completed_chars,
                        "remaining_chars": rem_chars,
                        "total_pending_chars": pending_total_chars,
                        "recent_chars_per_sec": round(recent_rate, 3),
                        "active_workers": 1,
                        "expected_workers": 1,
                        "cache_hits": cache_hits,
                    },
                )
        else:
            pending_jobs: List[TTSJob] = []
            raw_paths: List[Path] = []
            for index, group in enumerate(groups):
                text = _tts_text(str(group["Translation"]))
                raw = DUB_DIR / f"clip_{index:04d}.wav"
                raw_paths.append(raw)
                window = max(0.05, float(group["end"]) - float(group["start"]))
                key = _tts_cache_key(text, voice_key)
                cached = cache.get(key)
                if cached:
                    entry, source_root = cached
                    source_clip = Path(source_root) / "clips" / str(entry.get("clip") or "")
                    if source_clip.is_file():
                        shutil.copy2(source_clip, raw)
                        duration = float(entry.get("duration") or _audio_duration(raw))
                        target_clip = clips_dir / f"{key}.wav"
                        if not target_clip.is_file():
                            shutil.copy2(raw, target_clip)
                        _store_cache_clip(cache_root, key, raw)
                        used_cache[key] = {**entry, "clip": f"{key}.wav", "duration": duration}
                        cache_hits += 1
                        continue
                is_numeric = use_colab and prefer_numeric_remote and needs_remote_text_norm(text)
                if is_numeric:
                    numeric_remote_count += 1
                pending_jobs.append(
                    TTSJob(
                        index=len(pending_jobs),
                        text=text,
                        window=window,
                        cache_key=key,
                        output_path=raw,
                        prefer_remote=is_numeric,
                        group_number=index + 1,
                    )
                )

            telemetry["cache_hits"] = cache_hits
            telemetry["pending_jobs"] = len(pending_jobs)
            telemetry["pending_chars"] = sum(_clean_char_count(job.text) for job in pending_jobs)
            if not pending_jobs:
                log("TTS 缓存全部命中，跳过本地与 Colab 引擎启动")
            else:
                log(f"任务调度：共 {len(pending_jobs)} 组待合成"
                    + (f"（其中 {numeric_remote_count} 组含数字/符号，优先派往 Colab Linux）"
                       if prefer_numeric_remote and numeric_remote_count else ""))
                completed_counter = {"n": 0}

                def on_job_done(job: TTSJob) -> None:
                    clip_name = f"{job.cache_key}.wav"
                    with cache_lock:
                        shutil.copy2(job.output_path, clips_dir / clip_name)
                        _store_cache_clip(cache_root, job.cache_key, job.output_path)
                        used_cache[job.cache_key] = {
                            "key": job.cache_key,
                            "text": job.text,
                            "clip": clip_name,
                            "duration": job.duration,
                        }
                        completed_counter["n"] += 1
                        done_now = completed_counter["n"]
                    if done_now % 10 == 0 or done_now == len(pending_jobs):
                        flush_cache()

                def load_live_colab_config() -> Dict[str, Any]:
                    live_mode = str(load_key_or("dubbing.execution_mode", "local") or "local").strip().lower()
                    if live_mode not in ("local", "hybrid", "colab_only"):
                        live_mode = "local"
                    return {
                        "enabled": live_mode in ("hybrid", "colab_only"),
                        "colab_count": max(1, min(4, int(load_key_or("dubbing.colab.instance_count", 1) or 1))),
                        "colab_variant": resolve_colab_model_variant(
                            model,
                            str(load_key_or("dubbing.colab.model_variant", "follow_local") or "follow_local"),
                        ),
                        "colab_accelerator": str(load_key_or("dubbing.colab.accelerator", "auto") or "auto"),
                        "colab_shape": str(load_key_or("dubbing.colab.shape", "standard") or "standard"),
                        "colab_git_url": str(
                            load_key_or(
                                "dubbing.colab.ming_git_url",
                                "https://github.com/inclusionAI/Ming-3.0-tts.git",
                            )
                            or "https://github.com/inclusionAI/Ming-3.0-tts.git"
                        ),
                        "colab_startup_timeout": float(
                            load_key_or("dubbing.colab.startup_timeout_seconds", 900) or 900
                        ),
                        "colab_request_timeout": float(
                            load_key_or("dubbing.colab.request_timeout_seconds", 180) or 180
                        ),
                        "prefer_numeric_remote": bool(
                            load_key_or("dubbing.colab.prefer_numeric_remote", True)
                        ),
                    }

                detected_sample_rate, worker_stats = _synthesize_distributed(
                    jobs=pending_jobs,
                    voice=voice,
                    reference_text=reference_text,
                    use_local=use_local,
                    local_provider=None,
                    colab_count=(colab_count if use_colab else 0),
                    colab_variant=colab_variant,
                    colab_accelerator=colab_accelerator,
                    colab_shape=colab_shape,
                    colab_git_url=colab_git_url,
                    colab_startup_timeout=colab_startup_timeout,
                    colab_request_timeout=colab_request_timeout,
                    prefer_numeric_remote=(prefer_numeric_remote if use_colab else False),
                    total_groups=len(groups),
                    initial_done=cache_hits,
                    on_job_done=on_job_done,
                    log=log,
                    telemetry_out=telemetry,
                    colab_config_loader=(load_live_colab_config if use_colab else None),
                    local_worker_factory=(make_local_provider if use_local else None),
                    local_workers_mode=local_workers_mode,
                    local_workers_target=(local_workers_fixed if local_workers_mode == "fixed" else 1),
                    local_dynamic_scale=local_dynamic_scale,
                    local_device=device,
                    local_model_path=model,
                    local_variant=local_variant,
                    local_pool=local_pool_obj,
                    local_pool_signature=(local_pool_sig if local_pool_obj is not None else None),
                    low_vram_reserve=low_vram_reserve,
                )
                if worker_stats:
                    summary = "，".join(f"{k}: {v} 句" for k, v in sorted(worker_stats.items()))
                    log(f"算力分工统计：{summary}")

            post_dist_t0 = time.monotonic()
            for index, raw in enumerate(raw_paths):
                eu.check_cancel()
                trimmed = DUB_DIR / f"clip_{index:04d}_trim.wav"
                trimmed_duration = _trim_edges(raw, trimmed, trim_lead, trim_trail)
                durations.append(trimmed_duration)
                trimmed_paths.append(trimmed)
                measured = _measure_clip_loudness(trimmed) if target_lufs is not None else None
                gain = _loudness_gain(measured, target_lufs) if measured is not None else 0.0
                clip_gains.append(gain)
                if index % 10 == 0 or index + 1 == len(raw_paths):
                    TaskRunner.report_subprogress(
                        0.99,
                        meta={
                            "phase": "post",
                            "post_done": index + 1,
                            "post_total": len(raw_paths) * 2,
                            "cache_hits": cache_hits,
                        },
                    )
            telemetry["post_seconds"] = round(
                telemetry["post_seconds"] + max(0.0, time.monotonic() - post_dist_t0), 3
            )

        telemetry["cache_hits"] = cache_hits
        if cache_hits:
            log(f"TTS 复用：{cache_hits}/{len(groups)} 组未变，跳过合成")
        post_fit_t0 = time.monotonic()
        scheduled = _schedule_timing(groups, durations, max_speedup, video_duration)
        for index, (trimmed, timing) in enumerate(zip(trimmed_paths, scheduled)):
            eu.check_cancel()  # 变速/对齐阶段也能暂停（每段十几毫秒，检查点很细）
            fitted = DUB_DIR / f"clip_{index:04d}_fit.wav"
            _fit_audio(trimmed, fitted, timing["ratio"], clip_gains[index])
            timing["audio"] = str(fitted)
            if index % 15 == 0 or index + 1 == len(trimmed_paths):
                TaskRunner.report_subprogress(
                    0.99,
                    meta={
                        "phase": "post",
                        "post_done": len(groups) + index + 1,
                        "post_total": max(1, len(groups) * 2),
                        "cache_hits": cache_hits,
                    },
                )
        telemetry["post_seconds"] = round(
            telemetry["post_seconds"] + max(0.0, time.monotonic() - post_fit_t0), 3
        )
        changed = sum(1 for item in scheduled if item["ratio"] > 1.0001)
        mean_ratio = sum(item["ratio"] for item in scheduled) / max(1, len(scheduled))
        log(f"配音对齐：{len(groups)} 组，{changed} 组需变速；平均 {mean_ratio:.2f}×，"
            f"最大偏移 {max((abs(item['drift']) for item in scheduled), default=0.0):.2f}s")
        single_worker_ok = True
    finally:
        flush_cache()
        if provider is not None:
            healthy = getattr(provider, "is_healthy", lambda: True)()
            sig_matches = bool(
                getattr(provider, "cuda_graph", local_pool_sig[4])
            ) == bool(local_pool_sig[4])
            if single_worker_ok and healthy and sig_matches and local_pool_obj is not None:
                if local_pool_obj.checkin(local_pool_sig, [provider]) == 0:
                    provider.close()
            else:
                try:
                    provider.close(timeout=1.0, force=True)
                except TypeError:
                    provider.close()
                except Exception:  # noqa: BLE001
                    pass
            if local_pool_obj is not None:
                local_pool_obj.unregister_active(provider)
        if single_pool_busy and local_pool_obj is not None:
            local_pool_obj.mark_idle(log=log)

    post_tail_t0 = time.monotonic()
    adjusted = _adjust_subtitles(groups, scheduled)
    _write_srt(adjusted, DUB_DIR / "dub.srt")
    eu.check_cancel()  # 拼接整轨前也可暂停/停止（此时所有片段都已缓存）
    sample_rate = (provider.sample_rate if provider is not None else None) or detected_sample_rate or 44100
    final_video_duration = (
        _media_duration(final_video) if final_video != Path(media) else video_duration
    )
    target_duration = max(video_duration, final_video_duration)
    dub_wav = DUB_DIR / "dub.wav"
    total = _assemble(scheduled, sample_rate, dub_wav, min_duration=target_duration)
    track_lufs: Optional[float] = None
    if target_lufs is not None:
        before = _measure_loudness(dub_wav)
        if before is not None:
            gain = _loudness_gain(before, target_lufs)
            _apply_track_gain(dub_wav, gain)
            track_lufs = _measure_loudness(dub_wav)
            log(f"响度：整轨 {before:.1f} → {track_lufs if track_lufs is not None else before + gain:.1f} LUFS"
                f"（补 {gain:+.1f}dB，目标 {target_lufs:.1f}）")
    telemetry["post_seconds"] = round(
        telemetry["post_seconds"] + max(0.0, time.monotonic() - post_tail_t0), 3
    )
    dubbing_payload = {
        "groups": len(groups), "rows": len(adjusted), "duration": total,
        "max_drift": max((abs(item["drift"]) for item in scheduled), default=0.0),
        "execution_mode": execution_mode,
        "colab_model": colab_variant if use_colab else None,
        "worker_stats": worker_stats,
        "numeric_remote_count": numeric_remote_count,
        "loudness": {"mode": loudness_mode,
                     "clip_target": target_lufs,
                     "track_target": target_lufs,
                     "track_measured": track_lufs},
        "tts_cache": {"hits": cache_hits, "groups": len(groups)},
        "track": {"mode": plan["mode"], "slot": plan["slot"],
                  "replaces": plan["replaces"],
                  "dropped_track": plan["dropped_track"],
                  "source_tracks": len(tracks)},
        "telemetry": telemetry,
        "items": scheduled,
    }
    (DUB_DIR / "dubbing.json").write_text(
        json.dumps(dubbing_payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    overwrite = (bool(load_key_or("dubbing.overwrite_source", False))
                 if overwrite is None else bool(overwrite))
    eu.check_cancel()  # 写回视频前最后一道闸：避免暂停后仍改动源文件
    mux_t0 = time.monotonic()
    if overwrite:
        # 先写临时文件再替换，避免 ffmpeg 读写同一路径
        output = Path(media).with_suffix(".dubbing_tmp.mp4")
        _mux(final_video, dub_wav, output, tracks, plan,
             dub_min_duration=target_duration)
        os.replace(output, Path(media))
        telemetry["post_seconds"] = round(
            telemetry["post_seconds"] + max(0.0, time.monotonic() - mux_t0), 3
        )
        (DUB_DIR / "dubbing.json").write_text(
            json.dumps(dubbing_payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        log(f"配音已写入第 {plan['slot']} 音轨：{media}（总时长 {total:.1f}s）")
        return Path(media)
    output = Path("output") / f"{Path(media).stem}.mp4"
    if output.resolve() == Path(media).resolve():
        output = Path("output") / f"{Path(media).stem}_voiced.mp4"
    _mux(final_video, dub_wav, output, tracks, plan,
         dub_min_duration=target_duration)
    telemetry["post_seconds"] = round(
        telemetry["post_seconds"] + max(0.0, time.monotonic() - mux_t0), 3
    )
    (DUB_DIR / "dubbing.json").write_text(
        json.dumps(dubbing_payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    log(f"配音已写入第 {plan['slot']} 音轨：{output}（总时长 {total:.1f}s）")
    return output
