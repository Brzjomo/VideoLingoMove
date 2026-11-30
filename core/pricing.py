"""DeepSeek 计价：峰谷时段 + 缓存命中/未命中 + 输出。

为什么单独一个模块
------------------
旧实现把三个单价写死在 `easy_util.py`（1 / 0.02 / 2 元每百万），还用一个猜出来的
`cached_token_rate = 0.3` 去估缓存命中。于是同一个视频的"预计花费"只是按 token 总数
乘一个固定比例，既不知道自己实际命中多少缓存，也没法按峰谷分档。

本模块的做法
------------
* 单价表来自 `config.yaml` 的 `pricing` 段：每个模型 6 个数（3 类 token × 2 个时段），
  与用户界面上看到的价目表一一对应，用户改完立即生效；
* 时段由 `pricing.windows` 决定（默认 DeepSeek：高峰 08:30–00:30、空闲 00:30–08:30，
  时区 `Asia/Shanghai`），窗口支持跨零点；
* 每次调用按**实际 usage** 记账：缓存命中 tokens、缓存未命中 tokens、输出 tokens，
  各自乘对应单价；金额保留 6 位小数参与累加，展示时四舍五入到 4 位；
* 一个视频一个 `Ledger`，按阶段（`log_title`）汇总，输出 JSON 台账与可读报表。

单位与口径
----------
* 单价单位：元 / 百万 tokens（与厂商价目表一致）。
* `peak` = 高峰，`off_peak` = 空闲（低谷）；时段未命中任何窗口时按 `peak` 计（宁高勿低）。
* 本地计算（ASR / Demucs / spaCy）不产生费用，只在报表里显示耗时。
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 三类 token，与 config.yaml 里的键名一致
KINDS: Tuple[str, str, str] = ("input_cache_hit", "input_cache_miss", "output")
TIERS: Tuple[str, str] = ("peak", "off_peak")

#: 默认价目表 = 用户截图里的 DeepSeek 价（元/百万 tokens）
DEFAULT_PRICING: Dict[str, Any] = {
    "currency": "CNY",
    "timezone": "Asia/Shanghai",
    "windows": {"peak": "08:30-00:30", "off_peak": "00:30-08:30"},
    "models": {
        "deepseek-chat": {
            "input_cache_hit": {"peak": 0.04, "off_peak": 0.02},
            "input_cache_miss": {"peak": 2.0, "off_peak": 1.0},
            "output": {"peak": 8.0, "off_peak": 4.0},
        }
    },
}

#: 展示用的小数位；内部累加用 6 位，避免大量小额调用被四舍五入吃掉
_DECIMALS = 3


# ---------------------------------------------------------------- 时段 ----

def _parse_hhmm(text: str) -> int:
    """`"08:30"` → 510（分钟）。格式不对直接报错，不做猜测。"""
    parts = str(text).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"时间应写成 HH:MM，收到 {text!r}")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(f"时间应写成 HH:MM，收到 {text!r}")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间越界：{text!r}")
    return hour * 60 + minute


def parse_window(spec: str) -> Tuple[int, int]:
    """`"08:30-00:30"` → (510, 30)。起止相等表示全天。"""
    text = str(spec).strip()
    if "-" not in text:
        raise ValueError(f"时段应写成 HH:MM-HH:MM，收到 {spec!r}")
    start_text, end_text = text.split("-", 1)
    return _parse_hhmm(start_text), _parse_hhmm(end_text)


def _window_contains(start: int, end: int, minute: int) -> bool:
    """左闭右开；`start == end` 视为全天；`start > end` 表示跨零点。"""
    if start == end:
        return True
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _zone(name: Optional[str]):
    if not name:
        return _dt.datetime.now().astimezone().tzinfo
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(str(name))
    except Exception:
        # Windows 上没有 tzdata 时的兜底：按东八区算，绝不让计费因为时区崩掉
        return _dt.timezone(_dt.timedelta(hours=8))


def tier_at(
    when: Optional[_dt.datetime] = None,
    *,
    windows: Optional[Dict[str, str]] = None,
    timezone: Optional[str] = None,
) -> str:
    """返回 `"peak"` 或 `"off_peak"`。

    `when` 为 naive 时间时按 `timezone` 解释（默认 `pricing.timezone`）；不带时区的
    调用一律按当前本地时间。
    """
    windows = windows if windows is not None else DEFAULT_PRICING["windows"]
    tz = _zone(timezone or DEFAULT_PRICING["timezone"])
    moment = when or _dt.datetime.now(tz)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    else:
        moment = moment.astimezone(tz)
    minute = moment.hour * 60 + moment.minute

    peak_spec = windows.get("peak")
    off_spec = windows.get("off_peak")
    if peak_spec and _window_contains(*parse_window(peak_spec), minute):
        return "peak"
    if off_spec and _window_contains(*parse_window(off_spec), minute):
        return "off_peak"
    # 两个窗口之间有缝隙（或只配了空闲窗口）：按高峰算（宁可高估，不低估）
    return "peak"


# ---------------------------------------------------------------- 价目 ----

def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """把用户配置盖在默认值上：字典逐层合并，标量与列表整体替换。"""
    if not isinstance(base, dict):
        base = {}
    if not isinstance(override, dict):
        return dict(base)
    merged = {key: value for key, value in base.items()}
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def merge_pricing(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """默认价目表 + 用户覆盖，得到完整价目。"""
    return _deep_merge(DEFAULT_PRICING, raw or {})


def load_pricing() -> Dict[str, Any]:
    """从 config.yaml 读 `pricing` 段；读不到时用默认价目（只警告，不中断）。"""
    try:
        from core.config_utils import load_key_or

        raw = load_key_or("pricing", {}) or {}
    except Exception:
        raw = {}
    return merge_pricing(raw)


def _models(pricing: Dict[str, Any]) -> Dict[str, Any]:
    models = pricing.get("models")
    if not isinstance(models, dict) or not models:
        raise ValueError("pricing.models 为空：至少要有 deepseek-chat 一项")
    return models


def resolve_model(pricing: Dict[str, Any], model: Optional[str]) -> str:
    """把调用方给的模型名解析成价目表里的键。

    规则：精确匹配 → 唯一模型直接用 → 同前缀（如 `deepseek-chat-0324`）→ 报错。
    """
    models = _models(pricing)
    if model and model in models:
        return model
    if len(models) == 1:
        return next(iter(models))
    if model:
        for key in models:
            if str(model).startswith(key):
                return key
    raise KeyError(
        f"价目表里没有模型 {model!r}，已配置：{sorted(models)}。"
        f"请在 config.yaml 的 pricing.models 下补一项。"
    )


def prices_of(pricing: Dict[str, Any], model: Optional[str]) -> Dict[str, Dict[str, float]]:
    """返回 `{kind: {tier: 单价}}`，缺项按 0 处理并保持结构完整。"""
    entry = _models(pricing)[resolve_model(pricing, model)]
    result: Dict[str, Dict[str, float]] = {}
    for kind in KINDS:
        tiers = entry.get(kind) or {}
        result[kind] = {
            tier: float(tiers.get(tier, 0.0) or 0.0) for tier in TIERS
        }
    return result


def cost(
    cache_hit: int = 0,
    cache_miss: int = 0,
    output: int = 0,
    *,
    model: Optional[str] = None,
    at: Optional[_dt.datetime] = None,
    tier: Optional[str] = None,
    pricing: Optional[Dict[str, Any]] = None,
    stage: str = "",
) -> Dict[str, Any]:
    """算一次调用的钱。返回可直接写台账的字典。

    `tier` 显式给出时不再按时钟判断（用于回放历史台账或测试）。
    """
    pricing = pricing or load_pricing()
    model_key = resolve_model(pricing, model)
    prices = prices_of(pricing, model_key)
    tier = tier or tier_at(at, windows=pricing.get("windows"), timezone=pricing.get("timezone"))
    if tier not in TIERS:
        raise ValueError(f"tier 只能是 {TIERS}，收到 {tier!r}")

    tokens = {
        "input_cache_hit": int(cache_hit or 0),
        "input_cache_miss": int(cache_miss or 0),
        "output": int(output or 0),
    }
    amount = 0.0
    breakdown: Dict[str, float] = {}
    for kind in KINDS:
        unit = prices[kind][tier]
        subtotal = tokens[kind] / 1_000_000 * unit
        breakdown[kind] = subtotal
        amount += subtotal

    return {
        "stage": stage,
        "model": model_key,
        "tier": tier,
        "at": (at or _dt.datetime.now(_zone(pricing.get("timezone")))).isoformat(timespec="seconds"),
        "tokens": tokens,
        "unit_prices": {kind: prices[kind][tier] for kind in KINDS},
        "breakdown": breakdown,
        "currency": pricing.get("currency", "CNY"),
        "amount": round(amount, 6),
    }


# ---------------------------------------------------------------- 台账 ----

def _width(text: str) -> int:
    """展示宽度：中日韩全角算 2，其余 1（报表对齐用）。"""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: Any, width: int, *, align: str = "left") -> str:
    text = str(text)
    gap = max(0, width - _width(text))
    return text + " " * gap if align == "left" else " " * gap + text


def _money(value: float) -> str:
    return f"{value:.{_DECIMALS}f}"


def _tokens_text(tokens: Dict[str, int]) -> str:
    return f"{tokens['input_cache_miss']:,} / {tokens['input_cache_hit']:,} / {tokens['output']:,}"


@dataclass
class Ledger:
    """一个视频的调用台账：逐次记录，按阶段汇总。"""

    pricing: Dict[str, Any] = field(default_factory=load_pricing)
    video: str = ""
    entries: List[Dict[str, Any]] = field(default_factory=list)

    # -- 记账 --
    def add(
        self,
        stage: str,
        *,
        cache_hit: int = 0,
        cache_miss: int = 0,
        output: int = 0,
        model: Optional[str] = None,
        at: Optional[_dt.datetime] = None,
        tier: Optional[str] = None,
    ) -> Dict[str, Any]:
        entry = cost(
            cache_hit=cache_hit,
            cache_miss=cache_miss,
            output=output,
            model=model,
            at=at,
            tier=tier,
            pricing=self.pricing,
            stage=stage,
        )
        self.entries.append(entry)
        return entry

    # -- 汇总 --
    @property
    def amount(self) -> float:
        return round(sum(entry["amount"] for entry in self.entries), 6)

    def tokens(self) -> Dict[str, int]:
        totals = {kind: 0 for kind in KINDS}
        for entry in self.entries:
            for kind in KINDS:
                totals[kind] += entry["tokens"][kind]
        return totals

    def tier_counts(self) -> Dict[str, int]:
        counts = {tier: 0 for tier in TIERS}
        for entry in self.entries:
            counts[entry["tier"]] = counts.get(entry["tier"], 0) + 1
        return counts

    def cache_hit_rate(self) -> float:
        totals = self.tokens()
        cached = totals["input_cache_hit"]
        total_input = cached + totals["input_cache_miss"]
        return (cached / total_input) if total_input else 0.0

    def by_stage(self) -> List[Dict[str, Any]]:
        order: List[str] = []
        groups: Dict[str, Dict[str, Any]] = {}
        for entry in self.entries:
            stage = entry["stage"] or "(未标注)"
            if stage not in groups:
                groups[stage] = {
                    "stage": stage,
                    "calls": 0,
                    "tokens": {kind: 0 for kind in KINDS},
                    "amount": 0.0,
                }
                order.append(stage)
            group = groups[stage]
            group["calls"] += 1
            for kind in KINDS:
                group["tokens"][kind] += entry["tokens"][kind]
            group["amount"] = round(group["amount"] + entry["amount"], 6)
        return [groups[stage] for stage in order]

    def summary(self) -> Dict[str, Any]:
        totals = self.tokens()
        return {
            "video": self.video,
            "currency": self.pricing.get("currency", "CNY"),
            "calls": len(self.entries),
            "tokens": totals,
            "cache_hit_rate": round(self.cache_hit_rate(), 6),
            "tiers": self.tier_counts(),
            "amount": self.amount,
            "by_stage": self.by_stage(),
        }

    # -- 落盘 --
    def to_json(self, indent: int = 2) -> str:
        return json.dumps(
            {"summary": self.summary(), "entries": self.entries},
            ensure_ascii=False,
            indent=indent,
        )

    def save(self, path: str) -> None:
        import os

        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.to_json())

    # -- 人读报表 --
    def report(self, *, video: str = "", duration: str = "", local: str = "") -> str:
        summary = self.summary()
        title = video or self.video or "(未命名视频)"
        lines = [f"视频：{title}" + (f"   {duration}" if duration else "")]
        header = (
            _pad("阶段", 14)
            + _pad("调用", 6, align="right")
            + "  "
            + _pad("输入(未命中/命中)", 22, align="right")
            + "  "
            + _pad("输出", 10, align="right")
            + "  "
            + _pad("金额", 10, align="right")
        )
        lines.append(header)
        for group in summary["by_stage"]:
            lines.append(
                _pad(group["stage"], 14)
                + _pad(group["calls"], 6, align="right")
                + "  "
                + _pad(_tokens_text(group["tokens"]), 22, align="right")
                + "  "
                + _pad(f"{group['tokens']['output']:,}", 10, align="right")
                + "  "
                + _pad(_money(group["amount"]), 10, align="right")
            )
        totals = summary["tokens"]
        lines.append("")
        lines.append(
            f"合计：{summary['calls']} 次调用，"
            f"输入 {totals['input_cache_miss']:,}（未命中）/ {totals['input_cache_hit']:,}（命中），"
            f"输出 {totals['output']:,}，"
            f"缓存命中率 {summary['cache_hit_rate'] * 100:.1f}%，"
            f"峰/谷 {summary['tiers']['peak']}/{summary['tiers']['off_peak']}"
        )
        lines.append(f"总费用：{_money(summary['amount'])} {summary['currency']}")
        if local:
            lines.append(f"本地计算：{local}（0 元）")
        return "\n".join(lines)
