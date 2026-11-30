"""ASR 后端路由：默认按识别语言自动分流，也允许强制指定 qwen / whisper。

为什么需要分流（2026-11-30 实测，详见 devdocs/05-guides/10-v4原生重构方案.md 6.4）
-------------------------------------------------------------------------------
拿课程自带的中/日/韩人工参考字幕算 CER：

* 中文：Qwen3-ASR 1.7B 9.02% vs whisper large-v3 9.84%（Qwen 略优，且标点齐全）
* 日语：whisper 1.03–1.06% vs Qwen 7–18%（whisper 明显更准）
* 韩语：whisper 5.77% vs Qwen 6.62%（whisper 略优）

所以默认策略是 **ja/ko → whisper，其余 → qwen**；用户把 `asr.backend` 设成
`qwen` 或 `whisper` 时无条件服从（对应后端不可用时才回退，并打印原因）。

`asr.backend: auto` 且 `whisper.language: auto` 时，调用方应先用
`core.qwen_asr.detect_language()` 探一下语言，再把结果传给 `resolve_backend()`。
"""

from __future__ import annotations

import importlib.util
from typing import Optional

from core.config_utils import load_key_or


#: 实测 CER 更低的语言——这些语言用 whisper
WHISPER_LANGUAGES = frozenset({"ja", "ko"})

BACKENDS = ("qwen", "whisper")
AUTO = "auto"


def normalize_language(language) -> Optional[str]:
    """`zh-CN` / `zh_CN` / `JA` → `zh` / `ja`；`auto`/空 → None。"""
    if language is None:
        return None
    code = str(language).strip().lower().replace("_", "-")
    if not code or code in ("auto", "none", "null"):
        return None
    return code.split("-")[0]


def installed(backend: str) -> bool:
    """后端依赖是否可 import（只查包，不加载模型）。"""
    module = {"qwen": "qwen_asr", "whisper": "whisperx"}.get(backend)
    if module is None:
        raise ValueError(f"未知 ASR 后端 {backend!r}，只支持 {BACKENDS}")
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def available() -> dict:
    return {backend: installed(backend) for backend in BACKENDS}


def configured_backend() -> str:
    """读取 `asr.backend`；旧配置里有 `asr_engine` 时做一次映射。"""
    value = load_key_or("asr.backend")
    if value is None:
        legacy = load_key_or("asr_engine")
        if legacy == "volcano":
            return "whisper"  # 火山下线后回退到 whisper（本地路径仍然可用）
        if legacy:
            return "whisper"
        return AUTO
    value = str(value).strip().lower()
    return value if value in (AUTO,) + BACKENDS else AUTO


def preferred_for(language) -> str:
    """语言 → 理想后端（不看依赖是否安装）。"""
    return "whisper" if normalize_language(language) in WHISPER_LANGUAGES else "qwen"


def resolve_backend(language=None, forced: Optional[str] = None) -> str:
    """决定本次运行用哪个后端。

    * `forced` 或配置里的 `asr.backend` 为 `qwen`/`whisper`：服从（缺依赖时回退并提示）；
    * `auto`：按语言分流；语言未知（None/auto）时默认 qwen（它自己会探测语言）。
    """
    choice = (forced or configured_backend() or AUTO).strip().lower()
    if choice not in (AUTO,) + BACKENDS:
        choice = AUTO

    state = available()
    if choice in BACKENDS:
        if state.get(choice):
            return choice
        fallback = "whisper" if choice == "qwen" else "qwen"
        if state.get(fallback):
            print(f"[ASR] 配置要求 {choice}，但依赖未安装；回退到 {fallback}")
            return fallback
        raise ImportError(
            f"ASR 后端 {choice} 不可用：请运行 installer.py 安装对应依赖"
            f"（qwen → qwen-asr；whisper → whisperx）。当前可用：{state}"
        )

    want = preferred_for(language)
    if state.get(want):
        return want
    other = "whisper" if want == "qwen" else "qwen"
    if state.get(other):
        print(f"[ASR] 首选 {want} 未安装（语言 {language!r}）；回退到 {other}")
        return other
    raise ImportError(f"没有可用的 ASR 后端：{state}。请运行 installer.py 安装依赖。")
