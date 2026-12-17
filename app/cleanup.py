"""清理转录缓存 / 结果目录（设置页的「清理」按钮用）。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

CACHE_DIR = ".cache/asr"


def dir_size(path) -> int:
    root = Path(path)
    if not root.exists():
        return 0
    total = 0
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def cache_info(path: str | Path | None = None) -> dict:
    root = Path(path or CACHE_DIR)
    entries = 0
    if root.is_dir():
        entries = sum(1 for item in root.iterdir() if item.is_dir())
    return {"path": str(root), "entries": entries, "bytes": dir_size(root)}


def results_info(path: str | Path | None = None) -> dict:
    from app.engine import results_root

    root = Path(path) if path is not None else results_root()
    count = sum(1 for item in root.iterdir() if item.is_dir()) if root.is_dir() else 0
    return {"path": str(root), "folders": count, "bytes": dir_size(root)}


def clear_cache(path: str | Path | None = None) -> bool:
    root = Path(path or CACHE_DIR)
    if not root.exists():
        return False
    shutil.rmtree(root)
    return True


def clear_results(path: str | Path | None = None) -> int:
    """删除 results 下的所有任务目录，返回删除数量。"""
    from app.engine import results_root

    root = Path(path) if path is not None else results_root()
    if not root.is_dir():
        return 0
    removed = 0
    for item in list(root.iterdir()):
        if item.is_dir():
            shutil.rmtree(item)
            removed += 1
    return removed
