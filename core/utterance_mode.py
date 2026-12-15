"""整段（开口到闭口）翻译模式。

设计见 devdocs/05-guides/11-utterance-translation-design.md。

v4.3.16 起：utterance 只作为“上下文容器”，翻译与时间轴都按 **ASR 句子** 锚定：

    ASR segments → utterance
      → 拆成句子单元（每个单元带真实 word 级 start/end）
      → 按 ≤1200 字 / ≤12 句分批，整段上下文翻译；返回与句子一一对应的 JSON 数组
      → 单次请求失败（含输出被 max_tokens 截断）时二分回退，绝不让半截译文通过
      → 每条字幕的时间取所在句子的首尾词时间；句子内再按译文宽度切行

这样保留“整段上下文翻译”的优点，同时避免旧实现的两个问题：
* 按译文宽度把 2–3 分钟整段摊开 → 段内越走越偏、到段边界才重置；
* 整段一次翻译被 8192 token 截断后仍被当成成功 → 后半段内容直接丢失。

开关：translation.utterance_mode（模板默认 true；旧配置缺键时按 false 兼容）。关闭时完全不进入本模块。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from rich.console import Console

import easy_util as eu
from core.ask_gpt import ask_gpt
from core.config_utils import get_joiner, get_source_language, load_key, load_key_or
from core.subtitle_limits import measure, resolve_limits
from core.workers import api_workers

console = Console()

ASR_SEGMENTS_FILE = "output/log/asr_segments.json"
UTTERANCES_FILE = "output/log/utterances.json"
UTTERANCE_TRANSLATIONS_FILE = "output/log/utterance_translations.json"
SUBTITLE_TABLE_FILE = "output/log/translation_results_for_subtitles.xlsx"
CLEANED_CHUNKS_FILE = "output/log/cleaned_chunks.xlsx"

#: 单次翻译请求的源码上限（字符）与句子数上限：控制输出规模，避免 8192 token 截断
CALL_MAX_CHARS = 1200
CALL_MAX_UNITS = 12
#: 单个“句子”的源码上限；超长句（ASR 可能缺标点）在逗号/空格处再切
SENTENCE_MAX_CHARS = 240


# ---------------------------------------------------------------- helpers

def _fmt_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{int(s):02d},{int((s - int(s)) * 1000):03d}"


def _width(text: str) -> float:
    return measure(text, "width")


def _normalized(text: str) -> str:
    return re.sub(r"[^\w]", "", str(text))


def _fold(text: str) -> str:
    """归一化到“只留字母/数字/CJK”的小写串，用于 text ↔ word 的字符位置映射。"""
    return _normalized(text).lower()


def _check_cancel() -> None:
    eu.check_cancel()


# ---------------------------------------------------------------- U1

def _segments_from_cleaned_chunks() -> List[Dict[str, Any]]:
    """ASR 没留下 segment 时，按词间停顿退回分组；仅作兜底。"""
    df = pd.read_excel(CLEANED_CHUNKS_FILE)
    try:
        joiner = get_joiner(get_source_language())
    except Exception:
        joiner = ""

    utterances: List[Dict[str, Any]] = []
    words: List[Dict[str, Any]] = []
    for _, row in df.iterrows():
        text = str(row.get("text", "")).strip().strip('"').strip()
        if not text:
            continue
        words.append({"word": text, "start": float(row["start"]), "end": float(row["end"])})
    current: List[Dict[str, Any]] = []
    for word in words:
        if current and float(word["start"]) - float(current[-1]["end"]) >= 0.8:
            utterances.append(_utterance_from_words(len(utterances), current, joiner))
            current = []
        current.append(word)
    if current:
        utterances.append(_utterance_from_words(len(utterances), current, joiner))
    return utterances


def _utterance_from_words(index: int, words: List[Dict[str, Any]], joiner: str) -> Dict[str, Any]:
    text = joiner.join(str(word["word"]) for word in words).strip()
    return {
        "id": index,
        "text": text,
        "start": float(words[0]["start"]),
        "end": float(words[-1]["end"]),
        "words": words,
        "fallback": True,
    }


def load_utterances() -> List[Dict[str, Any]]:
    """优先用 ASR segment；一个 segment 就是一个 utterance，不另设静音阈值。

    utterance 只当作“上下文容器”；实际翻译/时间轴以句子单元为单位（见 _utterance_units）。
    """
    path = Path(ASR_SEGMENTS_FILE)
    utterances: List[Dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            segments = raw.get("segments", raw) if isinstance(raw, dict) else raw
            for segment in segments or []:
                text = str(segment.get("text", "")).strip()
                if not text:
                    continue
                start = float(segment.get("start", 0.0))
                end = float(segment.get("end", start))
                utterances.append({
                    "id": len(utterances),
                    "text": text,
                    "start": start,
                    "end": max(end, start + 0.01),
                    # 没有词级时间时保持为空：句子单元会按字符比例退化成段内近似时间
                    "words": segment.get("words") or [],
                    "forced_split": bool(segment.get("forced_split")),
                })
        except Exception as error:  # noqa: BLE001
            console.print(f"[yellow]⚠️ 读取 ASR segments 失败，回退按停顿分组：{error}[/yellow]")
    if not utterances:
        console.print("[yellow]⚠️ 没有 ASR segment，按词间停顿分组（兜底）[/yellow]")
        utterances = _segments_from_cleaned_chunks()
    Path(UTTERANCES_FILE).parent.mkdir(parents=True, exist_ok=True)
    Path(UTTERANCES_FILE).write_text(
        json.dumps({"utterances": utterances}, ensure_ascii=False, default=str, indent=2),
        encoding="utf-8",
    )
    return utterances


# ---------------------------------------------------------------- U2

def prepare_utterances() -> None:
    """U1：分组并写 sentence_splitbymeaning.txt，供术语提取使用。"""
    utterances = load_utterances()
    text = "\n".join(str(item["text"]).strip() for item in utterances if str(item["text"]).strip())
    Path("output/log/sentence_splitbymeaning.txt").write_text(text, encoding="utf-8")
    console.print(f"[green]✅ 整段分组完成：{len(utterances)} 个 utterance[/green]")


def _terminology_hint() -> str:
    path = Path("output/log/terminology.json")
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    topic = str(data.get("topic", "") or "").strip()
    terms = data.get("terms") or []
    lines = []
    if topic:
        lines.append(f"Topic: {topic}")
    for term in terms[:50]:
        src = str(term.get("src", "")).strip()
        tgt = str(term.get("tgt", "")).strip()
        if src and tgt:
            note = str(term.get("note", "")).strip()
            lines.append(f"- {src} => {tgt}" + (f" ({note})" if note else ""))
    return "\n".join(lines)


_SENTENCE_ENDS = ".!?。！？"
_SENTENCE_CLOSERS = "”’」』）)]】\"'"
_CLAUSE_BREAKS = "，,、；;：:"


def _sentence_spans(text: str) -> List[Tuple[int, int]]:
    """按句末标点切出句子字符区间；CJK 标点后不加空格也算一句。"""
    spans: List[Tuple[int, int]] = []
    start = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in _SENTENCE_ENDS:
            end = index + 1
            while end < length and text[end] in _SENTENCE_CLOSERS:
                end += 1
            is_decimal = (char == "." and index > 0 and index + 1 < length
                          and text[index - 1].isdigit() and text[index + 1].isdigit())
            # 拉丁句号要求后面是空白/结尾；中日韩句号（。！？）没有空格也要切
            if not is_decimal and (char in "。！？" or end >= length
                                   or text[end].isspace()):
                spans.append((start, end))
                start = index = end
                continue
        index += 1
    if start < length:
        spans.append((start, length))
    return spans


def _split_long_span(text: str, start: int, end: int,
                     max_chars: int) -> List[Tuple[int, int]]:
    """把超长句子在逗号/空格处切短；保证每段 ≤ max_chars（单词不会被拦腰截断）。"""
    if end - start <= max_chars:
        return [(start, end)]
    low = start + max_chars // 2
    high = min(end, start + max_chars)
    cut: Optional[int] = None
    for position in range(high, low, -1):
        if text[position - 1] in _CLAUSE_BREAKS:
            cut = position
            break
    if cut is None:
        for position in range(high, low, -1):
            if text[position - 1].isspace():
                cut = position
                break
    if cut is None or cut <= start:
        cut = high
    return (_split_long_span(text, start, cut, max_chars)
            + _split_long_span(text, cut, end, max_chars))


def _word_owner(words: List[Dict[str, Any]]) -> List[int]:
    """归一化字符位置 → 词下标；长度与整段归一化文本一致时映射才有效。"""
    owners: List[int] = []
    for index, word in enumerate(words):
        owners.extend([index] * len(_fold(str(word.get("word", "")))))
    return owners


def _unit_from_span(text: str, words: List[Dict[str, Any]], owners: List[int],
                    start: int, end: int, utterance: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start >= end:
        return None
    unit_text = text[start:end]
    u_start = float(utterance.get("start", 0.0))
    u_end = float(utterance.get("end", u_start + 0.01))
    word_start = word_end = 0
    use_words = bool(words and owners) and abs(len(owners) - len(_fold(text))) <= max(
        3, int(len(_fold(text)) * 0.02))
    if use_words:
        norm_start = len(_fold(text[:start]))
        norm_end = len(_fold(text[:end]))
        word_start = owners[min(norm_start, len(owners) - 1)]
        word_end = owners[max(0, min(norm_end - 1, len(owners) - 1))]
        start_time = float(words[word_start].get("start", u_start))
        end_time = float(words[word_end].get("end", u_end))
    else:
        span = max(1, len(text))
        start_time = u_start + (u_end - u_start) * start / span
        end_time = u_start + (u_end - u_start) * end / span
    start_time = max(u_start, min(u_end - 0.01, start_time))
    end_time = max(start_time + 0.01, min(u_end, end_time))
    return {
        "text": unit_text,
        "char_start": start,
        "char_end": end,
        "word_start": word_start,
        "word_end": word_end,
        "start": start_time,
        "end": end_time,
    }


def _retime_units_by_width(units: List[Dict[str, Any]], start: float, end: float) -> None:
    """词时间不可信时，按文本长度把整段时长重新分配给各句（单调、不重叠）。

    对齐器在“复读/超长文本”上会给大量词同一个时间戳，句子单元就会全部落在几毫秒里
    （旧行为是每个单元强行 +0.01s，于是字幕出现 3–20ms 的时长，配音随之整体后移）。
    这种情况按字符数比例铺满整段时间轴，至少保证每条字幕可读、顺序正确。
    """
    span = max(0.05, float(end) - float(start))
    weights = [max(1, len(str(unit.get("text") or ""))) for unit in units]
    total = float(sum(weights)) or 1.0
    elapsed = 0.0
    for unit, weight in zip(units, weights):
        unit["start"] = round(float(start) + span * elapsed / total, 3)
        elapsed += weight
        unit["end"] = round(float(start) + span * elapsed / total, 3)
    if units and units[-1]["end"] <= units[-1]["start"]:
        units[-1]["end"] = round(units[-1]["start"] + 0.01, 3)


def _utterance_units(utterance: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把一个 ASR 段拆成带真实词级时间的句子单元。"""
    text = str(utterance.get("text") or "")
    words = list(utterance.get("words") or [])
    owners = _word_owner(words) if words else []
    units: List[Dict[str, Any]] = []
    for span_start, span_end in _sentence_spans(text):
        for start, end in _split_long_span(text, span_start, span_end, SENTENCE_MAX_CHARS):
            unit = _unit_from_span(text, words, owners, start, end, utterance)
            if unit:
                units.append(unit)
    # 防御：句子边界来自词时间，正常情况下单调；重叠时向后顺延
    for previous, current in zip(units, units[1:]):
        if current["start"] < previous["end"]:
            current["start"] = previous["end"]
        if current["end"] <= current["start"]:
            current["end"] = current["start"] + 0.01
    # 词时间整体失效（大量句子被压到 10ms）：按文本长度重新分配整段时长。
    collapsed = sum(1 for unit in units if unit["end"] - unit["start"] <= 0.05)
    if len(units) >= 3 and collapsed >= max(2, int(len(units) * 0.3)):
        console.print(
            f"[yellow]⚠️ utterance {utterance.get('id')} 的词时间异常"
            f"（{collapsed}/{len(units)} 句 ≤50ms），按文本长度重新分配时长[/yellow]")
        _retime_units_by_width(units, float(utterance.get("start", 0.0)),
                               float(utterance.get("end", 0.0)))
    return units


