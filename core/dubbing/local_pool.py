"""Local GPU resource probing, optimal concurrency estimation, and dynamic autoscaling."""

from __future__ import annotations

import concurrent.futures
import ctypes
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from core.config_utils import load_key_or
from core.subprocess_utils import run_hidden

MAX_FIXED_LOCAL_WORKERS = 6
DEFAULT_MAX_AUTO_LOCAL_WORKERS = 6

LOW_VRAM_RESERVE_MB = 256.0
LOW_VRAM_PRESSURE_MB = 256.0
LOW_VRAM_CRITICAL_MB = 128.0
DEFAULT_VRAM_PRESSURE_MB = 1536.0
DEFAULT_VRAM_CRITICAL_MB = 1024.0

_OOM_MARKERS = (
    "out of memory",
    "cudaerrormemoryallocation",
    "cublas_status_alloc_failed",
)

_FATAL_CUDA_MARKERS = (
    "illegal memory access",
    "device-side assert",
    "unspecified launch failure",
    "an illegal instruction was encountered",
    "misaligned address",
    "hardware stack error",
    "launch timeout",
    "ecc uncorrectable",
    "cuda error:",
    "cudaerrorillegaladdress",
    "cudaerrordeviceassert",
    "cudaerrorlaunchfailure",
    "cudaerrorillegalinstruction",
    "cudaerrorlaunchtimeout",
    "cudaerrorunknown",
    "cudnn_status_internal_error",
    "cudnn_status_execution_failed",
    "cublas_status_execution_failed",
    "cublas_status_internal_error",
    "driver shutting down",
)


def parse_local_workers(raw: Any) -> Tuple[str, int]:
    """Parse ``dubbing.local_workers`` into ``("auto", 0)`` or ``("fixed", N)``."""
    if raw is None:
        return "auto", 0
    if isinstance(raw, bool):
        return ("fixed", 1) if raw else ("auto", 0)
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val <= 0:
            return "auto", 0
        return "fixed", max(1, min(MAX_FIXED_LOCAL_WORKERS, val))
    text = str(raw).strip().lower()
    if not text or text == "auto":
        return "auto", 0
    try:
        val = int(float(text))
    except (TypeError, ValueError):
        return "auto", 0
    if val <= 0:
        return "auto", 0
    return "fixed", max(1, min(MAX_FIXED_LOCAL_WORKERS, val))


def parse_cuda_device_index(device: str) -> Optional[int]:
    """Extract GPU index from ``cuda`` / ``cuda:N``; return None for CPU or invalid."""
    text = str(device or "").strip().lower()
    if not text:
        return 0
    if text == "cuda":
        return 0
    if text.startswith("cuda:"):
        part = text.split(":", 1)[1].strip()
        try:
            idx = int(part)
            return idx if idx >= 0 else None
        except ValueError:
            return None
    return None


def compute_vram_reserve_mb(vram_total_mb: float, *, low_reserve: bool = False) -> float:
    """Compute safe VRAM headroom reserve in MiB (or minimal 256 MiB in low-reserve mode)."""
    if low_reserve:
        return LOW_VRAM_RESERVE_MB
    total = float(vram_total_mb or 0.0)
    if total <= 0.0:
        return 2048.0
    return max(1536.0, min(2048.0, total * 0.10))


def estimate_worker_vram_mb(model_path: str = "", variant: str = "0.5b") -> float:
    """Estimate per-worker VRAM footprint in MiB from checkpoint weights or variant prior."""
    path = Path(str(model_path or ""))
    try:
        if path.is_dir():
            total_bytes = sum(
                f.stat().st_size for f in path.glob("*.safetensors") if f.is_file()
            )
            if total_bytes > 0:
                weights_mib = total_bytes / (1024.0 * 1024.0)
                return max(3200.0, weights_mib * 1.15 + 450.0)
    except OSError:
        pass
    if "tiny" in str(variant or "").strip().lower():
        return 6500.0
    return 3800.0


def is_cuda_oom_error(message: str) -> bool:
    """Return True when an error string indicates CUDA out-of-memory."""
    lower = str(message or "").lower()
    return any(marker in lower for marker in _OOM_MARKERS)


def is_cuda_fatal_error(message: str) -> bool:
    """Return True when an error string indicates an unrecoverable CUDA context error."""
    lower = str(message or "").lower()
    if is_cuda_oom_error(lower):
        return False
    return any(marker in lower for marker in _FATAL_CUDA_MARKERS)


