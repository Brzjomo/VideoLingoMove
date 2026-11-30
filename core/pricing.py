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
* 时段按 DeepSeek 的规则（北京时间）：**周一至周五 09:00–12:00、14:00–18:00 为高峰；
  其余所有时段（含午休、夜间、周末、法定节假日全天、调休上班的周末）为空闲**。
  空闲价 = 高峰价的一半，价目表里直接写两组数，不在这里做除法；
* 法定节假日清单写在 `pricing.windows.holidays`（支持 `YYYY-MM-DD` 与
  `YYYY-MM-DD..YYYY-MM-DD` 区间），随每年国务院通知更新；
* 每次调用按**实际 usage** 记账：缓存命中 tokens、缓存未命中 tokens、输出 tokens，
  各自乘对应单价；金额保留 6 位小数参与累加，展示时四舍五入到 3 位；
* 一个视频一个 `Ledger`，按阶段（`log_title`）汇总，输出 JSON 台账与可读报表。

单位与口径
----------
* 单价单位：元 / 百万 tokens（与厂商价目表一致）。
* `peak` = 高峰，`off_peak` = 空闲（低谷）。
* 本地计算（ASR / Demucs / spaCy）不产生费用，只在报表里显示耗时。
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 三类 token，与 config.yaml 里的键名一致
KINDS: Tuple[str, str, str] = ("input_cache_hit", "input_cache_miss", "output")
TIERS: Tuple[str, str] = ("peak", "off_peak")

#: 默认价目表 = 用户确认的 DeepSeek 价（元/百万 tokens），空闲价是高峰的一半
DEFAULT_PRICING: Dict[str, Any] = {
    "currency": "CNY",
    "timezone": "Asia/Shanghai",
    "windows": {
        # 高峰：工作日两个时段；其余一律空闲
        "peak": ["09:00-12:00", "14:00-18:00"],
        # 0=周一 … 6=周日
        "weekdays": [0, 1, 2, 3, 4],
        # 2026 年法定节假日（国务院办公厅 国办发明电〔2025〕7号，2025-11-04）
        # 周末本来就空闲，这里列全是为了不依赖"节假日一定落在工作日"的假设
        "holidays": [
            "2026-01-01..2026-01-03",  # 元旦
            "2026-02-15..2026-02-23",  # 春节
            "2026-04-04..2026-04-06",  # 清明
            "2026-05-01..2026-05-05",  # 劳动节
            "2026-06-19..2026-06-21",  # 端午
            "2026-09-25..2026-09-27",  # 中秋
            "2026-10-01..2026-10-07",  # 国庆
        ],
    },
    "models": {
        "deepseek-flash": {
            "input_cache_hit": {"peak": 0.04, "off_peak": 0.02},
            "input_cache_miss": {"peak": 2.0, "off_peak": 1.0},
            "output": {"peak": 8.0, "off_peak": 4.0},
        }
    },
    #: 仅当接口完全不返回缓存字段时才用（DeepSeek 会返回，一般用不到）
    "assumed_cache_hit_rate": 0.0,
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
    """`"09:00-12:00"` → (540, 720)。起止相等表示全天。"""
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


def parse_holiday(spec: str) -> Tuple[_dt.date, _dt.date]:
    """`"2026-10-01"` 或 `"2026-10-01..2026-10-07"` → (起, 止)，两端包含。"""
    text = str(spec).strip()
    if not text:
        raise ValueError("节假日为空字符串")
    if ".." in text:
        start_text, end_text = text.split("..", 1)
    elif "~" in text:
        start_text, end_text = text.split("~", 1)
    else:
        start_text = end_text = text

    def _as_date(value: str) -> _dt.date:
        value = value.strip()
        # 只接受 YYYY-MM-DD：`date.fromisoformat` 还认 "20261001"，配置里不该出现两种写法
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"日期应写成 YYYY-MM-DD，收到 {value!r}")
        try:
            return _dt.date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"日期不存在：{value!r}")

    start = _as_date(start_text)
    end = _as_date(end_text)
    if end < start:
        raise ValueError(f"节假日区间终点早于起点：{spec!r}")
    return start, end


def is_holiday(day: _dt.date, holidays: Optional[Sequence[str]]) -> bool:
    """`day` 是否落在法定节假日清单（区间两端包含）里。"""
    for spec in holidays or ():
        start, end = parse_holiday(spec)
        if start <= day <= end:
            return True
    return False


def peak_intervals(windows: Dict[str, Any]) -> List[Tuple[int, int]]:
    """`windows.peak` 允许写一个字符串或一组字符串，统一解析成分钟区间。"""
    raw = windows.get("peak")
    if raw is None:
        return []
    specs = [raw] if isinstance(raw, str) else list(raw)
    return [parse_window(spec) for spec in specs]


def tier_at(
    when: Optional[_dt.datetime] = None,
    *,
    windows: Optional[Dict[str, Any]] = None,
    timezone: Optional[str] = None,
) -> str:
    """返回 `"peak"` 或 `"off_peak"`（DeepSeek 规则：工作日两个时段算高峰）。

    `when` 为 naive 时间时按 `timezone` 解释（默认 `pricing.timezone`）；
    不传则按当前时间。周末与法定节假日全天一律空闲，**调休上班的周末也算空闲**。
    """
    windows = windows if windows is not None else DEFAULT_PRICING["windows"]
    tz = _zone(timezone or DEFAULT_PRICING["timezone"])
    moment = when or _dt.datetime.now(tz)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    else:
        moment = moment.astimezone(tz)

    weekdays = windows.get("weekdays")
    weekdays = [0, 1, 2, 3, 4] if weekdays is None else [int(day) for day in weekdays]
    if moment.weekday() not in weekdays:
        return "off_peak"
    if is_holiday(moment.date(), windows.get("holidays")):
        return "off_peak"

    intervals = peak_intervals(windows)
    if not intervals:
        raise ValueError(
            "pricing.windows.peak 未配置：至少要有 ['09:00-12:00', '14:00-18:00'] 这样的高峰时段"
        )
    minute = moment.hour * 60 + moment.minute
    for start, end in intervals:
        if _window_contains(start, end, minute):
            return "peak"
    return "off_peak"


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
        raise ValueError("pricing.models 为空：至少要有 deepseek-flash 一项")
    return models


