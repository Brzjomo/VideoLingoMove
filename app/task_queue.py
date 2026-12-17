"""任务队列的持久化模型：`.state/queue.json`。

只存“能重新找到任务”的最小信息（路径、状态、结果目录、耗时、费用、错误），
外加列表要显示的媒体时长与预计耗时（v4.3.25；估算细节见 app/duration_estimate.py）。
启动时恢复为历史状态；`running` 视为上次异常退出，恢复成 `pending`（不自动开跑）。
旧队列里若有 macOS `._*` 元数据条目，读取时直接丢弃（它们不是视频）。
队列级还会保存 `finished_at`（实际完成时间）和 `estimated_finish_at`（最后一次预计完成），
用于结束后对比预计偏差；读取时用 `load_queue_state()` 一并返回。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

QUEUE_PATH = ".state/queue.json"

PENDING = "pending"
RUNNING = "running"
PAUSED = "paused"
DONE = "done"
SKIPPED = "skipped"
WAITING_BALANCE = "waiting_balance"
ASR_ONLY = "asr_only"
FAILED = "failed"
STOPPED = "stopped"

STATUS_LABELS = {
    PENDING: "排队中",
    RUNNING: "运行中",
    PAUSED: "已暂停",
    DONE: "已完成",
    SKIPPED: "已跳过",
    WAITING_BALANCE: "余额不足",
    ASR_ONLY: "仅完成ASR",
    FAILED: "失败",
    STOPPED: "已停止",
}


@dataclass
class QueueItem:
    path: str
    status: str = PENDING
    seconds: float = 0.0
    amount: float = 0.0
    result_dir: str = ""
    error: str = ""
    # 时长估算（v4.3.25）：duration=源媒体时长，estimate=预计处理耗时。
    # chars 是估算用的字幕文本量；estimate_ready=False 时界面显示“计算中…”。
    duration: float = 0.0
    chars: int = 0
    chars_source: str = ""
    trans_chars: int = 0
    estimate: float = 0.0
    estimate_low: float = 0.0
    estimate_high: float = 0.0
    estimate_note: str = ""
    estimate_ready: bool = False
    estimate_stages: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "status": self.status,
            "seconds": self.seconds,
            "amount": self.amount,
            "result_dir": self.result_dir,
            "error": self.error,
            "duration": self.duration,
            "chars": self.chars,
            "chars_source": self.chars_source,
            "trans_chars": self.trans_chars,
            "estimate": self.estimate,
            "estimate_low": self.estimate_low,
            "estimate_high": self.estimate_high,
            "estimate_note": self.estimate_note,
            "estimate_ready": self.estimate_ready,
            "estimate_stages": dict(self.estimate_stages) if self.estimate_stages else {},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "QueueItem":
        status = str(data.get("status", PENDING))
        if status in (RUNNING, PAUSED):
            status = PENDING  # 上次退出时没跑完（暂停也视为未开始，不自动续跑）
        if status not in STATUS_LABELS:
            status = PENDING
        estimate = float(data.get("estimate") or 0)
        stages = data.get("estimate_stages")
        return cls(
            path=str(data.get("path", "")),
            status=status,
            seconds=float(data.get("seconds") or 0),
            amount=float(data.get("amount") or 0),
            result_dir=str(data.get("result_dir", "")),
            error=str(data.get("error", "")),
            duration=float(data.get("duration") or 0),
            chars=int(data.get("chars") or 0),
            chars_source=str(data.get("chars_source", "")),
            trans_chars=int(data.get("trans_chars") or 0),
            estimate=estimate,
            estimate_low=float(data.get("estimate_low") or 0),
            estimate_high=float(data.get("estimate_high") or 0),
            estimate_note=str(data.get("estimate_note", "")),
            estimate_ready=bool(data.get("estimate_ready", estimate > 0)),
            estimate_stages=dict(stages) if isinstance(stages, dict) else {},
        )


def queue_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or QUEUE_PATH)


def load_queue_state(path: str | os.PathLike | None = None
                     ) -> tuple[List[QueueItem], dict]:
    """读取条目与队列级时间元数据（完成时间/最后预计完成时间）。"""
    target = queue_path(path)
    if not target.is_file():
        return [], {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], {}
    items = []
    for entry in data.get("items", []) if isinstance(data, dict) else []:
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        if _is_ignored_queue_path(str(entry.get("path", ""))):
            continue  # 旧版本可能把 macOS 的 ._xxx.mp4 当成视频入队
        entry = _migrate_legacy_no_speech(entry)
        entry = _migrate_legacy_balance_error(entry)
        items.append(QueueItem.from_dict(entry))
    meta = {}
    if isinstance(data, dict):
        for key in ("finished_at", "estimated_finish_at"):
            try:
                meta[key] = float(data.get(key) or 0)
            except (TypeError, ValueError):
                meta[key] = 0.0
    return items, meta


def load_queue(path: str | os.PathLike | None = None) -> List[QueueItem]:
    return load_queue_state(path)[0]


NO_SPEECH_REASON = "未检测到人声/字幕文本（可能是纯音乐或静音）"


def _migrate_legacy_no_speech(entry: dict) -> dict:
    """把旧版本因空 ASR 结果报 `KeyError: 'text'` 的记录改成「已跳过」。"""
    if entry.get("status") != FAILED:
        return entry
    if "KeyError: 'text'" not in str(entry.get("error", "")):
        return entry
    result_dir = str(entry.get("result_dir", "") or "")
    if not result_dir:
        return entry
    segments_path = Path(result_dir) / "details" / "asr_segments.json"
    try:
        segments = json.loads(segments_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return entry
    if segments != []:
        return entry
    migrated = dict(entry)
    migrated["status"] = SKIPPED
    migrated["error"] = NO_SPEECH_REASON
    return migrated


_LEGACY_BALANCE_MARKERS = (
    "insufficient_balance_error",
    "insufficient_balance",
    "insufficient balance",
    "insufficient_quota",
    "exceeded your current quota",
    "error code: 402",
    "402 payment required",
    "余额不足",
)


def _migrate_legacy_balance_error(entry: dict) -> dict:
    """把旧版本因 LLM 余额不足记成「失败」的队列项迁成「余额不足」。"""
    if entry.get("status") != FAILED:
        return entry
    err = str(entry.get("error", "") or "").lower()
    if not err or not any(marker in err for marker in _LEGACY_BALANCE_MARKERS):
        return entry
    migrated = dict(entry)
    migrated["status"] = WAITING_BALANCE
    return migrated


def _is_ignored_queue_path(path: str) -> bool:
    """旧队列迁移：丢掉 macOS AppleDouble/__MACOSX 这类非视频条目。"""
    try:
        from app.ingest import is_ignored_path

        return is_ignored_path(path)
    except Exception:  # noqa: BLE001 - 队列读取不应因迁移辅助函数失败
        name = Path(path).name.casefold()
        return name.startswith("._") or name in {".ds_store", "thumbs.db", "desktop.ini"}


def build_queue_payload(
    items: List[QueueItem],
    *,
    finished_at: float | None = None,
    estimated_finish_at: float | None = None,
) -> dict:
    payload: dict = {"items": [item.as_dict() for item in items]}
    if finished_at:
        payload["finished_at"] = float(finished_at)
    if estimated_finish_at:
        payload["estimated_finish_at"] = float(estimated_finish_at)
    return payload


def save_queue_payload(payload: dict, path: str | os.PathLike | None = None) -> None:
    target = queue_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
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


def save_queue(items: List[QueueItem], path: str | os.PathLike | None = None,
               *, finished_at: float | None = None,
               estimated_finish_at: float | None = None) -> None:
    payload = build_queue_payload(
        items,
        finished_at=finished_at,
        estimated_finish_at=estimated_finish_at,
    )
    save_queue_payload(payload, path)