def is_gpu_error(message: str) -> bool:
    """Return True for either CUDA OOM or unrecoverable CUDA context errors."""
    return is_cuda_oom_error(message) or is_cuda_fatal_error(message)


@dataclass(frozen=True)
class ResourceSnapshot:
    """Point-in-time GPU & system RAM snapshot."""

    gpu_index: int
    gpu_name: str
    vram_total_mb: float
    vram_used_mb: float
    vram_free_mb: float
    gpu_util_pct: float
    mem_util_pct: float
    power_draw_w: float
    power_limit_w: float
    temp_c: float
    clock_mhz: float
    max_clock_mhz: float
    ram_total_mb: float = 0.0
    ram_avail_mb: float = 0.0
    timestamp: float = 0.0


def probe_system_ram_mb() -> Tuple[float, float]:
    """Return ``(total_mb, avail_mb)`` for host RAM, or ``(0.0, 0.0)`` if unavailable."""
    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                mib = 1024.0 * 1024.0
                return stat.ullTotalPhys / mib, stat.ullAvailPhys / mib
        except Exception:  # noqa: BLE001
            pass
    return 0.0, 0.0


def _parse_smi_float(raw: str, default: float = 0.0) -> float:
    text = str(raw or "").strip()
    if not text or text.startswith("[") or text.upper() in ("N/A", "NA", "NONE"):
        return default
    try:
        return float(text)
    except ValueError:
        return default