def _legacy_units(utterance: Dict[str, Any]) -> List[Dict[str, Any]]:
    """兼容旧版 utterance_translations.json（只有整段 translation，没有 units）。"""
    text = str(utterance.get("text") or "")
    return [{
        "text": text,
        "char_start": 0,
        "char_end": len(text),
        "word_start": 0,
        "word_end": max(0, len(utterance.get("words") or []) - 1),
        "start": float(utterance.get("start", 0.0)),
        "end": float(utterance.get("end", 0.0)),
        "translation": str(utterance.get("translation") or ""),
    }]


def _group_units(units: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """按字符数/句子数分批，避免一次请求输出过大。"""
    groups: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    chars = 0
    for unit in units:
        size = len(unit["text"])
        if current and (chars + size > CALL_MAX_CHARS or len(current) >= CALL_MAX_UNITS):
            groups.append(current)
            current, chars = [], 0
        current.append(unit)
        chars += size
    if current:
        groups.append(current)
    return groups


def _translate_batch(units: List[Dict[str, Any]], previous: Optional[Dict[str, str]],
                     target_language: str, terminology: str) -> List[str]:
    """一次请求翻译一批句子，返回与 units 一一对应的译文。"""
    numbered = "\n".join(f"{index + 1}. {unit['text']}" for index, unit in enumerate(units))
    context = ""
    if previous:
        context = (
            "\n### Previous context (already translated, do NOT translate again)\n"
            f"Source: {previous['source']}\n"
            f"Translation: {previous['translation']}\n"
        )
    prompt = f"""### Role
You are a professional {target_language} subtitle translator and editor.

### Task
Translate each numbered source sentence into natural spoken {target_language}.
Return exactly one translated string per numbered sentence, in the same order.

### Rules
1. Translate every sentence completely: keep all information, terminology and tone.
   Do not omit, summarize, merge, split, reorder or add sentences.
2. Each item must be self-contained spoken {target_language} that reads naturally on screen.
3. Use the terminology consistently; the sentences are consecutive, keep the flow of pronouns
   and terminology consistent across items.
4. Output ONLY JSON in this exact shape, no explanation and no markdown:
{{"translations": ["first sentence", "second sentence", "..."]}}

### Terminology
{terminology or "(none)"}
{context}
### Source
{numbered}
""".strip()

    def valid(data):
        lines = data.get("translations") if isinstance(data, dict) else None
        if not isinstance(lines, list) or len(lines) != len(units):
            return {"status": "error",
                    "message": f"translations must contain exactly {len(units)} strings"}
        for line in lines:
            if not isinstance(line, str) or not line.strip():
                return {"status": "error", "message": "empty translation"}
            if "\n" in line.strip():
                return {"status": "error", "message": "translation must be a single line"}
        return {"status": "success", "message": "ok"}

    data = ask_gpt(prompt, response_json=True, valid_def=valid,
                   log_title="utterance_translate")
    return [str(line).strip() for line in data["translations"]]


def _translate_plain(unit: Dict[str, Any], previous: Optional[Dict[str, str]],
                     target_language: str, terminology: str) -> str:
    """单句兜底：不要求 JSON，纯译文输出。"""
    context = ""
    if previous:
        context = (
            "\n### Previous context (already translated)\n"
            f"Source: {previous['source']}\n"
            f"Translation: {previous['translation']}\n"
        )
    prompt = f"""### Role
You are a professional {target_language} subtitle translator.

### Task
Translate the source sentence below completely into natural spoken {target_language}.
Keep every detail; do not omit, explain or add anything. Output ONLY the translation.

### Terminology
{terminology or "(none)"}
{context}
### Source
{unit['text']}
""".strip()
    raw = ask_gpt(prompt, response_json=False, log_title="utterance_translate")
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", text).strip()
    if not text:
        raise ValueError("单句翻译为空")
    return text


def _translate_group(group: List[Dict[str, Any]], previous: Optional[Dict[str, str]],
                     target_language: str, terminology: str) -> List[str]:
    """翻译一组句子；任何失败都二分回退，保证不丢内容。"""
    _check_cancel()
    try:
        return _translate_batch(group, previous, target_language, terminology)
    except Exception as error:  # noqa: BLE001
        from core.task_runner import InsufficientBalanceError, StopTask

        if isinstance(error, (StopTask, InsufficientBalanceError)):
            raise  # 停止或余额不足：不要当失败去拆批重试
        if len(group) == 1:
            console.print(f"[yellow]⚠️ 单句 JSON 翻译失败，改纯文本：{error}[/yellow]")
            return [_translate_plain(group[0], previous, target_language, terminology)]
        middle = len(group) // 2
        console.print(f"[yellow]⚠️ 一批 {len(group)} 句翻译失败，拆成 "
                      f"{middle}+{len(group) - middle} 句重试：{error}[/yellow]")
        left = _translate_group(group[:middle], previous, target_language, terminology)
        right_previous = {"source": group[middle - 1]["text"], "translation": left[-1]}
        right = _translate_group(group[middle:], right_previous, target_language, terminology)
        return left + right


def _translate_units(units: List[Dict[str, Any]], previous: Optional[Dict[str, str]],
                     target_language: str, terminology: str) -> List[str]:
    translations: List[str] = []
    context = previous
    for group in _group_units(units):
        parts = _translate_group(group, context, target_language, terminology)
        translations.extend(parts)
        context = {"source": group[-1]["text"], "translation": parts[-1]}
    return translations


def _translate_one(utterance: Dict[str, Any], target_language: str,
                   terminology: str) -> Dict[str, Any]:
    units = _utterance_units(utterance)
    if not units:
        raise ValueError(f"utterance {utterance.get('id')} 没有可用句子")
    translations = _translate_units(units, None, target_language, terminology)
    for unit, text in zip(units, translations):
        unit["translation"] = text
    result = dict(utterance)
    result["units"] = units
    result["translation"] = "".join(translations)
    result["fallback"] = False
    return result


def translate_utterances() -> None:
    path = Path(UTTERANCES_FILE)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        utterances = data.get("utterances", data)
    else:
        utterances = load_utterances()
    if not utterances:
        raise ValueError("没有可翻译的 ASR segment")
    target_language = load_key("target_language")
    terminology = _terminology_hint()
    console.print(f"[cyan]🌐 整段翻译模式：{len(utterances)} 个 utterance，"
                  f"按句子锚定翻译（每批 ≤{CALL_MAX_CHARS} 字 / ≤{CALL_MAX_UNITS} 句）[/cyan]")
    results: List[Optional[Dict[str, Any]]] = [None] * len(utterances)
    with concurrent.futures.ThreadPoolExecutor(max_workers=api_workers()) as executor:
        futures = {
            executor.submit(_translate_one, utterance, target_language, terminology): index
            for index, utterance in enumerate(utterances)
        }
        try:
            for future in concurrent.futures.as_completed(futures):
                _check_cancel()
                results[futures[future]] = future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    Path(UTTERANCE_TRANSLATIONS_FILE).write_text(
        json.dumps({"schema": 2, "utterances": results}, ensure_ascii=False,
                   default=str, indent=2),
        encoding="utf-8",
    )
    console.print(f"[green]✅ 整段翻译完成：{len(results)} 段[/green]")


# ---------------------------------------------------------------- U3

_CLOSERS = "”’」』）)]】"


def _sentence_units(text: str) -> List[str]:
    units, buf = [], ""
    for char in text:
        buf += char
        if char in _SENTENCE_ENDS:
            units.append(buf)
            buf = ""
    if buf:
        units.append(buf)
    for i in range(1, len(units)):
        while units[i] and units[i][0] in _CLOSERS:
            units[i - 1] += units[i][0]
            units[i] = units[i][1:]
    return [unit.strip() for unit in units if unit.strip()]


def _split_long_line(text: str, limit: float) -> List[str]:
    parts = []
    remaining = text
    while _width(remaining) > limit:
        cut = None
        best = None
        for i, char in enumerate(remaining[:-1], 1):
            if char not in _CLAUSE_BREAKS + "。！？!?":
                continue
            score = abs(_width(remaining[:i]) - limit / 2)
            if best is None or score < best:
                cut, best = i, score
        if not cut:
            cut = max(1, len(remaining) // 2)
        parts.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return [part for part in parts if part]


def _deterministic_lines(text: str, limit: float) -> List[str]:
    units = _sentence_units(text)
    lines, current = [], ""
    for unit in units:
        if _width(unit) > limit:
            if current:
                lines.append(current)
                current = ""
            lines.extend(_split_long_line(unit, limit))
        elif not current or _width(current + unit) <= limit:
            current += unit
        else:
            lines.append(current)
            current = unit
    if current:
        lines.append(current)
    return [line for line in lines if line.strip()]


# ---------------------------------------------------------------- U4

def _build_rows(utterances: List[Dict[str, Any]], limits) -> List[Dict[str, Any]]:
    """把“句子单元 + 译文”展开成字幕行；时间取句子首尾词时间，行内按宽度切。"""
    rows: List[Dict[str, Any]] = []
    for utterance in utterances:
        units = utterance.get("units") or _legacy_units(utterance)
        for unit in units:
            translation = str(unit.get("translation") or "").strip()
            if not translation:
                continue
            source = str(unit.get("text") or "").strip()
            lines = _deterministic_lines(translation, limits.tr_limit)
            if not lines:
                continue
            widths = [_width(line) for line in lines]
            total = max(sum(widths), 1.0)
            unit_start = float(unit.get("start", 0.0))
            unit_end = max(unit_start + 0.01, float(unit.get("end", unit_start + 0.01)))
            source_cut = 0
            used = 0.0
            for index, (line, width) in enumerate(zip(lines, widths)):
                used += width
                ratio_end = used / total
                ratio_start = (used - width) / total
                if index == len(lines) - 1:
                    raw_cut = len(source)
                else:
                    raw_cut = int(round(len(source) * ratio_end))
                    # 英文行按空格吸附，避免 bilingual 的 Source 从半个单词开始
                    space = source.rfind(" ", max(source_cut, raw_cut - 12),
                                         min(len(source), raw_cut + 1))
                    if space > source_cut:
                        raw_cut = space
                cut = max(source_cut, min(len(source), raw_cut))
                source_part = source[source_cut:cut].strip()
                source_cut = cut
                if not source_part and source:
                    source_part = source[max(0, min(len(source) - 1, source_cut - 1))]
                rows.append({
                    "Source": source_part,
                    "Translation": line,
                    "start": unit_start + (unit_end - unit_start) * ratio_start,
                    "end": unit_start + (unit_end - unit_start) * ratio_end,
                })
    # 单调 + 非零时长
    for index in range(1, len(rows)):
        if rows[index]["start"] < rows[index - 1]["end"]:
            rows[index]["start"] = rows[index - 1]["end"]
        if rows[index]["end"] <= rows[index]["start"]:
            rows[index]["end"] = rows[index]["start"] + 0.01
    return rows


# ---------------------------------------------------------------- U5

def _write_srt(rows: List[Dict[str, Any]]) -> None:
    from core import subtitle_split

    configs = [
        ("src.srt", ["Source"]),
        ("trans.srt", ["Translation"]),
        ("src_trans.srt", ["Source", "Translation"]),
        ("trans_src.srt", ["Translation", "Source"]),
    ]
    display = []
    for row in rows:
        item = dict(row)
        for key in ("Source", "Translation"):
            item[key] = subtitle_split.strip_terminal_punctuation(str(item[key]))
        display.append(item)
    os.makedirs("output", exist_ok=True)
    for filename, columns in configs:
        blocks = []
        for i, row in enumerate(display, 1):
            timestamp = f"{_fmt_time(row['start'])} --> {_fmt_time(row['end'])}"
            lines = [str(row[column]).strip() for column in columns]
            blocks.append(f"{i}\n{timestamp}\n" + "\n".join(lines))
        Path("output", filename).write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def _apply_polish(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not bool(load_key_or("subtitle.polish_translation", False)):
        return rows
    try:
        from core import step5_2_polish_subs as polish

        polish.polish_subs_main()
        path = Path("output/log/translation_results_polished.xlsx")
        if not path.is_file():
            return rows
        df = pd.read_excel(path)
        if len(df) != len(rows):
            console.print("[yellow]⚠️ 润色结果行数不一致，保留未润色字幕[/yellow]")
            return rows
        for row, text in zip(rows, df["Translation"].tolist()):
            row["Translation"] = str(text)
    except Exception as error:  # noqa: BLE001
        console.print(f"[yellow]⚠️ 整段模式润色失败，保留未润色字幕：{error}[/yellow]")
    return rows


def _join_fragment(left: str, right: str) -> str:
    left, right = str(left), str(right)
    if not left:
        return right
    if not right:
        return left
    if left[-1].isascii() and right[0].isascii():
        return left + " " + right
    return left + right


def _merge_short_cues(rows: List[Dict[str, Any]], limits) -> List[Dict[str, Any]]:
    """把读不完的极短字幕并入相邻条；以译文宽度为准，原文只跟着走。"""
    try:
        min_duration = float(load_key_or("subtitle.short_cue_min_duration", 0.8))
        max_gap = float(load_key_or("subtitle.merge_max_gap", 0.35))
    except Exception:
        min_duration, max_gap = 0.8, 0.35
    out: List[Dict[str, Any]] = []
    index = 0
    while index < len(rows):
        row = dict(rows[index])
        duration = float(row["end"]) - float(row["start"])
        if duration >= min_duration or len(rows) == 1:
            out.append(row)
            index += 1
            continue
        nxt = rows[index + 1] if index + 1 < len(rows) else None
        prev = out[-1] if out else None
        merged = False
        for candidate, forward in ((nxt, True), (prev, False)):
            if candidate is None:
                continue
            gap = (float(candidate["start"]) - float(row["end"])) if forward \
                else (float(row["start"]) - float(candidate["end"]))
            if gap > max_gap:
                continue
            combined_translation = _join_fragment(
                row["Translation"], candidate["Translation"]) if forward \
                else _join_fragment(candidate["Translation"], row["Translation"])
            if _width(combined_translation) > limits.tr_limit * 1.15:
                continue
            combined_source = _join_fragment(
                row["Source"], candidate["Source"]) if forward \
                else _join_fragment(candidate["Source"], row["Source"])
            combined = {
                "Source": combined_source,
                "Translation": combined_translation,
                "start": min(float(row["start"]), float(candidate["start"])),
                "end": max(float(row["end"]), float(candidate["end"])),
            }
            if forward:
                rows[index + 1] = combined
            else:
                out[-1] = combined
            merged = True
            break
        if not merged:
            out.append(row)
        index += 1
    return out


def write_subtitles() -> None:
    data = json.loads(Path(UTTERANCE_TRANSLATIONS_FILE).read_text(encoding="utf-8"))
    utterances = data.get("utterances", data)
    limits = resolve_limits()
    rows = _build_rows(utterances, limits)
    before_merge = len(rows)
    rows = _merge_short_cues(rows, limits)
    if len(rows) != before_merge:
        console.print(f"[cyan]🧩 合并极短字幕：{before_merge} → {len(rows)} 条[/cyan]")
    table = pd.DataFrame([
        {"Source": row["Source"], "Translation": row["Translation"],
         "start": row["start"], "end": row["end"],
         "timestamp": f"{_fmt_time(row['start'])} --> {_fmt_time(row['end'])}",
         "duration": round(row["end"] - row["start"], 3)}
        for row in rows
    ])
    table.to_excel(SUBTITLE_TABLE_FILE, index=False)
    rows = _apply_polish(rows)
    _write_srt(rows)
    console.print(f"[green]✅ 整段字幕完成：{len(rows)} 条[/green]")


if __name__ == "__main__":
    import sys

    eu.ensure_utf8_console()
    if len(sys.argv) > 1 and sys.argv[1] == "translate":
        translate_utterances()
    else:
        write_subtitles()
