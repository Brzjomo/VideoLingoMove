"""任务队列的持久化模型：`.state/queue.json`。

只存“能重新找到任务”的最小信息（路径、状态、结果目录、耗时、费用、错误）。
启动时恢复为历史状态；`running` 视为上次异常退出，恢复成 `pending`（不自动开跑）。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List

QUEUE_PATH = ".state/queue.json"

PENDING = "pending"
RUNNING = "running"
PAUSED = "paused"
DONE = "done"
FAILED = "failed"
STOPPED = "stopped"

STATUS_LABELS = {
    PENDING: "排队中",
    RUNNING: "运行中",
    PAUSED: "已暂停",
    DONE: "已完成",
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

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "QueueItem":
        status = str(data.get("status", PENDING))
        if status in (RUNNING, PAUSED):
            status = PENDING  # 上次退出时没跑完（暂停也视为未开始，不自动续跑）
        if status not in STATUS_LABELS:
            status = PENDING
        return cls(
            path=str(data.get("path", "")),
            status=status,
            seconds=float(data.get("seconds") or 0),
            amount=float(data.get("amount") or 0),
            result_dir=str(data.get("result_dir", "")),
            error=str(data.get("error", "")),
        )


def queue_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or QUEUE_PATH)


def load_queue(path: str | os.PathLike | None = None) -> List[QueueItem]:
    target = queue_path(path)
    if not target.is_file():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = []
    for entry in data.get("items", []) if isinstance(data, dict) else []:
        if isinstance(entry, dict) and entry.get("path"):
            items.append(QueueItem.from_dict(entry))
    return items


def save_queue(items: List[QueueItem], path: str | os.PathLike | None = None) -> None:
    target = queue_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"items": [item.as_dict() for item in items]}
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