def probe_gpu_metrics(device: str = "cuda:0", timeout: float = 3.0) -> Optional[ResourceSnapshot]:
    """Query live GPU metrics via ``nvidia-smi``; returns None when unavailable."""
    gpu_idx = parse_cuda_device_index(device)
    if gpu_idx is None:
        return None
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,memory.total,memory.used,memory.free,"
        "utilization.gpu,utilization.memory,power.draw,power.limit,"
        "temperature.gpu,clocks.current.graphics,clocks.max.graphics",
        "--format=csv,noheader,nounits",
        "-i",
        str(gpu_idx),
    ]
    try:
        proc = run_hidden(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    line = next((row.strip() for row in proc.stdout.splitlines() if row.strip()), "")
    if not line:
        return None
    parts = [col.strip() for col in line.split(",")]
    if len(parts) < 12:
        return None
    ram_total_mb, ram_avail_mb = probe_system_ram_mb()
    return ResourceSnapshot(
        gpu_index=int(_parse_smi_float(parts[0], float(gpu_idx))),
        gpu_name=parts[1] or f"GPU {gpu_idx}",
        vram_total_mb=_parse_smi_float(parts[2]),
        vram_used_mb=_parse_smi_float(parts[3]),
        vram_free_mb=_parse_smi_float(parts[4]),
        gpu_util_pct=_parse_smi_float(parts[5]),
        mem_util_pct=_parse_smi_float(parts[6]),
        power_draw_w=_parse_smi_float(parts[7]),
        power_limit_w=_parse_smi_float(parts[8]),
        temp_c=_parse_smi_float(parts[9]),
        clock_mhz=_parse_smi_float(parts[10]),
        max_clock_mhz=_parse_smi_float(parts[11]),
        ram_total_mb=ram_total_mb,
        ram_avail_mb=ram_avail_mb,
        timestamp=time.monotonic(),
    )


def recommend_local_workers(
    snapshot: Optional[ResourceSnapshot],
    *,
    pending_jobs: int,
    per_worker_vram_mb: float = 3800.0,
    max_workers: int = DEFAULT_MAX_AUTO_LOCAL_WORKERS,
    low_vram_reserve: bool = False,
) -> Tuple[int, str]:
    """Recommend initial local worker concurrency from GPU/RAM/temp/queue state."""
    if snapshot is None:
        return 1, "未检测到可用 NVIDIA GPU（或使用 CPU），采用单进程模式"
    cap = max(1, int(max_workers))
    vram_reserve = compute_vram_reserve_mb(snapshot.vram_total_mb, low_reserve=low_vram_reserve)
    usable_vram = max(0.0, snapshot.vram_free_mb - vram_reserve)
    worker_cost = max(1500.0, float(per_worker_vram_mb))
    by_vram = max(1, int(usable_vram // worker_cost))
    if snapshot.ram_avail_mb <= 0:
        by_ram = cap
    else:
        by_ram = max(1, int(max(0.0, snapshot.ram_avail_mb - 3072.0) // 2500.0))
    jobs = max(0, int(pending_jobs))
    by_jobs = 1 if jobs <= 3 else max(1, jobs // 3)
    if snapshot.temp_c >= 80.0:
        by_temp = 1
    elif snapshot.temp_c >= 75.0:
        by_temp = 2
    else:
        by_temp = cap

    target = max(1, min(cap, by_vram, by_ram, by_jobs, by_temp))
    free_gb = snapshot.vram_free_mb / 1024.0
    total_gb = snapshot.vram_total_mb / 1024.0
    cost_gb = worker_cost / 1024.0
    reserve_text = (
        f"预留 {vram_reserve / 1024.0:.2f} GB"
        if low_vram_reserve
        else f"预留 {vram_reserve / 1024.0:.1f} GB"
    )
    reason = (
        f"{snapshot.gpu_name}（空闲显存 {free_gb:.1f}/{total_gb:.1f} GB，"
        f"单实例估算 {cost_gb:.1f} GB，{reserve_text}，温度 {snapshot.temp_c:.0f}°C，"
        f"待处理 {jobs} 句）→ 建议启动 {target} 个本地并发 worker"
    )
    return target, reason


@dataclass(frozen=True)
class ScaleDecision:
    """Action returned by :meth:`LocalAutoscaler.evaluate`."""

    action: str = "none"  # none | scale_up | scale_down
    delta: int = 0
    reason: str = ""


class LocalAutoscaler:
    """Hysteresis + cooldown controller for dynamic local TTS worker scaling."""

    def __init__(
        self,
        *,
        per_worker_vram_mb: float = 3800.0,
        min_workers: int = 1,
        max_workers: int = DEFAULT_MAX_AUTO_LOCAL_WORKERS,
        scale_up_cooldown_s: float = 25.0,
        scale_down_cooldown_s: float = 20.0,
        critical_down_cooldown_s: float = 10.0,
        oom_cooldown_s: float = 120.0,
        hysteresis: int = 2,
        allow_tail_drain: bool = False,
        low_vram_reserve: bool = False,
    ) -> None:
        self.per_worker_vram_mb = max(1500.0, float(per_worker_vram_mb))
        self.min_workers = max(1, int(min_workers))
        self.max_workers = max(self.min_workers, int(max_workers))
        self.effective_max_workers = self.max_workers
        self.low_vram_reserve = bool(low_vram_reserve)
        self.vram_reserve_mb = LOW_VRAM_RESERVE_MB if self.low_vram_reserve else 2048.0
        self.vram_pressure_mb = LOW_VRAM_PRESSURE_MB if self.low_vram_reserve else DEFAULT_VRAM_PRESSURE_MB
        self.vram_critical_mb = LOW_VRAM_CRITICAL_MB if self.low_vram_reserve else DEFAULT_VRAM_CRITICAL_MB
        self.scale_up_cooldown_s = max(0.0, float(scale_up_cooldown_s))
        self.scale_down_cooldown_s = max(0.0, float(scale_down_cooldown_s))
        self.critical_down_cooldown_s = max(0.0, float(critical_down_cooldown_s))
        self.oom_cooldown_s = max(0.0, float(oom_cooldown_s))
        self.hysteresis = max(1, int(hysteresis))
        self.allow_tail_drain = bool(allow_tail_drain)

        self._up_streak = 0
        self._down_streak = 0
        self._tail_streak = 0
        self._last_scale_at = -1e9
        self._oom_cooldown_until = -1e9
        self._scale_up_check: Optional[Tuple[int, float, float]] = None
        self._fault_capped: bool = False
        self._standby_ready_streak: int = 0

    def update_measured_worker_vram(self, delta_mb: float) -> None:
        """Refine per-worker VRAM estimate from an observed boot delta."""
        if delta_mb < 1000.0:
            return
        observed = max(2800.0, min(12000.0, float(delta_mb) + 300.0))
        # Keep conservative upper bound mixed with EMA so underestimates do not trigger OOM.
        ema = 0.5 * self.per_worker_vram_mb + 0.5 * observed
        self.per_worker_vram_mb = max(2800.0, min(12000.0, max(ema, observed * 0.95)))

    def recovery_vram_reserve_mb(self, vram_total_mb: float) -> float:
        """Return safe free-VRAM headroom required before recovering workers after GPU pressure."""
        total = float(vram_total_mb or 0.0)
        if total <= 0.0:
            return max(self.vram_reserve_mb, 1024.0)
        return min(
            max(self.vram_reserve_mb, 1024.0),
            max(self.vram_reserve_mb, total * 0.10),
        )

    def record_gpu_fault(
        self,
        active_workers: int,
        *,
        kind: str = "oom",
        now: Optional[float] = None,
    ) -> int:
        """Temporarily lower worker cap after a GPU fault and suppress scale-up during cooldown."""
        _ = kind  # Reserved for future per-kind differentiation
        cur_now = time.monotonic() if now is None else float(now)
        new_cap = max(self.min_workers, int(active_workers) - 1)
        self.effective_max_workers = max(self.min_workers, min(self.effective_max_workers, new_cap))
        self._fault_capped = True
        self._oom_cooldown_until = cur_now + self.oom_cooldown_s
        self._up_streak = 0
        self._scale_up_check = None
        self._standby_ready_streak = 0
        return self.effective_max_workers

    def record_oom(self, active_workers: int, now: Optional[float] = None) -> int:
        """Lower effective worker cap after CUDA OOM and suppress scale-up during cooldown."""
        return self.record_gpu_fault(active_workers, kind="oom", now=now)

    def compute_shed_count(
        self,
        snapshot: Optional[ResourceSnapshot],
        remaining_workers: int,
        *,
        allow_zero: bool = False,
    ) -> int:
        """Estimate how many remaining local workers should retire to restore safe VRAM headroom."""
        if snapshot is None or remaining_workers <= 0:
            return 0
        target_free = max(
            self.vram_reserve_mb,
            self.recovery_vram_reserve_mb(snapshot.vram_total_mb),
        )
        if snapshot.vram_free_mb >= target_free:
            return 0
        deficit = target_free - snapshot.vram_free_mb
        shed = max(1, math.ceil(deficit / max(1500.0, self.per_worker_vram_mb)))
        max_shed = int(remaining_workers) if allow_zero else max(0, int(remaining_workers) - 1)
        return min(max_shed, shed)

    def evaluate_standby_recovery(
        self,
        snapshot: Optional[ResourceSnapshot],
        *,
        now: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """Determine whether GPU resources are free enough to resume from 0-worker standby."""
        _ = now
        if snapshot is None:
            return False, ""
        reserve = self.recovery_vram_reserve_mb(snapshot.vram_total_mb)
        need_mb = self.per_worker_vram_mb + reserve
        vram_ok = snapshot.vram_free_mb >= need_mb
        ram_ok = snapshot.ram_avail_mb <= 0.0 or snapshot.ram_avail_mb >= (2500.0 + 3072.0)
        temp_ok = snapshot.temp_c < 80.0
        if vram_ok and ram_ok and temp_ok:
            self._standby_ready_streak += 1
            if self._standby_ready_streak >= self.hysteresis:
                self._standby_ready_streak = 0
                return True, (
                    f"GPU 资源已空闲（空闲显存 {snapshot.vram_free_mb / 1024.0:.1f}/"
                    f"{snapshot.vram_total_mb / 1024.0:.1f} GB，温度 {snapshot.temp_c:.0f}°C），"
                    "恢复本地配音 worker"
                )
            return False, (
                f"GPU 显存已回升（{snapshot.vram_free_mb / 1024.0:.1f} GB），确认稳定中…"
            )
        self._standby_ready_streak = 0
        reasons: List[str] = []
        if not vram_ok:
            reasons.append(
                f"空闲显存 {snapshot.vram_free_mb / 1024.0:.1f} GB < 所需 {need_mb / 1024.0:.1f} GB"
            )
        if not ram_ok:
            reasons.append(f"可用内存 {snapshot.ram_avail_mb / 1024.0:.1f} GB 偏紧")
        if not temp_ok:
            reasons.append(f"GPU 温度 {snapshot.temp_c:.0f}°C 过高")
        return False, "，".join(reasons)

    def evaluate(
        self,
        snapshot: Optional[ResourceSnapshot],
        *,
        active_workers: int,
        booting_workers: int,
        pending_local_jobs: int,
        local_chars_per_sec: float = 0.0,
        now: Optional[float] = None,
    ) -> ScaleDecision:
        """Evaluate GPU/RAM/queue pressure and emit a scale-up/scale-down/none decision."""
        cur_now = time.monotonic() if now is None else float(now)
        if snapshot is not None and snapshot.vram_total_mb > 0:
            self.vram_reserve_mb = compute_vram_reserve_mb(
                snapshot.vram_total_mb, low_reserve=self.low_vram_reserve
            )

        # 1. Critical immediate scale-down (short cooldown to let a retiring worker exit)
        if (
            snapshot is not None
            and active_workers > self.min_workers
            and (cur_now - self._last_scale_at) >= self.critical_down_cooldown_s
        ):
            if snapshot.vram_free_mb < self.vram_critical_mb:
                self._down_streak = 0
                self._up_streak = 0
                self._last_scale_at = cur_now
                deficit = max(0.0, self.vram_reserve_mb - snapshot.vram_free_mb)
                drop = min(
                    active_workers - self.min_workers,
                    max(1, math.ceil(deficit / max(1500.0, self.per_worker_vram_mb))),
                )
                return ScaleDecision(
                    "scale_down",
                    drop,
                    f"显存余量告急（仅剩 {snapshot.vram_free_mb:.0f} MB），立即释放 {drop} 个本地 worker",
                )
            if snapshot.temp_c >= 87.0:
                self._down_streak = 0
                self._up_streak = 0
                self._last_scale_at = cur_now
                return ScaleDecision(
                    "scale_down",
                    1,
                    f"GPU 温度过高（{snapshot.temp_c:.0f}°C），立即释放 1 个本地 worker 降温",
                )

        # 2. Sustained resource pressure scale-down
        pressure_reason = ""
        if snapshot is not None:
            if snapshot.temp_c >= 83.0:
                pressure_reason = f"GPU 持续高温（{snapshot.temp_c:.0f}°C），降并发降温"
            elif snapshot.vram_free_mb < self.vram_pressure_mb:
                pressure_reason = f"显存持续偏紧（仅剩 {snapshot.vram_free_mb:.0f} MB），释放多余 worker"
            elif 0.0 < snapshot.ram_avail_mb < 2048.0:
                pressure_reason = f"系统内存偏紧（可用 {snapshot.ram_avail_mb:.0f} MB），释放多余 worker"

        if pressure_reason and active_workers > self.min_workers:
            self._down_streak += 1
            if (
                self._down_streak >= self.hysteresis
                and (cur_now - self._last_scale_at) >= self.scale_down_cooldown_s
            ):
                self._down_streak = 0
                self._up_streak = 0
                self._last_scale_at = cur_now
                return ScaleDecision("scale_down", 1, pressure_reason)
        else:
            self._down_streak = 0

        # 3. Queue tail drain: disabled by default so warm workers stay alive for queued videos
        if (
            self.allow_tail_drain
            and active_workers > self.min_workers
            and booting_workers == 0
            and pending_local_jobs < active_workers
        ):
            self._tail_streak += 1
            if (
                self._tail_streak >= self.hysteresis
                and (cur_now - self._last_scale_at) >= self.scale_down_cooldown_s
            ):
                self._tail_streak = 0
                self._up_streak = 0
                self._last_scale_at = cur_now
                return ScaleDecision(
                    "scale_down",
                    1,
                    f"剩余本地待合成任务仅 {pending_local_jobs} 句（低于当前 {active_workers} 并发），释放 1 个多余 worker 回收显存",
                )
        else:
            self._tail_streak = 0

        # 4. Throughput saturation check after an earlier scale-up
        if self._scale_up_check is not None:
            prev_workers, baseline_rate, checked_at = self._scale_up_check
            if (cur_now - checked_at) >= 25.0 and local_chars_per_sec > 0.0:
                if local_chars_per_sec < baseline_rate * 1.05:
                    self.effective_max_workers = max(
                        self.min_workers,
                        min(self.effective_max_workers, prev_workers),
                    )
                self._scale_up_check = None

        # 5. Headroom scale-up (also gradually relax fault cap once cooldown passes and GPU is clear)
        if (
            self._fault_capped
            and cur_now >= self._oom_cooldown_until
            and snapshot is not None
            and snapshot.temp_c < 75.0
            and snapshot.vram_free_mb >= (self.per_worker_vram_mb + self.recovery_vram_reserve_mb(snapshot.vram_total_mb))
        ):
            self.effective_max_workers = min(self.max_workers, self.effective_max_workers + 1)
            if self.effective_max_workers >= self.max_workers:
                self._fault_capped = False

        can_consider_up = (
            snapshot is not None
            and booting_workers == 0
            and active_workers < self.effective_max_workers
            and cur_now >= self._oom_cooldown_until
            and (cur_now - self._last_scale_at) >= self.scale_up_cooldown_s
            and pending_local_jobs >= max(3, active_workers * 3)
        )
        if can_consider_up and snapshot is not None:
            vram_ok = snapshot.vram_free_mb >= (self.per_worker_vram_mb + self.vram_reserve_mb)
            ram_ok = snapshot.ram_avail_mb <= 0.0 or snapshot.ram_avail_mb >= (2500.0 + 3072.0)
            temp_ok = snapshot.temp_c < 75.0
            has_compute_headroom = (
                (snapshot.power_limit_w > 0.0 and snapshot.power_draw_w < snapshot.power_limit_w * 0.82)
                or (snapshot.mem_util_pct < 65.0 and snapshot.gpu_util_pct < 92.0)
                or (snapshot.max_clock_mhz > 0.0 and snapshot.clock_mhz < snapshot.max_clock_mhz * 0.80)
            )
            if vram_ok and ram_ok and temp_ok and has_compute_headroom:
                self._up_streak += 1
                if self._up_streak >= self.hysteresis:
                    self._up_streak = 0
                    self._last_scale_at = cur_now
                    if local_chars_per_sec > 0.0:
                        self._scale_up_check = (active_workers, float(local_chars_per_sec), cur_now)
                    else:
                        self._scale_up_check = None
                    reason = (
                        f"GPU 仍有余量（功耗 {snapshot.power_draw_w:.0f}/{snapshot.power_limit_w:.0f} W，"
                        f"空闲显存 {snapshot.vram_free_mb / 1024.0:.1f} GB，"
                        f"温度 {snapshot.temp_c:.0f}°C，待合成 {pending_local_jobs} 句），"
                        f"动态拉起第 {active_workers + 1} 个本地 worker"
                    )
                    return ScaleDecision("scale_up", 1, reason)
            else:
                self._up_streak = 0
        else:
            self._up_streak = 0

        return ScaleDecision("none", 0, "")


def _is_provider_alive(provider: Any) -> bool:
    if provider is None:
        return False
    proc = getattr(provider, "process", None)
    if proc is not None:
        try:
            return proc.poll() is None
        except Exception:  # noqa: BLE001
            return False
    is_alive_fn = getattr(provider, "is_alive", None)
    if callable(is_alive_fn):
        try:
            return bool(is_alive_fn())
        except Exception:  # noqa: BLE001
            return False
    return False


def _is_provider_healthy(provider: Any) -> bool:
    if not _is_provider_alive(provider):
        return False
    if getattr(provider, "_poisoned", False) or getattr(provider, "_crashed", False):
        return False
    is_healthy_fn = getattr(provider, "is_healthy", None)
    if callable(is_healthy_fn):
        try:
            return bool(is_healthy_fn())
        except Exception:  # noqa: BLE001
            return False
    return True


def _close_quietly(provider: Any, *, fast: bool = False) -> None:
    if provider is None:
        return
    try:
        if fast:
            try:
                provider.close(timeout=1.0, force=True)
            except TypeError:
                provider.close()
        else:
            provider.close()
    except Exception:  # noqa: BLE001
        pass


def _close_providers(providers: List[Any], *, fast: bool = False) -> None:
    if len(providers) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(providers)) as executor:
            futures = [executor.submit(_close_quietly, p, fast=fast) for p in providers]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    pass
    elif len(providers) == 1:
        _close_quietly(providers[0], fast=fast)


class LocalRuntimePool:
    """Keep warm local MingProvider subprocesses alive across queued videos."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._signature: Optional[tuple] = None
        self._idle_providers: List[Any] = []
        self._active_providers: Dict[int, Any] = {}
        self._busy_count: int = 0
        self._idle_timer: Optional[threading.Timer] = None
        self._idle_deadline: float = 0.0
        self._measured_vram_by_sig: Dict[tuple, float] = {}

    def register_active(self, provider: Any) -> None:
        if provider is None:
            return
        with self._lock:
            self._active_providers[id(provider)] = provider

    def unregister_active(self, provider: Any) -> None:
        if provider is None:
            return
        with self._lock:
            self._active_providers.pop(id(provider), None)

    def has_providers(self) -> bool:
        with self._lock:
            return bool(self._idle_providers or self._active_providers)

    def record_measured_vram(self, signature: tuple, delta_mb: float) -> Optional[float]:
        """Persist observed per-worker boot VRAM (with CUDA Graph cushion) for this runtime signature."""
        if delta_mb < 1000.0:
            return self.get_measured_vram(signature)
        observed = max(2800.0, min(12000.0, float(delta_mb) + 300.0))
        with self._lock:
            prev = self._measured_vram_by_sig.get(signature)
            if prev is None:
                updated = observed
            else:
                ema = 0.5 * prev + 0.5 * observed
                updated = max(2800.0, min(12000.0, max(ema, observed * 0.95)))
            self._measured_vram_by_sig[signature] = updated
            return updated

    def get_measured_vram(self, signature: tuple) -> Optional[float]:
        """Return persisted per-worker VRAM footprint for ``signature``, if recorded."""
        with self._lock:
            return self._measured_vram_by_sig.get(signature)

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        self._idle_deadline = 0.0

    def mark_busy(self) -> None:
        with self._lock:
            self._busy_count += 1
            self._cancel_idle_timer_locked()

    def mark_idle(
        self,
        idle_minutes: Optional[float] = None,
        *,
        log: Callable[[str], None] = print,
        async_release: bool = False,
    ) -> None:
        if idle_minutes is None:
            try:
                idle_minutes = float(load_key_or("dubbing.local_idle_release_minutes", 3))
            except Exception:  # noqa: BLE001
                idle_minutes = 3.0
        idle_minutes = max(0.0, float(idle_minutes))

        stale_to_close: List[Any] = []
        immediate_providers: List[Any] = []
        should_release_now = False
        kept_count = 0
        with self._lock:
            self._busy_count = max(0, self._busy_count - 1)
            if self._busy_count > 0:
                return
            alive: List[Any] = []
            for p in self._idle_providers:
                if _is_provider_healthy(p):
                    alive.append(p)
                else:
                    stale_to_close.append(p)
            self._idle_providers = alive
            self._cancel_idle_timer_locked()
            if not alive:
                self._signature = None
            elif idle_minutes <= 0.0:
                if async_release:
                    immediate_providers = list(self._idle_providers)
                    self._idle_providers = []
                    self._signature = None
                else:
                    should_release_now = True
            else:
                delay = idle_minutes * 60.0
                self._idle_deadline = time.time() + delay
                timer = threading.Timer(delay, self._on_idle_timeout, kwargs={"log": log})
                timer.daemon = True
                self._idle_timer = timer
                timer.start()
                kept_count = len(alive)

        for p in stale_to_close:
            _close_quietly(p, fast=True)

        if immediate_providers:
            if log:
                log(f"本地配音：队列已完成，正在立即释放 {len(immediate_providers)} 个热 worker…")

            def _bg_release() -> None:
                _close_providers(immediate_providers)
                if log:
                    log(f"已释放 {len(immediate_providers)} 个本地配音 worker（队列完成（设置为立即释放））")

            threading.Thread(target=_bg_release, name="local-idle-release", daemon=True).start()
        elif should_release_now:
            self.release_all(log=log, reason="队列完成（设置为立即释放）")
        elif kept_count > 0:
            log(f"本地配音：队列已完成，保留 {kept_count} 个热 worker（空闲 {idle_minutes:g} 分钟后自动释放显存）")

    def _on_idle_timeout(self, log: Callable[[str], None] = print) -> None:
        with self._lock:
            if self._busy_count > 0:
                return
            self._idle_timer = None
            self._idle_deadline = 0.0
        self.release_all(log=log, reason="空闲超时自动释放")

    def checkout(self, signature: tuple, *, max_count: Optional[int] = None) -> List[Any]:
        to_close: List[Any] = []
        checked_out: List[Any] = []
        with self._lock:
            self._cancel_idle_timer_locked()
            if self._signature != signature:
                to_close.extend(self._idle_providers)
                self._idle_providers = []
                self._signature = signature
            alive: List[Any] = []
            for p in self._idle_providers:
                if _is_provider_healthy(p):
                    alive.append(p)
                else:
                    to_close.append(p)
            limit = len(alive) if max_count is None else max(0, int(max_count))
            checked_out = alive[:limit]
            self._idle_providers = alive[limit:]
            for p in checked_out:
                self._active_providers[id(p)] = p
        for p in to_close:
            _close_quietly(p, fast=True)
        return checked_out

    def checkin(
        self,
        signature: tuple,
        providers: Iterable[Any],
        *,
        max_keep: Optional[int] = None,
    ) -> int:
        to_close: List[Any] = []
        kept = 0
        provider_list = list(providers)
        with self._lock:
            for p in provider_list:
                self._active_providers.pop(id(p), None)
            if self._signature not in (None, signature):
                to_close.extend(provider_list)
            else:
                self._signature = signature
                existing_ids = {id(p) for p in self._idle_providers}
                alive_existing: List[Any] = []
                for p in self._idle_providers:
                    if _is_provider_healthy(p):
                        alive_existing.append(p)
                    else:
                        to_close.append(p)
                self._idle_providers = alive_existing
                for p in provider_list:
                    if id(p) in existing_ids:
                        continue
                    if not _is_provider_healthy(p):
                        to_close.append(p)
                        continue
                    if max_keep is not None and len(self._idle_providers) >= max(0, int(max_keep)):
                        to_close.append(p)
                        continue
                    self._idle_providers.append(p)
                    existing_ids.add(id(p))
                    kept += 1
        for p in to_close:
            _close_quietly(p, fast=True)
        return kept

    def warm_count(self) -> int:
        with self._lock:
            return sum(1 for p in self._idle_providers if _is_provider_healthy(p))

    def ensure_vram_headroom(
        self,
        needed_mb: float = 6500.0,
        *,
        device: str = "cuda:0",
        probe_fn: Optional[Callable[[], Optional[ResourceSnapshot]]] = None,
        log: Callable[[str], None] = print,
    ) -> int:
        try:
            from core.vram_utils import detect_and_reclaim_main_process_vram

            detect_and_reclaim_main_process_vram(
                threshold_mb=128.0,
                log=log,
                reason="ASR 显存预检",
            )
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            if not self._idle_providers:
                return 0
        probe = probe_fn or (lambda: probe_gpu_metrics(device))
        released = 0
        while True:
            with self._lock:
                if not self._idle_providers:
                    break
            snap = probe()
            if snap is not None and snap.vram_free_mb >= float(needed_mb):
                break
            victim = None
            has_more = False
            with self._lock:
                if self._idle_providers:
                    victim = self._idle_providers.pop()
                    has_more = bool(self._idle_providers)
            if victim is None:
                break
            _close_quietly(victim)
            released += 1
            if snap is None:
                # Without GPU telemetry, release one per call conservatively; wait loop stops if unknown
                break
            if has_more:
                time.sleep(0.3)
        if released > 0:
            log(f"[本地配音池] 为 ASR 腾出显存：释放 {released} 个空闲 worker，保留 {self.warm_count()} 个热 worker")
        return released

    def idle_remaining_seconds(self) -> float:
        with self._lock:
            if self._idle_deadline <= 0:
                return 0.0
            return max(0.0, self._idle_deadline - time.time())

    def release_all(
        self,
        *,
        log: Optional[Callable[[str], None]] = None,
        reason: str = "手动释放",
        fast: bool = False,
        include_active: bool = False,
    ) -> int:
        with self._lock:
            self._cancel_idle_timer_locked()
            providers = list(self._idle_providers)
            self._idle_providers = []
            self._signature = None
            if include_active and self._active_providers:
                seen = {id(p) for p in providers}
                for pid, p in list(self._active_providers.items()):
                    if pid not in seen:
                        providers.append(p)
                        seen.add(pid)
                self._active_providers.clear()
        released = len(providers)
        _close_providers(providers, fast=fast)
        if log and released:
            log(f"已释放 {released} 个本地配音 worker（{reason}）")
        return released


_GLOBAL_LOCAL_POOL: Optional[LocalRuntimePool] = None
_GLOBAL_LOCAL_POOL_LOCK = threading.Lock()


def has_local_pool() -> bool:
    return _GLOBAL_LOCAL_POOL is not None


def get_local_pool() -> LocalRuntimePool:
    global _GLOBAL_LOCAL_POOL
    with _GLOBAL_LOCAL_POOL_LOCK:
        if _GLOBAL_LOCAL_POOL is None:
            _GLOBAL_LOCAL_POOL = LocalRuntimePool()
        return _GLOBAL_LOCAL_POOL
