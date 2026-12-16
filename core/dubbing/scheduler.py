"""Dynamic pull-based TTS scheduler with zero duplicate assignment & numeric-remote affinity."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

#: 含阿拉伯/全角数字、百分比、千分比、货币、温度与数学符号的文本优先派给 Linux 远程（pynini）。
_NUMERIC_SYMBOL_RE = re.compile(r"[0-9０-９%％‰$€£¥￥℃℉°±×÷≠≤≥≈√²³№]")


def needs_remote_text_norm(text: str) -> bool:
    """Return True when text contains numbers, percentages, currencies or math symbols."""
    return bool(_NUMERIC_SYMBOL_RE.search(str(text or "")))


@dataclass
class TTSJob:
    index: int
    text: str
    window: float
    cache_key: str
    output_path: Path
    prefer_remote: bool
    status: str = "PENDING"  # PENDING | IN_FLIGHT | DONE | FAILED
    assigned_worker: str = ""
    attempts: int = 0
    max_attempts: int = 3
    failed_workers: set[str] = field(default_factory=set)
    duration: float = 0.0
    worker_label: str = ""
    error: str = ""
    group_number: int = 0
    infra_retries: int = 0
    max_infra_retries: int = 12


class TTSScheduler:
    """Thread-safe pull scheduler guaranteeing at most one active worker per job."""

    def __init__(
        self,
        jobs: List[TTSJob],
        *,
        prefer_numeric_remote: bool = True,
        log: Callable[[str], None] = print,
    ):
        self.jobs = list(jobs)
        self.prefer_numeric_remote = bool(prefer_numeric_remote)
        self.log = log
        self._cond = threading.Condition()
        self._workers: Dict[str, Dict[str, str]] = {}
        self._aborted = False
        self._fatal_error: Optional[BaseException] = None
        self._fallback_logged = False
        self._waiting_remote_logged = False

    def register_worker(self, worker_id: str, kind: str, state: str = "READY") -> None:
        with self._cond:
            self._workers[worker_id] = {"kind": kind, "state": state}
            if kind == "remote" and state in ("STARTING", "READY"):
                self._fallback_logged = False
                self._waiting_remote_logged = False
            self._cond.notify_all()

    def set_worker_state(self, worker_id: str, state: str) -> None:
        with self._cond:
            if worker_id in self._workers:
                self._workers[worker_id]["state"] = state
                if self._workers[worker_id].get("kind") == "remote" and state in ("STARTING", "READY"):
                    self._fallback_logged = False
                    self._waiting_remote_logged = False
                self._cond.notify_all()

    def has_unfinished_jobs(self) -> bool:
        """Return True when the scheduler is still active and has pending/in-flight jobs."""
        with self._cond:
            return (
                not self._aborted
                and not self._all_done_locked()
                and not any(job.status == "FAILED" for job in self.jobs)
            )

    def clear_worker_failures(self, worker_id: str) -> None:
        """Clear prior per-worker failure marks on PENDING jobs for a freshly booted replacement."""
        with self._cond:
            for job in self.jobs:
                if job.status == "PENDING":
                    job.failed_workers.discard(worker_id)
            self._cond.notify_all()

    def release_job(self, worker_id: str, job_index: int) -> None:
        """Return an IN_FLIGHT job to PENDING without penalizing attempts when a worker steps down."""
        with self._cond:
            job = self.jobs[job_index]
            if job.assigned_worker == worker_id and job.status == "IN_FLIGHT":
                job.status = "PENDING"
                job.assigned_worker = ""
                job.attempts = max(0, job.attempts - 1)
                self._cond.notify_all()

    def requeue_on_infra_error(self, worker_id: str, job_index: int, error: str) -> bool:
        """Requeue an IN_FLIGHT job after a GPU/worker infrastructure fault without burning sentence attempts."""
        with self._cond:
            job = self.jobs[job_index]
            if job.assigned_worker != worker_id or job.status != "IN_FLIGHT":
                return False
            job.attempts = max(0, job.attempts - 1)
            job.infra_retries += 1
            job.failed_workers.add(worker_id)
            job.assigned_worker = ""
            job.error = str(error)
            if job.infra_retries <= job.max_infra_retries:
                job.status = "PENDING"
                self._cond.notify_all()
                return True
            job.status = "FAILED"
            self._aborted = True
            if self._fatal_error is None:
                self._fatal_error = RuntimeError(
                    f"第 {job.index + 1} 组配音失败（多次 GPU/算力异常重试后仍失败）：{error}"
                )
            self._cond.notify_all()
            return False

    def set_prefer_numeric_remote(self, enabled: bool) -> None:
        """Update numeric-remote scheduling preference dynamically."""
        with self._cond:
            self.prefer_numeric_remote = bool(enabled)
            self._cond.notify_all()

    def abort(self, error: Optional[BaseException] = None) -> None:
        with self._cond:
            self._aborted = True
            if error is not None and self._fatal_error is None:
                self._fatal_error = error
            self._cond.notify_all()

    @property
    def fatal_error(self) -> Optional[BaseException]:
        with self._cond:
            return self._fatal_error

    def _all_done_locked(self) -> bool:
        return all(job.status == "DONE" for job in self.jobs)

    def _any_remote_alive_locked(self) -> bool:
        return any(
            w["kind"] == "remote" and w["state"] in ("STARTING", "READY", "BUSY")
            for w in self._workers.values()
        )

    def _any_local_alive_locked(self) -> bool:
        return any(
            w["kind"] == "local" and w["state"] in ("STARTING", "READY", "BUSY")
            for w in self._workers.values()
        )

    def any_local_alive(self) -> bool:
        """Return True if at least one local worker is STARTING, READY, or BUSY."""
        with self._cond:
            return self._any_local_alive_locked()

    def any_remote_alive(self) -> bool:
        """Return True if at least one remote worker is STARTING, READY, or BUSY."""
        with self._cond:
            return self._any_remote_alive_locked()

    def pending_stats(self) -> tuple[int, int]:
        """Return ``(total_pending, local_eligible_pending)``."""
        with self._cond:
            pending = [job for job in self.jobs if job.status == "PENDING"]
            if self.prefer_numeric_remote and self._any_remote_alive_locked():
                local_eligible = sum(1 for job in pending if not job.prefer_remote)
            else:
                local_eligible = len(pending)
            return len(pending), local_eligible

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def _any_other_healthy_locked(self, worker_id: str) -> bool:
        return any(
            wid != worker_id and w["state"] in ("STARTING", "READY", "BUSY")
            for wid, w in self._workers.items()
        )

    def _pick_job_locked(self, worker_id: str, kind: str) -> Optional[TTSJob]:
        pending = [job for job in self.jobs if job.status == "PENDING"]
        if not pending:
            return None

        if kind == "remote":
            if self.prefer_numeric_remote:
                for job in pending:
                    if job.prefer_remote and worker_id not in job.failed_workers:
                        return job
            for job in pending:
                if worker_id not in job.failed_workers:
                    return job
            if not self._any_other_healthy_locked(worker_id):
                return pending[0]
            return None

        # kind == "local"
        if self.prefer_numeric_remote:
            # 1) Always pick non-numeric jobs first
            for job in pending:
                if not job.prefer_remote and worker_id not in job.failed_workers:
                    return job
            # 2) Only numeric/symbol jobs remain in PENDING
            if self._any_remote_alive_locked():
                if not self._waiting_remote_logged:
                    self._waiting_remote_logged = True
                    self.log("[本地] 普通句已全部完成，等待远程 Colab 处理剩余含数字符号句…")
                return None  # Wait for remote Linux worker(s)
            if not self._fallback_logged:
                self._fallback_logged = True
                self.log("⚠ 所有远程 Colab 实例均不可用，剩余含数字符号句自动由本地兜底合成")
        for job in pending:
            if worker_id not in job.failed_workers:
                return job
        if not self._any_other_healthy_locked(worker_id):
            return pending[0]
        return None

    def claim_next(
        self,
        worker_id: str,
        kind: str,
        *,
        cancel_check: Optional[Callable[[], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> Optional[TTSJob]:
        """Atomically claim the next available PENDING job, or return None when done/aborted."""
        while True:
            if cancel_check is not None:
                cancel_check()
            if stop_check is not None and stop_check():
                return None
            with self._cond:
                if self._aborted or self._all_done_locked():
                    return None
                if any(job.status == "FAILED" for job in self.jobs):
                    return None
                if stop_check is not None and stop_check():
                    return None
                job = self._pick_job_locked(worker_id, kind)
                if job is not None:
                    job.status = "IN_FLIGHT"
                    job.assigned_worker = worker_id
                    job.attempts += 1
                    return job
                # No job claimable right now; wait if any PENDING or IN_FLIGHT remains
                self._cond.wait(timeout=0.5)

    def report_success(self, worker_id: str, job_index: int, duration: float) -> None:
        with self._cond:
            job = self.jobs[job_index]
            if job.assigned_worker != worker_id or job.status != "IN_FLIGHT":
                return
            job.status = "DONE"
            job.duration = float(duration)
            job.worker_label = worker_id
            job.error = ""
            self._cond.notify_all()

    def report_failure(
        self,
        worker_id: str,
        job_index: int,
        error: str,
        *,
        retryable: bool = True,
    ) -> bool:
        """Return failed job to PENDING if retries remain, else mark FAILED and abort."""
        with self._cond:
            job = self.jobs[job_index]
            if job.assigned_worker != worker_id or job.status != "IN_FLIGHT":
                return False
            job.failed_workers.add(worker_id)
            job.assigned_worker = ""
            job.error = str(error)
            if retryable and job.attempts < job.max_attempts:
                job.status = "PENDING"
                self._cond.notify_all()
                return True
            job.status = "FAILED"
            self._aborted = True
            if self._fatal_error is None:
                self._fatal_error = RuntimeError(f"第 {job.index + 1} 组配音失败：{error}")
            self._cond.notify_all()
            return False

    def completed_count(self) -> int:
        with self._cond:
            return sum(1 for job in self.jobs if job.status == "DONE")

    def progress_snapshot(self, worker_id: str) -> tuple[int, int, int]:
        with self._cond:
            done = sum(1 for job in self.jobs if job.status == "DONE")
            remaining = len(self.jobs) - done
            worker_done = sum(
                1 for job in self.jobs
                if job.status == "DONE" and job.worker_label == worker_id
            )
            return done, remaining, worker_done

    def worker_stats(self) -> Dict[str, int]:
        with self._cond:
            stats: Dict[str, int] = {}
            for job in self.jobs:
                if job.status == "DONE" and job.worker_label:
                    stats[job.worker_label] = stats.get(job.worker_label, 0) + 1
            return stats
