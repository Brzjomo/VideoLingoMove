"""并发度：LLM 调用与本地 CPU 任务分开配置。

历史背景
--------
旧配置只有一个 `max_workers: 1000`，同时被 step3.2（LLM 断句）、step4.2（翻译）、
step5（本地切分）读取。1000 个线程并发打同一家 API，既容易触发限流/429，
又让"停止"很难及时生效（排队中的请求退出时要等）。

现在拆成两个键：
* `api.max_workers`：LLM 调用并发，默认 8（可 1–2500；DeepSeek 并发上限已到 2500）；
* `local.max_workers`：本地 CPU 并发，默认 `min(8, CPU 核数)`。

为兼容老配置：只写了 `max_workers` 且数值 ≤ 上限时，仍按它生效；写成 1000 这类
明显不合理的值则忽略（回落到默认），避免把限流问题再带回来。
"""

from __future__ import annotations

import os

from core.config_utils import load_key_or

DEFAULT_API_WORKERS = 8
#: DeepSeek 并发上限已开放到 2500；旧的单一 max_workers 仍只按 32 兜底识别
MAX_API_WORKERS = 2500
LEGACY_MAX_WORKERS = 32
MAX_LOCAL_WORKERS = 64


def _positive_int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _clamp(value, low, high, default):
    number = _positive_int(value)
    if number is None:
        return default
    return max(low, min(high, number))


def _legacy():
    """老键 `max_workers`；只在数值合理时采用。"""
    number = _positive_int(load_key_or("max_workers"))
    if number is not None and number <= LEGACY_MAX_WORKERS:
        return number
    return None


def api_workers(explicit=None) -> int:
    """LLM 调用并发数（翻译/润色/LLM 断句）。"""
    if explicit is not None:
        return _clamp(explicit, 1, MAX_API_WORKERS, DEFAULT_API_WORKERS)
    value = load_key_or("api.max_workers")
    if value is None:
        value = _legacy()
    return _clamp(value, 1, MAX_API_WORKERS, DEFAULT_API_WORKERS)


def local_workers(explicit=None) -> int:
    """本地 CPU 并发数（切分、spaCy 等）。"""
    default = min(8, os.cpu_count() or 4)
    if explicit is not None:
        return _clamp(explicit, 1, MAX_LOCAL_WORKERS, default)
    value = load_key_or("local.max_workers")
    if value is None:
        value = _legacy()
    return _clamp(value, 1, MAX_LOCAL_WORKERS, default)