_WARNED_MODELS: set = set()


def resolve_model(pricing: Dict[str, Any], model: Optional[str]) -> str:
    """把调用方给的模型名解析成价目表里的键。

    规则：精确匹配 → 唯一模型直接用 → 同前缀（如 `deepseek-flash-0324`）→ 报错。
    """
    models = _models(pricing)
    if model and model in models:
        return model
    if len(models) == 1:
        only = next(iter(models))
        if model and str(model) != only and str(model) not in _WARNED_MODELS:
            _WARNED_MODELS.add(str(model))
            print(f"[pricing] 价目表里没有模型 {model!r}，暂按 {only!r} 的价格计算；"
                  f"如价格不同，请在 config.yaml 的 pricing.models 下补一项。")
        return only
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
    """未命中 / 命中；输出单独一列，避免重复展示。"""
    return f"{tokens['input_cache_miss']:,} / {tokens['input_cache_hit']:,}"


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


# ------------------------------------------------------------ 运行期单例 ----

#: 每个视频一份台账：`output/log/cost_ledger.json`；人读报表另存 `cost_report.txt`
LEDGER_PATH = "output/log/cost_ledger.json"
REPORT_PATH = "output/log/cost_report.txt"

_ACTIVE_LEDGER: Optional["Ledger"] = None


def start_video(video: str = "", ledger: Optional["Ledger"] = None) -> "Ledger":
    """开始一个新视频的台账（会清空上一个视频的累积）。"""
    global _ACTIVE_LEDGER
    _ACTIVE_LEDGER = ledger if ledger is not None else Ledger(video=video)
    return _ACTIVE_LEDGER


def active_ledger(create: bool = True) -> Optional["Ledger"]:
    """取当前视频的台账；`create=True` 且尚未开始时自动建一个空台账。"""
    global _ACTIVE_LEDGER
    if _ACTIVE_LEDGER is None and create:
        _ACTIVE_LEDGER = Ledger()
    return _ACTIVE_LEDGER


def reset() -> None:
    global _ACTIVE_LEDGER
    _ACTIVE_LEDGER = None


def _field(value, name):
    """兼容 OpenAI SDK 对象与普通 dict 两种 usage 形态。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def extract_usage(usage, *, assumed_cache_hit_rate: float = 0.0) -> Dict[str, int]:
    """从 OpenAI 兼容的 `usage` 里取"缓存命中 / 未命中 / 输出"三类 token。

    优先级：
      1. DeepSeek：`prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`
      2. OpenAI 风格：`prompt_tokens_details.cached_tokens`（命中），其余算未命中
      3. 接口什么都没给：按 `pricing.assumed_cache_hit_rate` 估（默认 0，保守）
    """
    prompt = int(_field(usage, "prompt_tokens") or 0)
    output = int(_field(usage, "completion_tokens") or 0)

    hit = _field(usage, "prompt_cache_hit_tokens")
    miss = _field(usage, "prompt_cache_miss_tokens")
    if hit is None or miss is None:
        details = _field(usage, "prompt_tokens_details")
        cached = _field(details, "cached_tokens")
        if cached is not None:
            hit = int(cached)
            miss = max(0, prompt - int(cached))

    if hit is None or miss is None:
        rate = max(0.0, min(1.0, float(assumed_cache_hit_rate or 0.0)))
        hit = int(round(prompt * rate))
        miss = max(0, prompt - hit)

    return {
        "cache_hit": max(0, int(hit)),
        "cache_miss": max(0, int(miss)),
        "output": max(0, output),
    }


def record_response_usage(stage: str, usage, model: Optional[str] = None,
                          at: Optional[_dt.datetime] = None) -> Optional[Dict[str, Any]]:
    """把一次 API 调用的真实 usage 记进当前台账，并落盘。

    任何异常都吞掉：计价不能影响正常翻译流程。
    """
    try:
        ledger = active_ledger(create=True)
        rate = float(ledger.pricing.get("assumed_cache_hit_rate", 0.0) or 0.0)
        tokens = extract_usage(usage, assumed_cache_hit_rate=rate)
        entry = ledger.add(stage, model=model, at=at, **tokens)
        save_ledger()
        return entry
    except Exception:
        return None


def save_ledger(path: Optional[str] = None) -> None:
    path = path or LEDGER_PATH
    ledger = active_ledger(create=False)
    if ledger is None:
        return
    ledger.video = ledger.video or ""
    ledger.save(path)


def write_report(path: Optional[str] = None, *, video: str = "", duration: str = "",
                 local: str = "") -> str:
    """写人读报表并返回文本；没有调用记录时返回空串。"""
    ledger = active_ledger(create=False)
    if ledger is None or not ledger.entries:
        return ""
    path = path or REPORT_PATH
    text = ledger.report(video=video, duration=duration, local=local)
    import os

    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return text