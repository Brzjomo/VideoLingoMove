"""整段（开口到闭口）翻译模式（实验）。

设计见 devdocs/05-guides/11-utterance-translation-design.md。

流程：
    ASR segments → utterance 分组 → 整段纯文本翻译
    → 语义切行 → 原文比例映射 + 时间分配 → SRT

开关：translation.utterance_mode（默认 false）。关闭时完全不进入本模块。
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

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
    """优先用 ASR segment；一个 segment 就是一个 utterance，不另设静音阈值。"""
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
                words = segment.get("words") or []
                if not words:
                    words = [{"word": char, "start": start, "end": end} for char in text if not char.isspace()]
                utterances.append({
                    "id": len(utterances),
                    "text": text,
                    "start": start,
                    "end": max(end, start + 0.01),
                    "words": words,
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
        note = str(term.get("note", "")).strip()
        if src and tgt:
            lines.append(f"- {src} => {tgt}" + (f" ({note})" if note else ""))
    return "\n".join(lines)


def _translate_one(utterance: Dict[str, Any]) -> Dict[str, Any]:
    _check_cancel()
    source = str(utterance["text"]).strip()
    target_language = load_key("target_language")
    term_hint = _terminology_hint()
    terminology_block = ("\n### Terminology\nUse these translations consistently:\n"
                         f"{term_hint}\n") if term_hint else ""
    prompt = f"""### Role
You are a professional {target_language} subtitle translator and editor.

### Task
Translate the complete source utterance into natural spoken {target_language} subtitles.

### Rules
1. Translate meaning, not Japanese sentence structure. Do not translate particles or
   parentheticals word-by-word.
2. Use short, complete, self-contained sentences. Avoid run-on sentences, repeated nouns
   and dangling parentheses that only make sense with the next line.
3. Keep all information, terminology and tone; do not add or omit anything.
4. Output ONLY the translation text, no explanation, no quotes, no markdown, no line numbers.

### Source
<source>
{source}
</source>
{terminology_block}
""".strip()
    for attempt in range(3):
        raw = ask_gpt(prompt, response_json=False,
                      log_title="utterance_translate", bypass_cache=attempt > 0)
        text = str(raw or "").strip()
        text = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", text).strip()
        if text:
            result = dict(utterance)
            result["translation"] = text
            result["fallback"] = False
            return result
    raise ValueError(f" utterance {utterance['id']} 翻译为空")


def translate_utterances() -> None:
    path = Path(UTTERANCES_FILE)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        utterances = data.get("utterances", data)
    else:
        utterances = load_utterances()
    if not utterances:
        raise ValueError("没有可翻译的 ASR segment")
    console.print(f"[cyan]🌐 整段翻译模式：{len(utterances)} 个 utterance[/cyan]")
    results: List[Optional[Dict[str, Any]]] = [None] * len(utterances)
    with concurrent.futures.ThreadPoolExecutor(max_workers=api_workers()) as executor:
        futures = {executor.submit(_translate_one, utterance): i
                   for i, utterance in enumerate(utterances)}
        try:
            for future in concurrent.futures.as_completed(futures):
                _check_cancel()
                index = futures[future]
                results[index] = future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    Path(UTTERANCE_TRANSLATIONS_FILE).write_text(
        json.dumps({"utterances": results}, ensure_ascii=False, default=str, indent=2),
        encoding="utf-8",
    )
    console.print(f"[green]✅ 整段翻译完成：{len(results)} 段[/green]")


# ---------------------------------------------------------------- U3

_SENTENCE_ENDS = "。！？!?"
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
            if char not in "，,、；;：:。！？!?":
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


def _semantic_split(text: str, limit: float) -> List[str]:
    if _width(text) <= limit and len(_sentence_units(text)) <= 1:
        return [text.strip()]
    prompt = f"""### Role
You split a translated subtitle paragraph into readable subtitle lines.

### Rules
1. Split ONLY at semantic / sentence boundaries; keep every character, do not rewrite.
2. Each line should be at most about {int(limit)} display columns.
3. Prefer: sentence ends, then clauses, then natural phrase boundaries.
4. No empty lines; concatenating lines must reproduce the translation.

### Output JSON
{{"lines": ["first line", "second line", "..."]}}

