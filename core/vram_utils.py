"""Main-process GPU VRAM detection and reclamation helpers.

All helpers inspect ``sys.modules.get("torch")`` instead of importing ``torch``
at module load time, so GUI startup and CPU-only flows incur zero CUDA overhead.
"""

from __future__ import annotations

import gc
import sys
from typing import Callable, Dict, Optional

_MIB = 1024.0 * 1024.0


def _empty_reclaim_stats() -> Dict[str, float]:
    return {
        "before_alloc_mb": 0.0,
        "before_reserved_mb": 0.0,
        "after_alloc_mb": 0.0,
        "after_reserved_mb": 0.0,
        "reclaimed_mb": 0.0,
    }


def _torch_cuda_active():
    torch_mod = sys.modules.get("torch")
    if torch_mod is None:
        return None
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is None:
        return None
    try:
        if not cuda.is_available() or not cuda.is_initialized():
            return None
    except Exception:  # noqa: BLE001
        return None
    return torch_mod


def reclaim_torch_cuda_vram(
    *,
    clear_cublas: bool = True,
    log: Optional[Callable[[str], None]] = None,
    reason: str = "",
    min_log_freed_mb: float = 128.0,
) -> Dict[str, float]:
    """Reclaim PyTorch CUDA caching-allocator segments and (optionally) cuBLAS workspaces."""
    torch_mod = _torch_cuda_active()
    if torch_mod is None:
        return _empty_reclaim_stats()

    cuda = torch_mod.cuda
    try:
        before_alloc_mb = float(cuda.memory_allocated()) / _MIB
        before_reserved_mb = float(cuda.memory_reserved()) / _MIB
    except Exception:  # noqa: BLE001
        return _empty_reclaim_stats()

    gc.collect()
    try:
        cuda.synchronize()
    except Exception:  # noqa: BLE001
        pass

    if clear_cublas:
        c_mod = getattr(torch_mod, "_C", None)
        clear_fn = getattr(c_mod, "_cuda_clearCublasWorkspaces", None) if c_mod is not None else None
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:  # noqa: BLE001
                pass

    gc.collect()
    try:
        cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass

    ipc_collect = getattr(cuda, "ipc_collect", None)
    if callable(ipc_collect):
        try:
            ipc_collect()
        except Exception:  # noqa: BLE001
            pass

    try:
        after_alloc_mb = float(cuda.memory_allocated()) / _MIB
        after_reserved_mb = float(cuda.memory_reserved()) / _MIB
    except Exception:  # noqa: BLE001
        after_alloc_mb = before_alloc_mb
        after_reserved_mb = before_reserved_mb

    reclaimed_mb = max(0.0, before_reserved_mb - after_reserved_mb)
    if log is not None and reclaimed_mb >= float(min_log_freed_mb):
        suffix = f"，{reason}" if reason else ""
        log(
            f"[显存回收] 已回收主进程缓存显存 {reclaimed_mb / 1024.0:.2f} GB"
            f"（PyTorch 保留 {before_reserved_mb / 1024.0:.2f} → {after_reserved_mb / 1024.0:.2f} GB{suffix}）"
        )

    return {
        "before_alloc_mb": before_alloc_mb,
        "before_reserved_mb": before_reserved_mb,
        "after_alloc_mb": after_alloc_mb,
        "after_reserved_mb": after_reserved_mb,
        "reclaimed_mb": reclaimed_mb,
    }


def detect_and_reclaim_main_process_vram(
    *,
    threshold_mb: float = 256.0,
    log: Optional[Callable[[str], None]] = None,
    reason: str = "",
) -> float:
    """Detect residual GPU models or reserved CUDA cache in the main process and reclaim it."""
    qwen_mod = sys.modules.get("core.qwen_asr")
    if qwen_mod is not None:
        keep_depth = int(getattr(qwen_mod, "_KEEP_MODELS_DEPTH", 0) or 0)
        has_cached = (
            getattr(qwen_mod, "_CACHED_ASR", None) is not None
            or getattr(qwen_mod, "_CACHED_ALIGNER", None) is not None
        )
        if keep_depth == 0 and has_cached:
            release_fn = getattr(qwen_mod, "release_cached_models", None)
            if callable(release_fn):
                try:
                    release_fn("all")
                except Exception:  # noqa: BLE001
                    pass

    torch_mod = _torch_cuda_active()
    if torch_mod is None:
        return 0.0

    try:
        before_reserved_mb = float(torch_mod.cuda.memory_reserved()) / _MIB
    except Exception:  # noqa: BLE001
        return 0.0

    if before_reserved_mb < float(threshold_mb):
        return 0.0

    stats = reclaim_torch_cuda_vram(
        clear_cublas=True,
        log=log,
        reason=reason,
        min_log_freed_mb=64.0,
    )
    if stats["after_reserved_mb"] >= 512.0 and log is not None:
        log(
            f"[显存检测] 回收后主进程仍保留 {stats['after_reserved_mb'] / 1024.0:.2f} GB"
            f"（已分配 {stats['after_alloc_mb'] / 1024.0:.2f} GB），可能仍有未释放的 GPU 对象"
        )
    return stats["reclaimed_mb"]
