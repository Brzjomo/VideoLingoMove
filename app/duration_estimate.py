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
DEFAULT_DUBBING_PER_CHAR = 0.162    # 配音：每个译文字符（旧口径/兼容）
DEFAULT_CHARS_PER_SECOND = 13.0     # 没有字幕时：每秒视频约多少原文字符
DEFAULT_BURN_PER_SECOND = 0.15      # 压制字幕：每秒视频
DEFAULT_POLISH_PER_CHAR = 0.010     # 逐行润色：每个字符
DEFAULT_TRANSCRIPTION_TEXT_FACTOR = 0.40  # 仅转录时文本相关开销的比例

# 分阶段 & 并行算力先验常量（v4.4+，无历史或新规格冷启动时兜底）
DEFAULT_ASR_PER_SECOND = 0.36
DEFAULT_ASR_OVERHEAD = 50.0
DEFAULT_TRANSLATE_PER_CHAR = 0.003
DEFAULT_TRANSLATE_OVERHEAD = 15.0
DEFAULT_DEMUCS_PER_SECOND = 0.15
DEFAULT_TRANS_CHARS_PER_SECOND = 5.7
DEFAULT_TRANS_PER_SRC_CHAR = 0.40
LANG_TRANS_PER_SRC_CHAR = {
    "en": 0.40,
    "de": 0.38,
    "fr": 0.38,
    "es": 0.39,
    "pt": 0.39,
    "ru": 0.42,
    "it": 0.39,
    "ja": 0.82,
    "ko": 0.85,
    "zh": 1.00,
}
DEFAULT_DUBBING_LOCAL_PER_TRANS_CHAR = 0.41
DEFAULT_DUBBING_LOCAL_BOOT = 45.0
DEFAULT_DUBBING_POST_PER_SECOND = 0.06
DEFAULT_DUBBING_POST_OVERHEAD = 10.0
DEFAULT_COLAB_BOOT_BY_VARIANT = {
    "0.5b": 220.0,
    "tiny": 340.0,
}
COLAB_GPU_SPEED_FACTOR = {
    "T4": 0.55,
    "V100": 0.85,
    "L4": 0.90,
    "G4": 0.95,
    "A10G": 0.95,
    "A100": 1.35,
    "H100": 1.60,
}
DUBBING_VARIANT_SPEED_FACTOR = {
    "0.5b": 1.0,
    "tiny": 0.60,
}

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