### Translation
<translation>
{text}
</translation>
""".strip()

    def valid(data):
        lines = data.get("lines") if isinstance(data, dict) else None
        if not isinstance(lines, list) or not lines:
            return {"status": "error", "message": "lines must be a non-empty array"}
        if any(not str(line).strip() for line in lines):
            return {"status": "error", "message": "empty line"}
        if _normalized("".join(str(line) for line in lines)) != _normalized(text):
            return {"status": "error",
                    "message": "lines do not reproduce the translation exactly"}
        return {"status": "success", "message": "ok"}

    try:
        data = ask_gpt(prompt, response_json=True, valid_def=valid,
                       log_title="utterance_semantic_split")
        lines = [str(line).strip() for line in data["lines"]]
    except Exception as error:  # noqa: BLE001
        console.print(f"[yellow]⚠️ 语义切行失败，回退标点/宽度：{error}[/yellow]")
        return _deterministic_lines(text, limit)
    refined = []
    for line in lines:
        if _width(line) <= limit:
            refined.append(line)
        else:
            refined.extend(_split_long_line(line, limit))
    merged: List[str] = []
    for line in refined:
        if (merged and merged[-1].rstrip().endswith(("，", ",", "：", ":", "；", ";"))
                and _width(merged[-1] + line) <= limit):
            merged[-1] += line
        else:
            merged.append(line)
    return [line for line in merged if line]


# ---------------------------------------------------------------- U4

def _word_boundary(words: List[Dict[str, Any]], char_cut: int) -> int:
    """把源文字符切点吸附到最近的词边界；返回切点字符位置。"""
    position = 0
    best = 0
    for word in words:
        position += len(str(word.get("word", "")))
        if abs(position - char_cut) < abs(best - char_cut):
            best = position
    return best


def _word_time(words: List[Dict[str, Any]], ratio: float, end: bool) -> Optional[float]:
    if not words:
        return None
    index = min(len(words) - 1, max(0, int(round(len(words) * ratio)) - (0 if end else 1)))
    word = words[index]
    return float(word.get("end" if end else "start", 0.0))


def _build_rows(utterances: List[Dict[str, Any]], limits) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for utterance in utterances:
        source = str(utterance["text"]).strip()
        translation = str(utterance["translation"]).strip()
        lines = _semantic_split(translation, limits.tr_limit)
        widths = [_width(line) for line in lines]
        total = max(sum(widths), 1.0)
        words = utterance.get("words") or []
        source_cut = 0
        used_width = 0.0
        for i, (line, width) in enumerate(zip(lines, widths)):
            used_width += width
            raw_cut = len(source) if i == len(lines) - 1 else int(round(len(source) * used_width / total))
            snapped = _word_boundary(words, raw_cut) if words else raw_cut
            # 词边界吸附不能把切点卡住；卡住就退回字符比例，保证每行拿到自己的片段
            next_cut = snapped if snapped > source_cut else raw_cut
            next_cut = max(source_cut + 1, min(len(source), next_cut))
            source_part = source[source_cut:next_cut].strip()
            source_cut = next_cut
            if not source_part and source:
                # 绝不把整段原文塞进单行；宁可用相邻一个字
                start = max(0, min(len(source) - 1, source_cut - 1))
                source_part = source[start:start + 1]
            ratio_end = used_width / total
            ratio_start = (used_width - width) / total
            start = float(utterance["start"]) + (float(utterance["end"]) - float(utterance["start"])) * ratio_start
            end = float(utterance["start"]) + (float(utterance["end"]) - float(utterance["start"])) * ratio_end
            t_start = _word_time(words, ratio_start, end=False) if words else None
            t_end = _word_time(words, ratio_end, end=True) if words else None
            if t_start is not None:
                start = max(float(utterance["start"]), min(float(utterance["end"]) - 0.01, t_start))
            if t_end is not None:
                end = max(start + 0.01, min(float(utterance["end"]), t_end))
            rows.append({"Source": source_part, "Translation": line,
                         "start": start, "end": end})
        # 单调 + 首尾覆盖
        for i in range(1, len(rows)):
            if rows[i]["start"] < rows[i - 1]["end"]:
                rows[i]["start"] = rows[i - 1]["end"]
            if rows[i]["end"] <= rows[i]["start"]:
                rows[i]["end"] = rows[i]["start"] + 0.01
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
