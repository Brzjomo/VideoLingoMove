"""处理时长估算：用历史处理数据 + 字幕文本长度，预估一个视频要跑多久。

为什么单独一层
--------------
处理耗时主要由两段决定：

* **基础流水线**（ASR、断句、翻译、字幕切分/对齐）——大约随「视频时长」和
  「原文文本量」增长；
* **配音**——Ming TTS 逐句合成，基本只随「文本量」增长，和视频时长关系不大。

所以不能只用一个「倍速」拍脑袋。这里把历史记录落盘，拟合
``基础耗时 = a×时长 + b×字数 + c`` 与 ``配音耗时 = d×字数``，再按当前设置
（是否配音、是否仅转录、是否压制、是否润色）拼出预估。历史越多越准；没有
历史时用一组实测过的默认系数兜底。

数据文件
--------
``.state/estimate_history.json``：每次成功处理完一个视频追加一条记录；首次
使用时会把 ``results/`` 里已有的归档自动补录进来（``backfill_from_results``）。
记录只存统计需要的字段，不存视频内容。

单位：时长/耗时都是秒，文本量是去除空白后的字符数。
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

HISTORY_PATH = ".state/estimate_history.json"
HISTORY_VERSION = 1
MAX_RECORDS = 2000

# 默认系数来自本机 13 个已完成视频的实测（2026-12）。没有历史时先用它，
# 有历史后由 calibrate() 重新拟合；不要把这些数当成“物理常数”。
DEFAULT_BASE_PER_SECOND = 0.10      # 基础流水线：每秒视频
DEFAULT_BASE_PER_CHAR = 0.030       # 基础流水线：每个原文字符
DEFAULT_OVERHEAD = 45.0             # 模型加载/收尾等固定开销
DEFAULT_DUBBING_PER_CHAR = 0.162    # 配音：每个译文字符
DEFAULT_CHARS_PER_SECOND = 13.0     # 没有字幕时：每秒视频约多少字
DEFAULT_BURN_PER_SECOND = 0.15      # 压制字幕：每秒视频
DEFAULT_POLISH_PER_CHAR = 0.010     # 逐行润色：每个字符
DEFAULT_TRANSCRIPTION_TEXT_FACTOR = 0.40  # 仅转录时文本相关开销的比例

_TIMESTAMP_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")
_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")

_MODEL_CACHE: dict = {"key": None, "model": None}
_CACHE_LOCK = threading.Lock()
_HISTORY_LOCK = threading.RLock()
_DURATION_CACHE: dict = {}
_DURATION_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clamp(value: float, low: float, high: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, value))


def history_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or HISTORY_PATH)


# ---------------------------------------------------------------------------
# SRT / 时长探测
# ---------------------------------------------------------------------------

def srt_text_chars(path: str | os.PathLike | None) -> int:
    """统计 SRT 里“真正会被读出来”的字符数（去空白、去时间轴/序号/标签）。"""
    if path is None:
        return 0
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return 0
    total = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "-->" in line:
            continue
        if line.isdigit():
            continue
        # WebVTT/SRT 的 NOTE/STYLE 等块不是字幕正文
        upper = line.upper()
        if upper.startswith(("NOTE ", "NOTE", "STYLE", "REGION", "WEBVTT")):
            continue
        line = _TAG_RE.sub("", line)
        line = _ASS_TAG_RE.sub("", line)
        line = re.sub(r"\s+", "", line)
        total += len(line)
    return total


def srt_end_seconds(path: str | os.PathLike | None) -> float:
    """读 SRT 最后一条字幕的结束时间；用于源文件找不到时兜底视频时长。"""
    if path is None:
        return 0.0
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return 0.0
    last = 0.0
    for match in _TIMESTAMP_RE.finditer(text):
        hours, minutes, seconds, millis = (int(part) for part in match.groups())
        last = max(last, hours * 3600 + minutes * 60 + seconds + millis / 1000.0)
    return last


def probe_media_duration(path: str | os.PathLike | None) -> float:
    """用 ffprobe 读时长；失败返回 0（估算据此降级，不抛给界面）。"""
    if path is None:
        return 0.0
    target = Path(path)
    try:
        stat = target.stat()
        key = (str(target.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return 0.0
    with _DURATION_LOCK:
        cached = _DURATION_CACHE.get(key)
    if cached is not None:
        return cached
    value = 0.0
    try:
        from core.step1_input import probe_duration

        # 后台估算允许降级：网络盘上 ffprobe 可能卡很久，8 秒读不到就放弃。
        value = float(probe_duration(str(target), timeout=8))
    except Exception:
        value = 0.0
    if not math.isfinite(value) or value < 0:
        value = 0.0
    with _DURATION_LOCK:
        _DURATION_CACHE[key] = value
    return value


def clip_span(clips_dir: Path) -> float:
    """配音 TTS 片段的时间跨度，作为“配音步骤耗时”的近似（旧归档补录用）。"""
    try:
        stamps = [item.stat().st_mtime for item in Path(clips_dir).glob("*.wav")]
    except OSError:
        return 0.0
    if len(stamps) < 2:
        return 0.0
    return max(0.0, max(stamps) - min(stamps))


def _step_seconds(metadata: dict, keyword: str) -> float:
    steps = metadata.get("step_seconds")
    if not isinstance(steps, dict):
        return 0.0
    for label, seconds in steps.items():
        if keyword in str(label):
            try:
                return max(0.0, float(seconds))
            except (TypeError, ValueError):
                return 0.0
    return 0.0


# ---------------------------------------------------------------------------
# 配置 / 历史记录
# ---------------------------------------------------------------------------

def _burn_enabled() -> bool:
    try:
        from core.config_utils import load_key_or

        configured = load_key_or("output.burn_subtitles")
        if configured is not None:
            return bool(configured)
        return str(load_key_or("resolution", "0x0")) != "0x0"
    except Exception:
        return False


def current_profile() -> dict:
    """当前设置里会影响处理耗时的部分。只用于估算与记录，不参与业务判断。"""
    try:
        from core.config_utils import load_key_or

        return {
            "dubbing": bool(load_key_or("dubbing.enabled", False)),
            "transcription_only": bool(load_key_or("transcription_only", False)),
            "utterance_mode": bool(load_key_or("translation.utterance_mode", False)),
            "polish": bool(load_key_or("subtitle.polish_translation", False)),
            "burn": _burn_enabled(),
            "asr_backend": str(load_key_or("asr.backend", "auto") or "auto"),
            "source_language": str(load_key_or("whisper.language", "auto") or "auto"),
        }
    except Exception:
        return {
            "dubbing": False,
            "transcription_only": False,
            "utterance_mode": False,
            "polish": False,
            "burn": False,
            "asr_backend": "auto",
            "source_language": "auto",
        }


@dataclass
class HistoryRecord:
    at: str
    source: str
    video: str
    seconds: float
    duration: float
    chars: int
    dubbing: bool
    dubbing_seconds: float = 0.0
    profile: dict = field(default_factory=dict)
    result_dir: str = ""
    kind: str = "full"
    origin: str = "run"

    def as_dict(self) -> dict:
        return {
            "at": self.at,
            "source": self.source,
            "video": self.video,
            "seconds": round(float(self.seconds), 3),
            "duration": round(float(self.duration), 3),
            "chars": int(self.chars),
            "dubbing": bool(self.dubbing),
            "dubbing_seconds": round(float(self.dubbing_seconds or 0), 3),
            "profile": dict(self.profile or {}),
            "result_dir": self.result_dir,
            "kind": self.kind,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "HistoryRecord":
        profile = data.get("profile")
        return cls(
            at=str(data.get("at", "")),
            source=str(data.get("source", "")),
            video=str(data.get("video", "")),
            seconds=float(data.get("seconds") or 0),
            duration=float(data.get("duration") or 0),
            chars=int(data.get("chars") or 0),
            dubbing=bool(data.get("dubbing", False)),
            dubbing_seconds=float(data.get("dubbing_seconds") or 0),
            profile=dict(profile) if isinstance(profile, dict) else {},
            result_dir=str(data.get("result_dir", "")),
            kind=str(data.get("kind", "full")),
            origin=str(data.get("origin", "run")),
        )

    def usable(self) -> bool:
        return (self.kind == "full" and self.seconds > 0
                and self.duration > 0 and self.chars > 0)


def load_history(path: str | os.PathLike | None = None) -> List[HistoryRecord]:
    target = history_path(path)
    if not target.is_file():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    records = []
    for item in data.get("records", []):
        if isinstance(item, dict) and item.get("source"):
            try:
                records.append(HistoryRecord.from_dict(item))
            except (TypeError, ValueError):
                continue
    return records


def save_history(records: Sequence[HistoryRecord], path: str | os.PathLike | None = None) -> None:
    target = history_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    trimmed = list(records)[-MAX_RECORDS:]
    payload = {
        "version": HISTORY_VERSION,
        "records": [record.as_dict() for record in trimmed],
    }
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _record_key(record: HistoryRecord) -> tuple:
    return (record.source, round(record.seconds, 1), record.result_dir or "")


def record_completion(
    source: str | os.PathLike,
    seconds: float,
    duration: float,
    chars: int,
    *,
    dubbing_seconds: float = 0.0,
    profile: Optional[dict] = None,
    result_dir: str | os.PathLike | None = None,
    at: Optional[str] = None,
    kind: str = "full",
    history: str | os.PathLike | None = None,
) -> HistoryRecord:
    """追加一条真实处理记录（成功任务才调用）。同步写盘，供后续估算使用。"""
    source_path = Path(source)
    profile = dict(profile or {})
    # 有配音步骤计时就说明这次确实跑了配音（即使读配置失败也不要把配音算进基础耗时）。
    dubbing = bool(profile.get("dubbing", False)) or float(dubbing_seconds or 0) > 0
    record = HistoryRecord(
        at=at or _now_iso(),
        source=str(source_path),
        video=source_path.name,
        seconds=float(seconds or 0),
        duration=float(duration or 0),
        chars=int(chars or 0),
        dubbing=dubbing,
        dubbing_seconds=float(dubbing_seconds or 0),
        profile=profile,
        result_dir=str(result_dir or ""),
        kind=kind,
        origin="run",
    )
    with _HISTORY_LOCK:
        records = load_history(history)
        key = _record_key(record)
        records = [item for item in records if _record_key(item) != key]
        records.append(record)
        save_history(records, history)
    return record


# ---------------------------------------------------------------------------
# 从 results/ 补录历史
# ---------------------------------------------------------------------------

def _safe_stem(name: str) -> str:
    cleaned = "".join(ch for ch in str(name) if ch not in '<>:"/\\|?*').strip()
    return cleaned.rstrip(". ") or "untitled"


def _find_source_subtitle(archive: Path, stem: str) -> Optional[Path]:
    details = archive / "details"
    for candidate in (
        details / "src.srt",
        details / "src_trans.srt",
        details / "trans.srt",
        archive / f"{stem}.srt",
    ):
        if candidate.is_file():
            return candidate
    return None


def _archive_profile(details: Path, metadata: dict) -> dict:
    raw_profile = metadata.get("profile")
    profile = dict(raw_profile) if isinstance(raw_profile, dict) else {}
    dubbing = (details / "dubbing" / "dub.wav").is_file() or (
        details / "dubbing" / "dub.srt").is_file() or (
        details / "dubbing" / "clips").is_dir()
    profile.setdefault("dubbing", bool(dubbing))
    profile.setdefault("transcription_only", not (details / "trans.srt").is_file())
    profile.setdefault("utterance_mode", True)
    profile.setdefault("polish", (details / "translation_results_polished.xlsx").is_file())
    profile.setdefault("burn", (details / "output_sub.mp4").is_file())
    profile.setdefault("asr_backend", "unknown")
    profile.setdefault("source_language", "unknown")
    for key in ("dubbing", "transcription_only", "utterance_mode", "polish", "burn"):
        profile[key] = bool(profile.get(key, False))
    return profile


def _archive_record(archive: Path, metadata: dict) -> Optional[HistoryRecord]:
    if not bool(metadata.get("ok", True)):
        return None
    source = str(metadata.get("source", "") or "")
    if not source:
        return None
    details = archive / "details"
    stem = _safe_stem(Path(source).stem)
    duration = float(metadata.get("duration") or metadata.get("media_duration")
                     or metadata.get("video_duration") or 0)
    subtitle = _find_source_subtitle(archive, stem)
    # 归档里有 src.srt 时，最后一条字幕的结束时间已经足够接近视频时长；
    # 优先用它，避免为了补录历史去联网/读外置盘探测每个旧视频。
    if duration <= 0 and subtitle is not None:
        duration = srt_end_seconds(subtitle)
    if duration <= 0:
        duration = probe_media_duration(source)
    chars = int(metadata.get("chars") or metadata.get("subtitle_chars") or 0)
    if chars <= 0 and subtitle is not None:
        chars = srt_text_chars(subtitle)
    if duration <= 0 or chars <= 0:
        return None
    profile = _archive_profile(details, metadata)
    dubbing_seconds = float(metadata.get("dubbing_seconds") or 0)
    if dubbing_seconds <= 0:
        dubbing_seconds = _step_seconds(metadata, "配音")
    if dubbing_seconds <= 0 and profile.get("dubbing"):
        dubbing_seconds = clip_span(details / "dubbing" / "clips")
    try:
        at = datetime.fromtimestamp((details / "task.json").stat().st_mtime).isoformat(
            timespec="seconds")
    except OSError:
        at = ""
    return HistoryRecord(
        at=at,
        source=source,
        video=str(metadata.get("video") or Path(source).name),
        seconds=float(metadata.get("seconds") or 0),
        duration=duration,
        chars=chars,
        dubbing=bool(profile.get("dubbing", False)),
        dubbing_seconds=dubbing_seconds,
        profile=profile,
        result_dir=str(archive),
        kind="full",
        origin="archive",
    )


def backfill_from_results(
    results_root: str | os.PathLike | None = None,
    history: Optional[List[HistoryRecord]] = None,
    path: str | os.PathLike | None = None,
) -> int:
    """把 results/ 里已有 task.json 的成功任务补进历史；返回新增条数。"""
    records = list(history) if history is not None else load_history(path)
    if results_root is None:
        try:
            from core.config_utils import load_key_or

            results_root = str(load_key_or("output.results_dir", "./results"))
        except Exception:
            results_root = "./results"
    root = Path(results_root)
    if not root.is_dir():
        return 0
    known = {_record_key(record) for record in records}
    # 轻量去重键：同一 source + 耗时基本就是同一次运行；先跳过再去构建记录，
    # 否则每次校准都会为旧归档重新探测一遍时长（外置盘/网络盘会非常慢）。
    known_light = {(record.source, round(record.seconds, 1)) for record in records}
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return 0
    added = 0
    for archive in entries:
        if not archive.is_dir() or archive.name.endswith("_failed"):
            continue
        metadata_path = archive / "details" / "task.json"
        if not metadata_path.is_file():
            continue
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(metadata, dict):
            continue
        source = str(metadata.get("source", "") or "")
        try:
            seconds = round(float(metadata.get("seconds") or 0), 1)
        except (TypeError, ValueError):
            seconds = 0.0
        if source and (source, seconds) in known_light:
            continue
        record = _archive_record(archive, metadata)
        if record is None or not record.usable():
            continue
        key = _record_key(record)
        if key in known:
            continue
        records.append(record)
        known.add(key)
        added += 1
    if added:
        save_history(records, path)
    return added


def ensure_history(
    path: str | os.PathLike | None = None,
    results_root: str | os.PathLike | None = None,
) -> List[HistoryRecord]:
    """读历史；首次/有新归档时补录。幂等，可安全重复调用。"""
    with _HISTORY_LOCK:
        records = load_history(path)
        backfill_from_results(results_root, records, path=path)
        return load_history(path)


# ---------------------------------------------------------------------------
# 模型拟合
# ---------------------------------------------------------------------------

@dataclass
class DurationModel:
    samples: int = 0
    base_per_second: float = DEFAULT_BASE_PER_SECOND
    base_per_char: float = DEFAULT_BASE_PER_CHAR
    overhead: float = DEFAULT_OVERHEAD
    dubbing_per_char: float = DEFAULT_DUBBING_PER_CHAR
    chars_per_second: float = DEFAULT_CHARS_PER_SECOND
    burn_per_second: float = DEFAULT_BURN_PER_SECOND
    polish_per_char: float = DEFAULT_POLISH_PER_CHAR
    transcription_text_factor: float = DEFAULT_TRANSCRIPTION_TEXT_FACTOR
    base_mape: float = 0.0
    dubbing_mape: float = 0.0
    updated_at: str = ""
    source: str = "default"


def _weighted_median(values: Sequence[float], weights: Sequence[float]) -> float:
    pairs = sorted((float(value), max(0.0, float(weight)))
                   for value, weight in zip(values, weights))
    total = sum(weight for _, weight in pairs)
    if total <= 0:
        return statistics.median(values) if values else 0.0
    running = 0.0
    for value, weight in pairs:
        running += weight
        if running >= total / 2:
            return value
    return pairs[-1][0]


def _fit_nonnegative(rows: Sequence[Sequence[float]], targets: Sequence[float],
                     initial: Sequence[float], iterations: int = 800) -> List[float]:
    """带初值的非负最小二乘（坐标下降；纯 numpy，不依赖 scipy）。"""
    import numpy as np

    matrix = np.asarray(rows, dtype=float)
    vector = np.asarray(targets, dtype=float)
    weights = np.maximum(np.asarray(initial, dtype=float), 0.0)
    if weights.sum() <= 0:
        weights = np.ones_like(weights)
    diagonal = (matrix * matrix).sum(axis=0)
    for _ in range(iterations):
        largest = 0.0
        for column in range(matrix.shape[1]):
            if diagonal[column] <= 0:
                continue
            residual = vector - matrix @ weights + matrix[:, column] * weights[column]
            updated = max(0.0, float(matrix[:, column] @ residual / diagonal[column]))
            largest = max(largest, abs(updated - weights[column]))
            weights[column] = updated
        if largest < 1e-7:
            break
    return [float(value) for value in weights]


def calibrate(records: Sequence[HistoryRecord]) -> DurationModel:
    """从历史记录拟合模型；样本不足时返回默认系数。"""
    model = DurationModel()
    usable = [record for record in records if record.usable()]
    if not usable:
        return model
    model.samples = len(usable)
    model.updated_at = _now_iso()
    model.source = "history"

    densities = [record.chars / record.duration for record in usable]
    model.chars_per_second = _clamp(
        _weighted_median(densities, [record.duration for record in usable]),
        3.0, 40.0)

    # 配音：优先用真实步骤耗时；旧归档用 clips 的时间跨度近似。
    dub_ratios = []
    dub_weights = []
    for record in usable:
        if not record.dubbing:
            continue
        seconds = record.dubbing_seconds
        if seconds <= 0 and record.result_dir:
            seconds = clip_span(Path(record.result_dir) / "details" / "dubbing" / "clips")
        if seconds > 0 and record.chars > 0:
            dub_ratios.append(seconds / record.chars)
            dub_weights.append(record.chars)
    if dub_ratios:
        model.dubbing_per_char = _clamp(
            _weighted_median(dub_ratios, dub_weights), 0.02, 0.80)
        predictions = [model.dubbing_per_char * chars for chars in dub_weights]
        model.dubbing_mape = 100.0 * statistics.fmean(
            abs(pred - ratio * chars) / (ratio * chars)
            for pred, ratio, chars in zip(predictions, dub_ratios, dub_weights))

    # 基础流水线：从总耗时里减掉配音部分。
    rows, targets, expected = [], [], []
    for record in usable:
        dubbing_seconds = 0.0
        if record.dubbing:
            dubbing_seconds = record.dubbing_seconds
            if dubbing_seconds <= 0 and record.result_dir:
                dubbing_seconds = clip_span(
                    Path(record.result_dir) / "details" / "dubbing" / "clips")
            if dubbing_seconds <= 0:
                dubbing_seconds = model.dubbing_per_char * record.chars
        base = max(0.0, record.seconds - dubbing_seconds)
        rows.append([record.duration, float(record.chars), 1.0])
        targets.append(base)
        expected.append(base)

    # 先验样本：让「静音视频」和「纯文本」两端有约束，避免小样本把系数
    # 拟合到负数或某个特征独占。权重按 sqrt(w) 折进行与目标。
    priors = (
        ((600.0, 0.0, 1.0), DEFAULT_BASE_PER_SECOND * 600.0, 3.0),
        ((0.0, 8000.0, 1.0), DEFAULT_BASE_PER_CHAR * 8000.0, 3.0),
        ((300.0, 3000.0, 1.0),
         DEFAULT_BASE_PER_SECOND * 300.0 + DEFAULT_BASE_PER_CHAR * 3000.0, 1.0),
    )
    for features, target, weight in priors:
        scale = math.sqrt(weight)
        rows.append([value * scale for value in features])
        targets.append(target * scale)

    fitted = _fit_nonnegative(
        rows, targets,
        [DEFAULT_BASE_PER_SECOND, DEFAULT_BASE_PER_CHAR, DEFAULT_OVERHEAD])
    model.base_per_second = _clamp(fitted[0], 0.01, 1.20)
    model.base_per_char = _clamp(fitted[1], 0.001, 0.30)
    model.overhead = _clamp(fitted[2], 0.0, 600.0)

    if expected:
        predictions = [
            model.base_per_second * record.duration
            + model.base_per_char * record.chars + model.overhead
            for record in usable
        ]
        model.base_mape = 100.0 * statistics.fmean(
            abs(pred - actual) / actual if actual > 0 else 0.0
            for pred, actual in zip(predictions, expected))
    return model


def load_model(
    force: bool = False,
    path: str | os.PathLike | None = None,
) -> DurationModel:
    """读历史并校准；按文件 mtime/size 缓存，避免每个任务重复拟合。"""
    target = history_path(path)
    try:
        stat = target.stat()
        key = (str(target.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = (str(target), 0, 0)
    with _CACHE_LOCK:
        if not force and _MODEL_CACHE["key"] == key and _MODEL_CACHE["model"] is not None:
            return _MODEL_CACHE["model"]
    model = calibrate(load_history(path))
    with _CACHE_LOCK:
        _MODEL_CACHE["key"] = key
        _MODEL_CACHE["model"] = model
    return model


def invalidate_model() -> None:
    with _CACHE_LOCK:
        _MODEL_CACHE["key"] = None
        _MODEL_CACHE["model"] = None


# ---------------------------------------------------------------------------
# 估算
# ---------------------------------------------------------------------------

def _find_archive_dir(source: Path) -> Optional[Path]:
    try:
        from core.config_utils import load_key_or

        root = Path(str(load_key_or("output.results_dir", "./results")))
    except Exception:
        root = Path("./results")
    archive = root / _safe_stem(source.stem)
    return archive if archive.is_dir() else None


def _find_archive_text(source: Path) -> Optional[Path]:
    archive = _find_archive_dir(source)
    if archive is None:
        return None
    details = archive / "details"
    for candidate in (
        details / "src.srt",
        details / "src_trans.srt",
        details / "trans.srt",
        archive / f"{_safe_stem(source.stem)}.srt",
    ):
        if candidate.is_file():
            return candidate
    return None


def resolve_duration(source: str | os.PathLike, result_dir: str | os.PathLike | None = None) -> float:
    """优先读归档时长；没有就 ffprobe，再退回字幕结束时间。

    有结果目录时先用归档里的 `src.srt`/顶层字幕估时长：最后一条字幕的结束时间
    与视频总长只差片尾几秒，但不需要再读外置盘/网络盘上的源视频（旧归档尤其慢）。
    """
    if result_dir:
        archive = Path(result_dir)
        metadata_path = archive / "details" / "task.json"
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(metadata, dict):
                    for key in ("duration", "media_duration", "video_duration"):
                        value = float(metadata.get(key) or 0)
                        if value > 0:
                            return value
            except (OSError, ValueError, TypeError):
                pass
        stem = _safe_stem(Path(source).stem)
        for candidate in (
            archive / "details" / "src.srt",
            archive / "details" / "trans.srt",
            archive / f"{stem}.srt",
        ):
            if candidate.is_file():
                value = srt_end_seconds(candidate)
                if value > 0:
                    return value
    value = probe_media_duration(source)
    if value > 0:
        return value
    source_path = Path(source)
    candidate = source_path.with_suffix(".srt")
    if candidate.is_file():
        return srt_end_seconds(candidate)
    return 0.0


def resolve_chars(
    source: str | os.PathLike,
    duration: float,
    model: DurationModel,
    known_chars: int = 0,
    result_dir: str | os.PathLike | None = None,
) -> tuple[int, str]:
    """返回 (字数, 来源)。来源：known / archive / duration。

    刻意**不读视频旁的 `<同名>.srt`**：那可能是上一次处理复制回去的译文/双语字幕，
    字数与原文文本量不是一回事（用户要求“先按时长估，真实字幕出来后再更新”）。
    只有 results 里归档的 `details/src.srt` 才是本流程产出的真实原文。
    """
    if known_chars and known_chars > 0:
        return int(known_chars), "known"
    if result_dir:
        archive = Path(result_dir)
        stem = _safe_stem(Path(source).stem)
        for candidate in (
            archive / "details" / "src.srt",
            archive / "details" / "src_trans.srt",
            archive / "details" / "trans.srt",
            archive / f"{stem}.srt",
        ):
            if candidate.is_file():
                chars = srt_text_chars(candidate)
                if chars > 0:
                    return chars, "archive"
    archived = _find_archive_text(Path(source))
    if archived is not None:
        chars = srt_text_chars(archived)
        if chars > 0:
            return chars, "archive"
    if duration > 0:
        return max(1, int(round(duration * model.chars_per_second))), "duration"
    return 0, "none"


def estimate_values(
    duration: float,
    chars: int,
    profile: Optional[dict] = None,
    model: Optional[DurationModel] = None,
) -> dict:
    """纯计算：给定视频时长/文本量/设置，返回预估耗时（秒）和区间。"""
    model = model or load_model()
    profile = {} if profile is None else dict(profile)
    duration = max(0.0, float(duration or 0))
    chars = max(0, int(chars or 0))
    text_factor = (model.transcription_text_factor
                   if profile.get("transcription_only") else 1.0)
    base = (model.base_per_second * duration
            + model.base_per_char * chars * text_factor
            + model.overhead)
    dubbing = model.dubbing_per_char * chars if profile.get("dubbing") else 0.0
    burn = model.burn_per_second * duration if profile.get("burn") else 0.0
    polish = model.polish_per_char * chars if profile.get("polish") else 0.0
    seconds = max(0.0, base + dubbing + burn + polish)
    spread = min(0.40, max(0.15, (model.base_mape + model.dubbing_mape) / 100.0))
    low = max(0.0, seconds * (1.0 - spread))
    high = seconds * (1.0 + spread)
    return {
        "seconds": seconds,
        "low": low,
        "high": high,
        "spread": spread,
        "base": base,
        "dubbing": dubbing,
        "burn": burn,
        "polish": polish,
        "samples": model.samples,
        "model_source": model.source,
    }


def _format_basis(profile: dict) -> str:
    parts = ["配音开" if profile.get("dubbing") else "无配音"]
    if profile.get("transcription_only"):
        parts.append("仅转录")
    if profile.get("burn"):
        parts.append("压制")
    if profile.get("polish"):
        parts.append("润色")
    return " · ".join(parts)


def estimate_path(
    source: str | os.PathLike,
    *,
    model: Optional[DurationModel] = None,
    profile: Optional[dict] = None,
    known_duration: Optional[float] = None,
    known_chars: Optional[int] = None,
    result_dir: str | os.PathLike | None = None,
) -> dict:
    """估算一个视频；返回可直接喂给界面的字典。"""
    source_path = Path(source)
    model = model or load_model()
    profile = current_profile() if profile is None else dict(profile)
    # 没有显式结果目录时，按视频名找一次旧归档：重跑/重启恢复的条目可以
    # 直接读归档时长与原文，不用再探测外置盘上的源视频。
    effective_result_dir = result_dir or _find_archive_dir(source_path)
    duration = float(known_duration or 0)
    if duration <= 0:
        duration = resolve_duration(source_path, effective_result_dir)
    chars, chars_source = resolve_chars(
        source_path, duration, model, int(known_chars or 0),
        result_dir=effective_result_dir)
    values = estimate_values(duration, chars, profile, model)
    if duration <= 0 and chars <= 0:
        return {
            "path": str(source_path),
            "duration": 0.0,
            "chars": 0,
            "chars_source": "none",
            "estimate": 0.0,
            "low": 0.0,
            "high": 0.0,
            "note": "无法读取视频时长，暂时无法估算",
            "samples": model.samples,
            "profile": profile,
        }
    samples_text = (f"按 {model.samples} 条历史" if model.samples
                    else "按默认经验值")
    chars_text = f"字幕约 {chars:,} 字" + ("（按时长估算）" if chars_source == "duration" else "（真实字幕）")
    note = (f"{samples_text} · {chars_text} · {_format_basis(profile)} · "
            f"预计 {format_seconds(values['seconds'])}"
            f"（{format_seconds(values['low'])}–{format_seconds(values['high'])}）")
    return {
        "path": str(source_path),
        "duration": duration,
        "chars": chars,
        "chars_source": chars_source,
        "estimate": values["seconds"],
        "low": values["low"],
        "high": values["high"],
        "note": note,
        "samples": model.samples,
        "profile": profile,
    }


def format_seconds(seconds: float) -> str:
    """秒数 → HH:MM:SS（与主窗口的耗时列一致）。"""
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    total = max(0, total)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"