def probe_media_duration(
    path: str | os.PathLike | None,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> float:
    """用 ffprobe 读时长；失败返回 0（估算据此降级，不抛给界面）。"""
    if path is None:
        return 0.0
    if cancel_event is not None and cancel_event.is_set():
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
    cancelled = False
    try:
        from core.step1_input import probe_duration

        # 后台估算允许降级：网络盘上 ffprobe 可能卡很久，8 秒读不到就放弃。
        if cancel_event is not None:
            value = float(probe_duration(str(target), timeout=8, cancel_event=cancel_event))
        else:
            value = float(probe_duration(str(target), timeout=8))
    except Exception:
        value = 0.0
        cancelled = bool(cancel_event is not None and cancel_event.is_set())
    if not math.isfinite(value) or value < 0:
        value = 0.0
    if not cancelled:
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


def _resolve_colab_accelerator_nonblocking(configured: str, colab_variant: str) -> str:
    """非阻塞解析 Colab GPU 型号（只读内存快照与本地账号缓存，绝不发网络请求）。"""
    choice = str(configured or "auto").strip().upper()
    if choice and choice != "AUTO":
        return choice
    try:
        from core.dubbing.colab_api import ordered_accelerators
        from core.dubbing.colab_pool import get_colab_pool

        pool = get_colab_pool()
        for snap in pool.snapshot():
            if snap.get("status") in ("ready", "busy", "starting") and snap.get("accelerator"):
                return str(snap["accelerator"]).strip().upper()
        cached = pool.get_cached_account_info(model_variant=colab_variant)
        if cached is not None and cached[0].eligible_gpus:
            ordered = ordered_accelerators(cached[0].eligible_gpus, model_variant=colab_variant)
            if ordered:
                return str(ordered[0]).strip().upper()
    except Exception:
        pass
    return "L4" if str(colab_variant or "0.5b").strip().lower() == "tiny" else "T4"


def live_colab_warm_slots(profile: Optional[dict] = None) -> int:
    """返回当前 Colab 池里可直接复用（ready/busy 且配置匹配）的热实例数。"""
    profile = profile or {}
    mode = str(profile.get("dubbing_execution_mode") or "local").strip().lower()
    if not profile.get("dubbing") or mode not in ("hybrid", "colab_only"):
        return 0
    wanted_variant = str(profile.get("dubbing_colab_variant") or "0.5b").strip().lower()
    wanted_acc = str(profile.get("colab_accelerator_raw") or "auto").strip().upper()
    try:
        from core.dubbing.colab_pool import get_colab_pool

        warm = 0
        for snap in get_colab_pool().snapshot():
            if snap.get("status") not in ("ready", "busy"):
                continue
            if str(snap.get("model_variant") or "").strip().lower() != wanted_variant:
                continue
            if wanted_acc not in ("", "AUTO"):
                if str(snap.get("accelerator") or "").strip().upper() != wanted_acc:
                    continue
            warm += 1
        return warm
    except Exception:
        return 0


def current_profile() -> dict:
    """当前设置里会影响处理耗时的部分。只用于估算与记录，不参与业务判断。"""
    try:
        from core.config_utils import load_key_or
        from core.dubbing.reference import infer_local_model_variant, resolve_colab_model_variant

        local_model = str(load_key_or("dubbing.model", "") or "")
        local_variant = infer_local_model_variant(local_model)
        colab_variant = resolve_colab_model_variant(
            local_model,
            str(load_key_or("dubbing.colab.model_variant", "follow_local") or "follow_local"),
        )
        exec_mode = str(load_key_or("dubbing.execution_mode", "local") or "local").strip().lower()
        if exec_mode not in ("local", "hybrid", "colab_only"):
            exec_mode = "local"
        raw_acc = str(load_key_or("dubbing.colab.accelerator", "auto") or "auto")
        resolved_acc = _resolve_colab_accelerator_nonblocking(raw_acc, colab_variant)
        try:
            colab_count = max(1, min(4, int(load_key_or("dubbing.colab.instance_count", 1) or 1)))
        except (TypeError, ValueError):
            colab_count = 1
        return {
            "dubbing": bool(load_key_or("dubbing.enabled", False)),
            "transcription_only": bool(load_key_or("transcription_only", False)),
            "utterance_mode": bool(load_key_or("translation.utterance_mode", False)),
            "polish": bool(load_key_or("subtitle.polish_translation", False)),
            "burn": _burn_enabled(),
            "demucs": bool(load_key_or("demucs", False)),
            "llm_sentence_split": bool(load_key_or("llm_sentence_split", True)),
            "asr_backend": str(load_key_or("asr.backend", "auto") or "auto"),
            "source_language": str(load_key_or("whisper.language", "auto") or "auto"),
            "dubbing_execution_mode": exec_mode,
            "dubbing_local_variant": local_variant,
            "dubbing_colab_variant": colab_variant,
            "colab_instance_count": colab_count,
            "colab_accelerator": resolved_acc,
            "colab_accelerator_raw": raw_acc,
            "prefer_numeric_remote": bool(load_key_or("dubbing.colab.prefer_numeric_remote", True)),
        }
    except Exception:
        return {
            "dubbing": False,
            "transcription_only": False,
            "utterance_mode": False,
            "polish": False,
            "burn": False,
            "demucs": False,
            "llm_sentence_split": True,
            "asr_backend": "auto",
            "source_language": "auto",
            "dubbing_execution_mode": "local",
            "dubbing_local_variant": "0.5b",
            "dubbing_colab_variant": "0.5b",
            "colab_instance_count": 1,
            "colab_accelerator": "L4",
            "colab_accelerator_raw": "auto",
            "prefer_numeric_remote": True,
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
    trans_chars: int = 0
    groups: int = 0
    tts_cache_hits: int = 0
    step_seconds: dict = field(default_factory=dict)
    asr_cache_hit: bool = False
    dubbing_telemetry: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        payload = {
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
        if self.trans_chars:
            payload["trans_chars"] = int(self.trans_chars)
        if self.groups:
            payload["groups"] = int(self.groups)
        if self.tts_cache_hits:
            payload["tts_cache_hits"] = int(self.tts_cache_hits)
        if self.step_seconds:
            payload["step_seconds"] = {
                str(k): round(float(v), 3) for k, v in self.step_seconds.items()
            }
        if self.asr_cache_hit:
            payload["asr_cache_hit"] = True
        if self.dubbing_telemetry:
            payload["dubbing_telemetry"] = dict(self.dubbing_telemetry)
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "HistoryRecord":
        profile = data.get("profile")
        steps = data.get("step_seconds")
        telemetry = data.get("dubbing_telemetry")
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
            trans_chars=int(data.get("trans_chars") or 0),
            groups=int(data.get("groups") or 0),
            tts_cache_hits=int(data.get("tts_cache_hits") or 0),
            step_seconds=dict(steps) if isinstance(steps, dict) else {},
            asr_cache_hit=bool(data.get("asr_cache_hit", False)),
            dubbing_telemetry=dict(telemetry) if isinstance(telemetry, dict) else {},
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
    trans_chars: int = 0,
    groups: int = 0,
    tts_cache_hits: int = 0,
    step_seconds: Optional[dict] = None,
    asr_cache_hit: bool = False,
    dubbing_telemetry: Optional[dict] = None,
) -> HistoryRecord:
    """追加一条真实处理记录（成功任务才调用）。同步写盘，供后续估算使用。"""
    source_path = Path(source)
    profile = dict(profile or {})
    # 有配音步骤计时就说明这次确实跑了配音（即使读配置失败也不要把配音算进基础耗时）。
    dubbing = bool(profile.get("dubbing", False)) or float(dubbing_seconds or 0) > 0
    steps = {str(k): float(v or 0) for k, v in (step_seconds or {}).items()}
    if not asr_cache_hit and duration > 30:
        asr_s = _step_seconds({"step_seconds": steps}, "转录")
        if 0 < asr_s < 3.0:
            asr_cache_hit = True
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
        trans_chars=int(trans_chars or 0),
        groups=int(groups or 0),
        tts_cache_hits=int(tts_cache_hits or 0),
        step_seconds=steps,
        asr_cache_hit=bool(asr_cache_hit),
        dubbing_telemetry=dict(dubbing_telemetry or {}),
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


def _read_dubbing_archive_meta(details: Path) -> dict:
    """读取归档 details/dubbing/dubbing.json 里的统计与算力遥测（无文件返回 {}）。"""
    path = details / "dubbing" / "dubbing.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _archive_record(
    archive: Path,
    metadata: dict,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[HistoryRecord]:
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
        duration = (
            probe_media_duration(source, cancel_event=cancel_event)
            if cancel_event is not None else probe_media_duration(source)
        )
    chars = int(metadata.get("chars") or metadata.get("subtitle_chars") or 0)
    if chars <= 0 and subtitle is not None:
        chars = srt_text_chars(subtitle)
    if duration <= 0 or chars <= 0:
        return None
    profile = _archive_profile(details, metadata)
    trans_chars = int(metadata.get("trans_chars") or 0)
    if trans_chars <= 0 and (details / "trans.srt").is_file():
        trans_chars = srt_text_chars(details / "trans.srt")
    raw_steps = metadata.get("step_seconds")
    step_seconds = (
        {str(k): float(v or 0) for k, v in raw_steps.items()}
        if isinstance(raw_steps, dict) else {}
    )
    asr_s = _step_seconds(metadata, "转录")
    asr_cache_hit = bool(metadata.get("asr_cache_hit", False)) or (0 < asr_s < 3.0 and duration > 30.0)
    dub_meta = _read_dubbing_archive_meta(details)
    groups = int(dub_meta.get("groups") or 0)
    tts_cache = dub_meta.get("tts_cache") if isinstance(dub_meta.get("tts_cache"), dict) else {}
    tts_cache_hits = int(tts_cache.get("hits") or 0)
    if dub_meta.get("execution_mode"):
        profile["dubbing_execution_mode"] = str(dub_meta["execution_mode"]).lower()
    if dub_meta.get("colab_model"):
        profile["dubbing_colab_variant"] = str(dub_meta["colab_model"]).lower()
    dubbing_telemetry = (
        dict(metadata.get("dubbing_telemetry"))
        if isinstance(metadata.get("dubbing_telemetry"), dict) and metadata.get("dubbing_telemetry")
        else (dict(dub_meta.get("telemetry")) if isinstance(dub_meta.get("telemetry"), dict) else {})
    )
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
        trans_chars=trans_chars,
        groups=groups,
        tts_cache_hits=tts_cache_hits,
        step_seconds=step_seconds,
        asr_cache_hit=asr_cache_hit,
        dubbing_telemetry=dubbing_telemetry,
    )


def _enrich_existing_record(record: HistoryRecord) -> bool:
    """用本地 results/ 里已有的轻量元数据补全旧记录（不调 ffprobe，幂等）。"""
    if not record.result_dir:
        return False
    archive = Path(record.result_dir)
    details = archive / "details"
    if not details.is_dir():
        return False
    changed = False
    if record.trans_chars <= 0 and (details / "trans.srt").is_file():
        tc = srt_text_chars(details / "trans.srt")
        if tc > 0:
            record.trans_chars = tc
            changed = True
    if not record.step_seconds and (details / "task.json").is_file():
        try:
            meta = json.loads((details / "task.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        if isinstance(meta, dict):
            raw_steps = meta.get("step_seconds")
            if isinstance(raw_steps, dict) and raw_steps:
                record.step_seconds = {str(k): float(v or 0) for k, v in raw_steps.items()}
                changed = True
            asr_s = _step_seconds(meta, "转录")
            if not record.asr_cache_hit and 0 < asr_s < 3.0 and record.duration > 30.0:
                record.asr_cache_hit = True
                changed = True
            if record.dubbing_seconds <= 0:
                ds = float(meta.get("dubbing_seconds") or 0) or _step_seconds(meta, "配音")
                if ds > 0:
                    record.dubbing_seconds = ds
                    changed = True
    if record.dubbing and (record.groups <= 0 or not record.dubbing_telemetry):
        dub_meta = _read_dubbing_archive_meta(details)
        if dub_meta:
            groups = int(dub_meta.get("groups") or 0)
            tts_cache = dub_meta.get("tts_cache") if isinstance(dub_meta.get("tts_cache"), dict) else {}
            hits = int(tts_cache.get("hits") or 0)
            if groups > 0 and record.groups <= 0:
                record.groups = groups
                record.tts_cache_hits = hits
                changed = True
            if dub_meta.get("execution_mode") and not record.profile.get("dubbing_execution_mode"):
                record.profile["dubbing_execution_mode"] = str(dub_meta["execution_mode"]).lower()
                changed = True
            if dub_meta.get("colab_model") and not record.profile.get("dubbing_colab_variant"):
                record.profile["dubbing_colab_variant"] = str(dub_meta["colab_model"]).lower()
                changed = True
            telem = dub_meta.get("telemetry")
            if isinstance(telem, dict) and telem and not record.dubbing_telemetry:
                record.dubbing_telemetry = dict(telem)
                changed = True
    return changed


def backfill_from_results(
    results_root: str | os.PathLike | None = None,
    history: Optional[List[HistoryRecord]] = None,
    path: str | os.PathLike | None = None,
    *,
    cancel_event: Optional[threading.Event] = None,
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
    enriched = False
    for record in records:
        if _enrich_existing_record(record):
            enriched = True
    known = {_record_key(record) for record in records}
    # 轻量去重键：同一 source + 耗时基本就是同一次运行；先跳过再去构建记录，
    # 否则每次校准都会为旧归档重新探测一遍时长（外置盘/网络盘会非常慢）。
    known_light = {(record.source, round(record.seconds, 1)) for record in records}
    try:
        entries = sorted(root.iterdir())
    except OSError:
        if enriched:
            save_history(records, path)
        return 0
    added = 0
    for archive in entries:
        if cancel_event is not None and cancel_event.is_set():
            break
        if not archive.is_dir() or archive.name.endswith(("_failed", "_skipped", "_asr")):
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
        record = (
            _archive_record(archive, metadata, cancel_event=cancel_event)
            if cancel_event is not None else _archive_record(archive, metadata)
        )
        if record is None or not record.usable():
            continue
        key = _record_key(record)
        if key in known:
            continue
        records.append(record)
        known.add(key)
        added += 1
    if added or enriched:
        save_history(records, path)
    return added


def ensure_history(
    path: str | os.PathLike | None = None,
    results_root: str | os.PathLike | None = None,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> List[HistoryRecord]:
    """读历史；首次/有新归档时补录。幂等，可安全重复调用。"""
    with _HISTORY_LOCK:
        records = load_history(path)
        if cancel_event is not None:
            backfill_from_results(results_root, records, path=path, cancel_event=cancel_event)
        else:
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
    # 分阶段 & 并行算力模型参数（v4.4+）
    asr_per_second: float = DEFAULT_ASR_PER_SECOND
    asr_overhead: float = DEFAULT_ASR_OVERHEAD
    translate_per_char: float = DEFAULT_TRANSLATE_PER_CHAR
    translate_overhead: float = DEFAULT_TRANSLATE_OVERHEAD
    demucs_per_second: float = DEFAULT_DEMUCS_PER_SECOND
    trans_chars_per_second: float = DEFAULT_TRANS_CHARS_PER_SECOND
    trans_per_src_char: float = DEFAULT_TRANS_PER_SRC_CHAR
    dubbing_local_per_trans_char: float = DEFAULT_DUBBING_LOCAL_PER_TRANS_CHAR
    dubbing_local_boot: float = DEFAULT_DUBBING_LOCAL_BOOT
    dubbing_post_per_second: float = DEFAULT_DUBBING_POST_PER_SECOND
    dubbing_post_overhead: float = DEFAULT_DUBBING_POST_OVERHEAD
    local_rate_by_variant: dict = field(default_factory=dict)
    colab_rate_by_gpu: dict = field(default_factory=dict)
    colab_boot_by_variant: dict = field(default_factory=dict)
    has_stage_model: bool = False
    stage_samples: int = 0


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


def _time_decay_weights(records: Sequence[HistoryRecord], half_life: float = 24.0) -> List[float]:
    """按时间排序的指数衰减权重：越近的记录权重越高，旧记录半衰期为 half_life 条。"""
    n = len(records)
    if n == 0:
        return []
    indexed = sorted(range(n), key=lambda idx: (records[idx].at or "", idx))
    weights = [1.0] * n
    for rank, idx in enumerate(indexed):
        age = (n - 1) - rank
        weights[idx] = 0.5 ** (age / max(1.0, float(half_life)))
    return weights


def _prior_local_rate(variant: str) -> float:
    base = 1.0 / DEFAULT_DUBBING_LOCAL_PER_TRANS_CHAR
    return base * DUBBING_VARIANT_SPEED_FACTOR.get(str(variant or "0.5b").lower(), 1.0)


def _prior_colab_rate(gpu: str, variant: str) -> float:
    base = 1.0 / DEFAULT_DUBBING_LOCAL_PER_TRANS_CHAR
    gfactor = COLAB_GPU_SPEED_FACTOR.get(str(gpu or "L4").upper(), 0.90)
    vfactor = DUBBING_VARIANT_SPEED_FACTOR.get(str(variant or "0.5b").lower(), 1.0)
    return base * gfactor * vfactor


def _step_sum_matching(steps: dict, keywords: tuple[str, ...]) -> float:
    if not isinstance(steps, dict):
        return 0.0
    total = 0.0
    for label, seconds in steps.items():
        text = str(label)
        if any(kw in text for kw in keywords):
            try:
                total += max(0.0, float(seconds or 0))
            except (TypeError, ValueError):
                pass
    return total


def _is_asr_cache_record(record: HistoryRecord) -> bool:
    if record.asr_cache_hit:
        return True
    asr_s = _step_sum_matching(record.step_seconds, ("转录",))
    return 0 < asr_s < 3.0 and record.duration > 30.0


def _parallel_efficiency(worker_count: int) -> float:
    if worker_count <= 1:
        return 1.0
    return {2: 0.94, 3: 0.89, 4: 0.85}.get(worker_count, 0.82)


def solve_parallel_makespan(work: float, workers: Sequence[tuple[float, float]]) -> float:
    """求解分段线性方程 sum_i rate_i * max(0, T - boot_i) = work 的精确完成时间 T。"""
    if work <= 0:
        return 0.0
    active = [(max(0.0, float(boot)), max(0.0, float(rate))) for boot, rate in workers if rate > 0]
    if not active:
        return 0.0
    events = sorted({boot for boot, _ in active})
    for idx, t0 in enumerate(events):
        done_at_t0 = sum(rate * max(0.0, t0 - boot) for boot, rate in active)
        if done_at_t0 >= work - 1e-9:
            return t0
        if idx + 1 < len(events):
            t1 = events[idx + 1]
            done_at_t1 = sum(rate * max(0.0, t1 - boot) for boot, rate in active)
            if done_at_t1 >= work:
                slope = sum(rate for boot, rate in active if boot <= t0 + 1e-9)
                return t0 + (work - done_at_t0) / max(1e-9, slope)
        else:
            slope = sum(rate for _, rate in active)
            return t0 + (work - done_at_t0) / max(1e-9, slope)
    return events[0]


def calibrate(records: Sequence[HistoryRecord]) -> DurationModel:
    """从历史记录拟合分阶段模型与配音算力速率；样本不足时返回默认系数。"""
    model = DurationModel()
    usable = [record for record in records if record.usable()]
    if not usable:
        return model
    model.samples = len(usable)
    model.updated_at = _now_iso()
    model.source = "history"
    decay_weights = _time_decay_weights(usable)

    densities = [record.chars / record.duration for record in usable]
    model.chars_per_second = _clamp(
        _weighted_median(densities, [record.duration * w for record, w in zip(usable, decay_weights)]),
        3.0, 40.0)

    # 译文字数密度与译/原比（用于配音与跨语种估算）
    trans_densities = []
    trans_d_weights = []
    trans_src_ratios = []
    trans_src_weights = []
    for record, decay in zip(usable, decay_weights):
        if record.trans_chars > 0:
            trans_densities.append(record.trans_chars / record.duration)
            trans_d_weights.append(record.duration * decay)
            if record.chars > 0:
                trans_src_ratios.append(record.trans_chars / record.chars)
                trans_src_weights.append(record.chars * decay)
    if trans_densities:
        model.trans_chars_per_second = _clamp(
            _weighted_median(trans_densities, trans_d_weights), 2.0, 15.0)
    if trans_src_ratios:
        model.trans_per_src_char = _clamp(
            _weighted_median(trans_src_ratios, trans_src_weights), 0.20, 1.20)

    # ------------------------------------------------------------------
    # 1) 分阶段基础流水线校准（ASR / 翻译 / 润色 / 压制）
    # ------------------------------------------------------------------
    asr_rows, asr_targets, asr_actuals = [], [], []
    tr_rows, tr_targets, tr_actuals = [], [], []
    polish_ratios, polish_weights = [], []
    burn_ratios, burn_weights = [], []

    for record, decay in zip(usable, decay_weights):
        steps = record.step_seconds or {}
        if not steps:
            continue
        asr_s = _step_sum_matching(steps, ("转录",))
        if asr_s > 0 and not _is_asr_cache_record(record):
            w = math.sqrt(decay)
            asr_rows.append([record.duration * w, w])
            asr_targets.append(asr_s * w)
            asr_actuals.append((record.duration, asr_s))

        if not record.profile.get("transcription_only", False):
            tr_s = _step_sum_matching(steps, ("分组", "断句", "术语", "翻译", "切分", "时间轴"))
            if tr_s > 0:
                w = math.sqrt(decay)
                tr_rows.append([float(record.chars) * w, w])
                tr_targets.append(tr_s * w)
                tr_actuals.append((float(record.chars), tr_s))

        polish_s = _step_sum_matching(steps, ("润色",))
        if polish_s > 0 and record.chars > 0:
            polish_ratios.append(polish_s / record.chars)
            polish_weights.append(record.chars * decay)
        burn_s = _step_sum_matching(steps, ("压制",))
        if burn_s > 0 and record.duration > 0:
            burn_ratios.append(burn_s / record.duration)
            burn_weights.append(record.duration * decay)

    if len(asr_actuals) >= 3:
        model.has_stage_model = True
        model.stage_samples = len(asr_actuals)
        p_w = math.sqrt(2.0)
        asr_rows.append([600.0 * p_w, p_w])
        asr_targets.append((DEFAULT_ASR_PER_SECOND * 600.0 + DEFAULT_ASR_OVERHEAD) * p_w)
        asr_fit = _fit_nonnegative(asr_rows, asr_targets, [DEFAULT_ASR_PER_SECOND, DEFAULT_ASR_OVERHEAD])
        model.asr_per_second = _clamp(asr_fit[0], 0.05, 1.50)
        model.asr_overhead = _clamp(asr_fit[1], 10.0, 180.0)

        if len(tr_actuals) >= 3:
            tr_rows.append([8000.0 * p_w, p_w])
            tr_targets.append((DEFAULT_TRANSLATE_PER_CHAR * 8000.0 + DEFAULT_TRANSLATE_OVERHEAD) * p_w)
            tr_fit = _fit_nonnegative(tr_rows, tr_targets, [DEFAULT_TRANSLATE_PER_CHAR, DEFAULT_TRANSLATE_OVERHEAD])
            model.translate_per_char = _clamp(tr_fit[0], 0.0005, 0.05)
            model.translate_overhead = _clamp(tr_fit[1], 0.0, 120.0)

        if len(polish_ratios) >= 2:
            model.polish_per_char = _clamp(_weighted_median(polish_ratios, polish_weights), 0.001, 0.15)
        if len(burn_ratios) >= 2:
            model.burn_per_second = _clamp(_weighted_median(burn_ratios, burn_weights), 0.02, 1.0)

        model.base_per_second = model.asr_per_second
        model.base_per_char = model.translate_per_char
        model.overhead = model.asr_overhead + model.translate_overhead

    # ------------------------------------------------------------------
    # 2) 配音：优先从 dubbing_telemetry 解耦本地与 Colab 各 GPU 速率 + 启动耗时
    # ------------------------------------------------------------------
    local_boot_vals, local_boot_w = [], []
    colab_boot_vals: dict[str, list[float]] = {}
    colab_boot_w: dict[str, list[float]] = {}
    post_ratios, post_w = [], []
    local_rate_acc: dict[str, list[float]] = {}  # variant -> [weighted_chars, weighted_secs]
    colab_rate_acc: dict[str, list[float]] = {}  # "GPU:variant" -> [weighted_chars, weighted_secs]

    for record, decay in zip(usable, decay_weights):
        telem = record.dubbing_telemetry or {}
        if not isinstance(telem, dict) or not telem:
            continue
        l_boot = float(telem.get("local_boot_seconds") or 0)
        if l_boot > 1.0:
            local_boot_vals.append(l_boot)
            local_boot_w.append(decay)
        c_boot = float(telem.get("colab_boot_seconds") or 0)
        c_cold = int(telem.get("colab_cold_slots") or 0)
        c_var = str(telem.get("colab_variant") or record.profile.get("dubbing_colab_variant") or "0.5b").lower()
        if c_boot > 10.0 and c_cold > 0:
            colab_boot_vals.setdefault(c_var, []).append(c_boot)
            colab_boot_w.setdefault(c_var, []).append(decay)
        post_s = float(telem.get("post_seconds") or 0)
        if post_s > 0 and record.duration > 0:
            post_ratios.append(post_s / record.duration)
            post_w.append(record.duration * decay)
        l_var = str(telem.get("local_variant") or record.profile.get("dubbing_local_variant") or "0.5b").lower()
        l_sec = float(telem.get("local_synth_seconds") or 0)
        l_chr = int(telem.get("local_synth_chars") or 0)
        if l_sec > 0.5 and l_chr > 0:
            acc = local_rate_acc.setdefault(l_var, [0.0, 0.0])
            acc[0] += l_chr * decay
            acc[1] += l_sec * decay
        c_var = str(telem.get("colab_variant") or record.profile.get("dubbing_colab_variant") or "0.5b").lower()
        gpu_stats = telem.get("remote_gpu_stats") or {}
        if isinstance(gpu_stats, dict):
            for gpu_name, stat in gpu_stats.items():
                if not isinstance(stat, dict):
                    continue
                g_sec = float(stat.get("seconds") or 0)
                g_chr = int(stat.get("chars") or 0)
                if g_sec > 0.5 and g_chr > 0:
                    key = f"{str(gpu_name).strip().upper()}:{c_var}"
                    acc = colab_rate_acc.setdefault(key, [0.0, 0.0])
                    acc[0] += g_chr * decay
                    acc[1] += g_sec * decay

    if local_boot_vals:
        model.dubbing_local_boot = _clamp(_weighted_median(local_boot_vals, local_boot_w), 5.0, 180.0)
    for var, vals in colab_boot_vals.items():
        model.colab_boot_by_variant[var] = _clamp(_weighted_median(vals, colab_boot_w[var]), 30.0, 600.0)
    if post_ratios:
        model.dubbing_post_per_second = _clamp(_weighted_median(post_ratios, post_w), 0.01, 0.30)

    prior_chars = 800.0
    for var, (w_chars, w_secs) in local_rate_acc.items():
        prior_r = _prior_local_rate(var)
        posterior = (w_chars + prior_chars) / (w_secs + prior_chars / prior_r)
        model.local_rate_by_variant[var] = _clamp(posterior, 0.4, 45.0)
    for key, (w_chars, w_secs) in colab_rate_acc.items():
        gpu, var = key.split(":", 1)
        prior_r = _prior_colab_rate(gpu, var)
        posterior = (w_chars + prior_chars) / (w_secs + prior_chars / prior_r)
        model.colab_rate_by_gpu[key] = _clamp(posterior, 0.3, 18.0)

    # 兼容无遥测的纯本地历史记录（过滤 hybrid/colab_only 与高 TTS 缓存命中记录）
    dub_src_ratios, dub_src_weights = [], []
    local_net_ratios, local_net_weights = [], []
    dub_eval_pairs = []
    for record, decay in zip(usable, decay_weights):
        if not record.dubbing:
            continue
        exec_mode = str(record.profile.get("dubbing_execution_mode") or "local").lower()
        if exec_mode in ("hybrid", "colab_only"):
            continue
        if record.groups > 0 and (record.tts_cache_hits / max(1, record.groups)) >= 0.25:
            continue
        seconds = record.dubbing_seconds
        if seconds <= 0 and record.result_dir:
            seconds = clip_span(Path(record.result_dir) / "details" / "dubbing" / "clips")
        if seconds <= 0 or record.chars <= 0:
            continue
        dub_src_ratios.append(seconds / record.chars)
        dub_src_weights.append(record.chars * decay)

        eff_trans = float(record.trans_chars) if record.trans_chars > 0 else (record.chars * model.trans_per_src_char)
        if record.trans_chars > 0 or model.has_stage_model:
            boot_est = min(seconds * 0.25, model.dubbing_local_boot)
            post_est = min(seconds * 0.20, model.dubbing_post_per_second * record.duration + model.dubbing_post_overhead)
            net_synth = max(seconds * 0.50, seconds - boot_est - post_est)
            local_net_ratios.append(net_synth / max(1.0, eff_trans))
            local_net_weights.append(eff_trans * decay)
        dub_eval_pairs.append((record, seconds))

    if dub_src_ratios:
        model.dubbing_per_char = _clamp(_weighted_median(dub_src_ratios, dub_src_weights), 0.02, 0.80)
    if local_net_ratios:
        model.dubbing_local_per_trans_char = _clamp(
            _weighted_median(local_net_ratios, local_net_weights), 0.10, 1.50
        )
        if "0.5b" not in model.local_rate_by_variant:
            model.local_rate_by_variant["0.5b"] = _clamp(1.0 / model.dubbing_local_per_trans_char, 0.4, 15.0)
    elif "0.5b" in model.local_rate_by_variant:
        model.dubbing_local_per_trans_char = _clamp(1.0 / model.local_rate_by_variant["0.5b"], 0.10, 1.50)

    if dub_eval_pairs:
        dub_errors = []
        for record, actual_dub in dub_eval_pairs:
            if model.has_stage_model or model.local_rate_by_variant:
                eff_trans = record.trans_chars if record.trans_chars > 0 else int(round(record.chars * model.trans_per_src_char))
                bd = estimate_dubbing_breakdown(
                    record.duration, eff_trans, record.profile, model, warm_colab_slots=0
                )
                pred_dub = bd["dubbing"]
            else:
                pred_dub = model.dubbing_per_char * record.chars
            dub_errors.append(abs(pred_dub - actual_dub) / actual_dub)
        model.dubbing_mape = 100.0 * statistics.fmean(dub_errors)

    # ------------------------------------------------------------------
    # 3) 若无足够分阶段数据，回退旧的多元非负最小二乘拟合基础流水线
    # ------------------------------------------------------------------
    non_cache_usable = [
        (r, w) for r, w in zip(usable, decay_weights) if not _is_asr_cache_record(r)
    ]
    if not non_cache_usable:
        non_cache_usable = list(zip(usable, decay_weights))

    if not model.has_stage_model:
        rows, targets, expected = [], [], []
        for record, decay in non_cache_usable:
            dubbing_seconds = 0.0
            if record.dubbing:
                dubbing_seconds = record.dubbing_seconds
                if dubbing_seconds <= 0 and record.result_dir:
                    dubbing_seconds = clip_span(
                        Path(record.result_dir) / "details" / "dubbing" / "clips")
                if dubbing_seconds <= 0:
                    dubbing_seconds = model.dubbing_per_char * record.chars
            base = max(0.0, record.seconds - dubbing_seconds)
            w = math.sqrt(decay)
            rows.append([record.duration * w, float(record.chars) * w, w])
            targets.append(base * w)
            expected.append((record, base))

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
            model.base_mape = 100.0 * statistics.fmean(
                abs((model.base_per_second * record.duration
                     + model.base_per_char * record.chars + model.overhead) - actual) / actual
                if actual > 0 else 0.0
                for record, actual in expected)
    else:
        base_errors = []
        for record, _ in non_cache_usable:
            dubbing_seconds = record.dubbing_seconds if record.dubbing else 0.0
            actual_base = max(0.0, record.seconds - dubbing_seconds)
            if actual_base <= 0:
                continue
            ev = estimate_values(
                record.duration, record.chars, record.profile, model,
                trans_chars=record.trans_chars,
            )
            pred_base = ev["base"] + ev["burn"] + ev["polish"]
            base_errors.append(abs(pred_base - actual_base) / actual_base)
        if base_errors:
            model.base_mape = 100.0 * statistics.fmean(base_errors)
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


def resolve_duration(
    source: str | os.PathLike,
    result_dir: str | os.PathLike | None = None,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> float:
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
    value = (
        probe_media_duration(source, cancel_event=cancel_event)
        if cancel_event is not None else probe_media_duration(source)
    )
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


def _find_archive_trans_text(source: Path, result_dir: str | os.PathLike | None = None) -> Optional[Path]:
    archive = Path(result_dir) if result_dir else _find_archive_dir(source)
    if archive is None:
        return None
    candidate = archive / "details" / "trans.srt"
    return candidate if candidate.is_file() else None


def resolve_trans_chars(
    source: str | os.PathLike,
    duration: float,
    chars: int,
    chars_source: str,
    profile: dict,
    model: DurationModel,
    *,
    known_trans_chars: int = 0,
    result_dir: str | os.PathLike | None = None,
) -> tuple[int, str]:
    """返回 (译文字数, 来源)。来源：known / archive / src_ratio / duration / none。"""
    if known_trans_chars and known_trans_chars > 0:
        return int(known_trans_chars), "known"
    archived = _find_archive_trans_text(Path(source), result_dir)
    if archived is not None:
        tc = srt_text_chars(archived)
        if tc > 0:
            return tc, "archive"
    if chars > 0 and chars_source in ("known", "subtitle", "archive"):
        src_lang = str(profile.get("source_language") or "auto").lower().split("-")[0].split("_")[0]
        ratio = LANG_TRANS_PER_SRC_CHAR.get(src_lang, model.trans_per_src_char)
        return max(1, int(round(chars * ratio))), "src_ratio"
    if duration > 0:
        return max(1, int(round(duration * model.trans_chars_per_second))), "duration"
    return 0, "none"


def estimate_dubbing_breakdown(
    duration: float,
    trans_chars: int,
    profile: Optional[dict],
    model: DurationModel,
    *,
    warm_colab_slots: int = 0,
) -> dict:
    """计算配音阶段耗时拆解（启动 + 并行合成 + 后处理），支持冷/热对比与加速比。"""
    profile = {} if profile is None else dict(profile)
    duration = max(0.0, float(duration or 0))
    trans_chars = max(0, int(trans_chars or 0))
    if not profile.get("dubbing") or (duration <= 0 and trans_chars <= 0):
        return {
            "dubbing": 0.0,
            "dubbing_boot": 0.0,
            "dubbing_synth": 0.0,
            "dubbing_post": 0.0,
            "dubbing_cold": 0.0,
            "dubbing_warm": 0.0,
            "dubbing_local_only": 0.0,
            "dubbing_speedup": 1.0,
            "execution_mode": str(profile.get("dubbing_execution_mode") or "local"),
            "colab_count": 0,
            "colab_accelerator": str(profile.get("colab_accelerator") or "T4"),
            "warm_colab_slots": 0,
        }

    mode = str(profile.get("dubbing_execution_mode") or "local").strip().lower()
    if mode not in ("local", "hybrid", "colab_only"):
        mode = "local"
    local_var = str(profile.get("dubbing_local_variant") or "0.5b").strip().lower()
    colab_var = str(profile.get("dubbing_colab_variant") or local_var).strip().lower()
    colab_count = max(1, min(4, int(profile.get("colab_instance_count", 1) or 1)))
    colab_acc = str(profile.get("colab_accelerator") or "T4").strip().upper()
    warm_slots = max(0, min(colab_count, int(warm_colab_slots or 0)))

    use_legacy_local = (
        mode == "local"
        and model.samples > 0
        and not model.has_stage_model
        and not model.local_rate_by_variant
    )
    if use_legacy_local:
        # 兼容纯合成历史（无步骤拆分、无译文字数）的本地估算
        src_equiv = max(0.0, trans_chars / max(0.1, model.trans_per_src_char))
        dub_val = model.dubbing_per_char * src_equiv
        return {
            "dubbing": dub_val,
            "dubbing_boot": 0.0,
            "dubbing_synth": dub_val,
            "dubbing_post": 0.0,
            "dubbing_cold": dub_val,
            "dubbing_warm": dub_val,
            "dubbing_local_only": dub_val,
            "dubbing_speedup": 1.0,
            "execution_mode": mode,
            "colab_count": 0,
            "colab_accelerator": colab_acc,
            "warm_colab_slots": 0,
        }

    local_rate = float(model.local_rate_by_variant.get(local_var) or 0.0)
    if local_rate <= 0:
        if local_var == "0.5b" and model.dubbing_local_per_trans_char > 0:
            local_rate = 1.0 / model.dubbing_local_per_trans_char
        else:
            local_rate = _prior_local_rate(local_var)

    gpu_key = f"{colab_acc}:{colab_var}"
    colab_rate = float(model.colab_rate_by_gpu.get(gpu_key) or _prior_colab_rate(colab_acc, colab_var))
    local_boot = float(model.dubbing_local_boot)
    colab_boot = float(
        model.colab_boot_by_variant.get(
            colab_var,
            DEFAULT_COLAB_BOOT_BY_VARIANT.get(colab_var, 220.0),
        )
    )
    post_sec = model.dubbing_post_per_second * duration + model.dubbing_post_overhead

    def _run_case(warm_n: int, force_local_only: bool = False) -> tuple[float, float, float]:
        workers: List[tuple[float, float]] = []
        if force_local_only or mode in ("local", "hybrid"):
            workers.append((local_boot, local_rate))
        if not force_local_only and mode in ("hybrid", "colab_only"):
            for i in range(colab_count):
                boot = 0.0 if i < warm_n else colab_boot
                workers.append((boot, colab_rate))
        eff = _parallel_efficiency(len(workers))
        eff_workers = [(b, r * eff) for b, r in workers]
        makespan = solve_parallel_makespan(float(trans_chars), eff_workers)
        first_boot = min((b for b, _ in eff_workers), default=0.0) if trans_chars > 0 else 0.0
        synth_only = max(0.0, makespan - first_boot)
        return first_boot, synth_only, makespan + post_sec

    boot_cur, synth_cur, total_cur = _run_case(warm_slots)
    _, _, total_cold = _run_case(0)
    _, _, total_warm = _run_case(colab_count if mode in ("hybrid", "colab_only") else 0)
    _, _, total_local = _run_case(0, force_local_only=True)
    speedup = (total_local / total_cur) if total_cur > 0 else 1.0

    return {
        "dubbing": total_cur,
        "dubbing_boot": boot_cur,
        "dubbing_synth": synth_cur,
        "dubbing_post": post_sec,
        "dubbing_cold": total_cold,
        "dubbing_warm": total_warm,
        "dubbing_local_only": total_local,
        "dubbing_speedup": speedup,
        "execution_mode": mode,
        "colab_count": colab_count if mode in ("hybrid", "colab_only") else 0,
        "colab_accelerator": colab_acc,
        "warm_colab_slots": warm_slots if mode in ("hybrid", "colab_only") else 0,
    }


def estimate_values(
    duration: float,
    chars: int,
    profile: Optional[dict] = None,
    model: Optional[DurationModel] = None,
    *,
    trans_chars: int = 0,
    chars_source: str = "known",
    warm_colab_slots: Optional[int] = None,
    assume_colab_warm: bool = False,
) -> dict:
    """纯计算：给定视频时长/文本量/设置，返回预估耗时（秒）、区间与分阶段拆解。"""
    model = model or load_model()
    profile = {} if profile is None else dict(profile)
    duration = max(0.0, float(duration or 0))
    chars = max(0, int(chars or 0))

    if trans_chars and trans_chars > 0:
        eff_trans_chars = int(trans_chars)
    elif chars > 0 and chars_source != "duration":
        src_lang = str(profile.get("source_language") or "auto").lower().split("-")[0].split("_")[0]
        ratio = LANG_TRANS_PER_SRC_CHAR.get(src_lang, model.trans_per_src_char)
        eff_trans_chars = max(1, int(round(chars * ratio)))
    elif duration > 0:
        eff_trans_chars = max(1, int(round(duration * model.trans_chars_per_second)))
    elif chars > 0:
        eff_trans_chars = max(1, int(round(chars * model.trans_per_src_char)))
    else:
        eff_trans_chars = 0

    if model.has_stage_model:
        asr = model.asr_per_second * duration + (model.asr_overhead if duration > 0 else 0.0)
        if profile.get("transcription_only"):
            translate = 0.0
        else:
            translate = model.translate_per_char * chars + (model.translate_overhead if chars > 0 else 0.0)
        demucs = model.demucs_per_second * duration if profile.get("demucs") else 0.0
        base = asr + translate + demucs
    else:
        text_factor = (model.transcription_text_factor
                       if profile.get("transcription_only") else 1.0)
        base = (model.base_per_second * duration
                + model.base_per_char * chars * text_factor
                + model.overhead)
        asr = base * 0.85 if not profile.get("transcription_only") else base
        translate = max(0.0, base - asr)
        demucs = model.demucs_per_second * duration if profile.get("demucs") else 0.0
        base += demucs

    burn = model.burn_per_second * duration if profile.get("burn") else 0.0
    polish = model.polish_per_char * chars if profile.get("polish") else 0.0

    colab_count = max(1, min(4, int(profile.get("colab_instance_count", 1) or 1)))
    if assume_colab_warm:
        eff_warm = colab_count
    elif warm_colab_slots is not None:
        eff_warm = max(0, int(warm_colab_slots))
    else:
        eff_warm = live_colab_warm_slots(profile)

    dub = estimate_dubbing_breakdown(
        duration, eff_trans_chars, profile, model, warm_colab_slots=eff_warm
    )
    dubbing = dub["dubbing"]
    non_dubbing = base + burn + polish
    seconds = max(0.0, non_dubbing + dubbing)
    seconds_cold = max(0.0, non_dubbing + dub["dubbing_cold"])
    seconds_warm = max(0.0, non_dubbing + dub["dubbing_warm"])

    spread = min(0.35, max(0.12, (model.base_mape + model.dubbing_mape) / 100.0))
    low = max(0.0, seconds * (1.0 - spread))
    high = seconds * (1.0 + spread)
    stages = {
        "asr": round(asr, 2),
        "translate": round(translate, 2),
        "demucs": round(demucs, 2),
        "polish": round(polish, 2),
        "burn": round(burn, 2),
        "dubbing_boot": round(dub["dubbing_boot"], 2),
        "dubbing_synth": round(dub["dubbing_synth"], 2),
        "dubbing_post": round(dub["dubbing_post"], 2),
        "dubbing": round(dubbing, 2),
        "dubbing_cold": round(dub["dubbing_cold"], 2),
        "dubbing_warm": round(dub["dubbing_warm"], 2),
        "dubbing_local_only": round(dub["dubbing_local_only"], 2),
        "dubbing_speedup": round(dub["dubbing_speedup"], 3),
        "seconds_cold": round(seconds_cold, 2),
        "seconds_warm": round(seconds_warm, 2),
        "trans_chars": eff_trans_chars,
        "execution_mode": dub["execution_mode"],
        "colab_count": dub["colab_count"],
        "colab_accelerator": dub["colab_accelerator"],
        "warm_colab_slots": dub["warm_colab_slots"],
    }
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
        "stages": stages,
    }


def _format_basis(profile: dict, stages: Optional[dict] = None) -> str:
    if profile.get("dubbing"):
        mode = str(profile.get("dubbing_execution_mode") or "local").lower()
        count = int((stages or {}).get("colab_count") or profile.get("colab_instance_count") or 1)
        gpu = str((stages or {}).get("colab_accelerator") or profile.get("colab_accelerator") or "L4")
        speedup = float((stages or {}).get("dubbing_speedup") or 1.0)
        warm = int((stages or {}).get("warm_colab_slots") or 0)
        if mode == "hybrid":
            dub_label = f"本地+{count}×Colab({gpu})"
            if warm > 0:
                dub_label += "·热"
            if speedup > 1.05:
                dub_label += f"·约{speedup:.1f}×"
        elif mode == "colab_only":
            dub_label = f"仅Colab {count}×{gpu}"
            if warm > 0:
                dub_label += "·热"
            if speedup > 1.05:
                dub_label += f"·约{speedup:.1f}×"
        else:
            dub_label = "本地配音"
        parts = [dub_label]
    else:
        parts = ["无配音"]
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
    known_trans_chars: Optional[int] = None,
    warm_colab_slots: Optional[int] = None,
    assume_colab_warm: bool = False,
    result_dir: str | os.PathLike | None = None,
    cancel_event: Optional[threading.Event] = None,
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
        if cancel_event is not None:
            duration = resolve_duration(source_path, effective_result_dir, cancel_event=cancel_event)
        else:
            duration = resolve_duration(source_path, effective_result_dir)
    chars, chars_source = resolve_chars(
        source_path, duration, model, int(known_chars or 0),
        result_dir=effective_result_dir)
    trans_chars, trans_chars_source = resolve_trans_chars(
        source_path, duration, chars, chars_source, profile, model,
        known_trans_chars=int(known_trans_chars or 0),
        result_dir=effective_result_dir)
    values = estimate_values(
        duration, chars, profile, model,
        trans_chars=trans_chars,
        chars_source=chars_source,
        warm_colab_slots=warm_colab_slots,
        assume_colab_warm=assume_colab_warm,
    )
    if duration <= 0 and chars <= 0:
        return {
            "path": str(source_path),
            "duration": 0.0,
            "chars": 0,
            "chars_source": "none",
            "trans_chars": 0,
            "trans_chars_source": "none",
            "estimate": 0.0,
            "low": 0.0,
            "high": 0.0,
            "note": "无法读取视频时长，暂时无法估算",
            "samples": model.samples,
            "profile": profile,
            "stages": {},
        }
    samples_text = (f"按 {model.samples} 条历史" if model.samples
                    else "按默认经验值")
    chars_text = f"原文约 {chars:,} 字" + ("（按时长估算）" if chars_source == "duration" else "（真实字幕）")
    if trans_chars > 0 and profile.get("dubbing"):
        trans_tag = "真实译文" if trans_chars_source in ("known", "archive") else "估算"
        chars_text += f" / 译文约 {trans_chars:,} 字（{trans_tag}）"
    stages = values["stages"]
    note = (f"{samples_text} · {chars_text} · {_format_basis(profile, stages)} · "
            f"预计 {format_seconds(values['seconds'])}"
            f"（{format_seconds(values['low'])}–{format_seconds(values['high'])}）")
    if profile.get("dubbing") and stages.get("colab_count", 0) > 0:
        cold_s = stages.get("seconds_cold", 0.0)
        warm_s = stages.get("seconds_warm", 0.0)
        if cold_s > warm_s + 5.0:
            note += f"\nColab 冷启动预计 {format_seconds(cold_s)}；热复用后续任务预计 {format_seconds(warm_s)}"
    return {
        "path": str(source_path),
        "duration": duration,
        "chars": chars,
        "chars_source": chars_source,
        "trans_chars": trans_chars,
        "trans_chars_source": trans_chars_source,
        "estimate": values["seconds"],
        "low": values["low"],
        "high": values["high"],
        "note": note,
        "samples": model.samples,
        "profile": profile,
        "stages": stages,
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
