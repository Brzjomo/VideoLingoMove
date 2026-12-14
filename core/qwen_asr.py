"""Local Qwen3-ASR + Qwen3-ForcedAligner backend (default local ASR).

Dual track, like the WhisperX path: Qwen3-ASR transcribes the raw audio, then
Qwen3-ForcedAligner aligns that text against the vocal track (raw audio when
Demucs is off). The result uses WhisperX's segment/word structure so
process_transcription, the ASR cache and dubbing are unchanged.

Engines:
- mlx: Apple Silicon via mlx-audio (8-bit mlx-community weights).
- transformers: Windows / Linux / other Macs via the official qwen-asr package.
- audiocpp: optional, opt-in. A user-run audio.cpp server (GGUF weights) over HTTP;
  the same windows, probes, checks and word mapping run here.
Heavy libraries are imported lazily so this module imports without them.
"""

import base64
import gc
import importlib.util
import io
import math
import platform
import re
import threading
import time
import unicodedata
import wave
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from rich import print as rprint
from core.config_utils import load_key, load_key_or
from easy_util import check_cancel
from core.speech_edges import trim_speech_windows
from core.subprocess_utils import run_hidden


def _setting(key, default=None):
    """先读 `asr.*`，回退旧的 `whisper.*` 键（本项目 4.0 之前的配置）。"""
    value = load_key_or(f"asr.{key}")
    if value is None:
        value = load_key_or(f"whisper.{key}")
    return default if value is None else value


def except_handler(error_msg, retry=0, delay=1, default_return=None):
    """最小版异常/重试装饰器（移植自上游 core/utils/decorator.py）。

    本项目没有 core.utils 包，且这里只用到 retry=0 的形态。
    """
    import functools
    import time as _time

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(retry + 1):
                try:
                    return func(*args, **kwargs)
                except Exception as error:
                    last_exception = error
                    rprint(f"[red]{error_msg}: {error}, retry: {attempt + 1}/{retry}[/red]")
                    if attempt == retry:
                        if default_return is not None:
                            return default_return
                        raise last_exception
                    _time.sleep(delay * (2 ** attempt))

        return wrapper

    return decorator

SAMPLE_RATE = 16000
# Qwen3-ForcedAligner accepts at most 180 s per call (qwen_asr MAX_FORCE_ALIGN_INPUT_SECONDS).
# ASR uses the same windows so each transcript aligns against exactly its own audio.
WINDOW_SECONDS = 180
# Cut each window at the quietest 100 ms inside its last 30 s.
CUT_SEARCH_SECONDS = 30
MAX_NEW_TOKENS = 2400
# Token budget by clip length, so a looping clip stops early instead of generating a fixed
# maximum. Transcripts: the fastest Chinese/Japanese speech (~8 chars/s, most common
# characters one token, plus punctuation) needs ~6-8 tokens/s, English far less; 13/s is
# 1.6x that, and a 180 s window gets 2372 tokens (the old flat cap was 2048).
TOKENS_PER_SECOND = 13
TOKEN_MARGIN = 32
# Probes only decide the language and give a size reference, so they get a tighter budget:
# 20 s -> 116 tokens (~100-150 CJK chars or ~90 English words). A cut probe only lowers the
# reference used by the checks below, which makes them more lenient, never stricter.
# A looping 20 s probe took 11.1 s at 2048 tokens and 5.7 s at 252 on an M4 (~2.8 s normal).
PROBE_TOKENS_PER_SECOND = 5
PROBE_TOKEN_MARGIN = 16
# Shorter windows are dropped; MLX would otherwise zero-pad anything under its 1 s default.
MIN_WINDOW_SECONDS = 0.1
# On CUDA (transformers), split each logical 180 s window into shorter sub-windows so all
# chunks decode in parallel batches with smaller KV caches and tighter token budgets, then
# merge back into the 180 s logical segments for downstream steps.
SUBWINDOW_SECONDS = 45
SUBWINDOW_SEARCH_SECONDS = 10
SUBWINDOW_RETRY_SECONDS = 25
SUBWINDOW_RETRY_SEARCH_SECONDS = 6
DETECT_LANGUAGE_MAX_TOKENS = 48
MAX_CUDA_GRAPH_ENTRIES = 1
MIN_CUDA_GRAPH_TOKENS = 80
# audio.cpp's Qwen3 forced aligner rejects a clip of about 115 s or more ("token count exceeds
# max_source_positions"), so that engine uses shorter windows for both ASR and alignment.
AUDIOCPP_WINDOW_SECONDS = 90
AUDIOCPP_URL = "http://127.0.0.1:8080"

# Language detection with whisper.language = auto. Detecting on a whole window let one
# misleading stretch decide it: 1.7B heard a Chinese/English code-switched opening as
# English and looped "Yeah, yeah." for 120 s. Probe short clips spread over the window,
# vote, then transcribe the window with that language forced.
PROBE_SECONDS = 20
PROBES_PER_WINDOW = 3

# Degenerate output: a phrase repeated back to back over at least half of a transcript of
# REPEAT_MIN_CHARS+ letters/digits, or a window transcript shorter than half of what its
# probes (same language) heard. Retry once in RETRY_WINDOW_SECONDS windows, then fail.
REPEAT_MIN_CHARS = 40
REPEAT_COVERAGE = 0.5
# 整块复读（同一段内容循环念多遍）不会命中上面的短周期正则：那类循环里每个句子都会
# 原样出现 3 次以上，于是再按“重复句子覆盖的字符占比”判一次。实测事故窗口：
# 同一 13 句的段落循环 7 次，覆盖率 0.90；其余 15 个正常窗口都是 0.00。
REPEAT_SENTENCE_MIN_CHARS = 8
REPEAT_SENTENCE_MIN_COUNT = 3
REPEAT_SENTENCE_COVERAGE = 0.5
PROBE_MIN_CHARS = 30
PROBE_COVERAGE = 0.5
RETRY_WINDOW_SECONDS = 60
RETRY_SEARCH_SECONDS = 15
# Without same-language probes (forced language, or a window voted into another language),
# a transcript under SPARSE_CHARS_PER_SECOND triggers auto-language probes of the window;
# it is degenerate if it has under CROSS_LANGUAGE_COVERAGE of what they heard in any
# language. Normal speech is 4+ chars/s (Chinese) to 10+ letters/s (English), so this costs
# nothing on normal windows; silence/music probes hear nothing and are never flagged.
SPARSE_CHARS_PER_SECOND = 2.0
CROSS_LANGUAGE_COVERAGE = 0.25
# auto: if every probe of the segment looped, probe again with more, shorter clips.
REPROBE_SECONDS = 10
REPROBES_PER_WINDOW = 6
_REPEATED_UNIT = re.compile(r"(.{1,40}?)\1{3,}", re.S)
_SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s*")
MAX_WORD_LENGTH = 30  # process_transcription drops longer words

MODELS = {
    "mlx": {
        "1.7b": "mlx-community/Qwen3-ASR-1.7B-8bit",
        "0.6b": "mlx-community/Qwen3-ASR-0.6B-8bit",
        "aligner": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
    },
    "transformers": {
        "1.7b": "Qwen/Qwen3-ASR-1.7B",
        "0.6b": "Qwen/Qwen3-ASR-0.6B",
        "aligner": "Qwen/Qwen3-ForcedAligner-0.6B",
    },
    # Model ids of the user's audio.cpp server config (see docs: "audio.cpp engine").
    "audiocpp": {
        "1.7b": "Qwen3-ASR-1.7B",
        "0.6b": "Qwen3-ASR-0.6B",
        "aligner": "Qwen3-ForcedAligner-0.6B",
    },
}

# ISO 639-1 (whisper.language / detected_language) <-> Qwen3-ASR language names.
ISO_TO_QWEN = {
    "zh": "Chinese", "en": "English", "yue": "Cantonese", "ar": "Arabic", "de": "German",
    "fr": "French", "es": "Spanish", "pt": "Portuguese", "id": "Indonesian", "it": "Italian",
    "ko": "Korean", "ru": "Russian", "th": "Thai", "vi": "Vietnamese", "ja": "Japanese",
    "tr": "Turkish", "hi": "Hindi", "ms": "Malay", "nl": "Dutch", "sv": "Swedish",
    "da": "Danish", "fi": "Finnish", "pl": "Polish", "cs": "Czech", "fil": "Filipino",
    "fa": "Persian", "el": "Greek", "ro": "Romanian", "hu": "Hungarian", "mk": "Macedonian",
}
QWEN_TO_ISO = {name: code for code, name in ISO_TO_QWEN.items()}
# Downstream splitting/joining only knows "zh"; Cantonese is written in Chinese characters.
QWEN_TO_ISO["Cantonese"] = "zh"


# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------

def _apple_silicon():
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def _installed(module):
    return importlib.util.find_spec(module) is not None


def model_size(requested=None):
    size = str(requested or _setting("qwen_model", "1.7b")).lower()
    if size not in ("1.7b", "0.6b"):
        raise ValueError(f"asr.qwen_model must be '1.7b' or '0.6b', got {size!r}")
    return size


def resolve_engine(requested=None):
    """auto -> MLX on Apple Silicon, else transformers.

    audiocpp is never chosen automatically: it needs an audio.cpp server the user runs.
    本项目只支持 transformers（Windows/CUDA）；mlx/audiocpp 分支保留但不会自动选中。
    """
    engine = str(requested or _setting("qwen_engine", "auto")).lower()
    if engine not in ("auto", "mlx", "transformers", "audiocpp"):
        raise ValueError(f"asr.qwen_engine must be 'auto', 'mlx', 'transformers' or 'audiocpp', got {engine!r}")
    if engine == "audiocpp":
        return engine
    if engine == "auto":
        # Apple Silicon 需要 mlx-audio；其余平台一律 transformers
        mlx = _apple_silicon() and (_installed("mlx_audio") or not _installed("qwen_asr"))
        engine = "mlx" if mlx else "transformers"
    module = "mlx_audio" if engine == "mlx" else "qwen_asr"
    if not _installed(module):
        package = "mlx-audio" if engine == "mlx" else "qwen-asr"
        raise ImportError(
            f"Qwen ASR engine '{engine}' needs the '{package}' package. "
            "运行 `python installer.py` 安装，或在设置里切换 ASR 后端。"
        )
    return engine


def _model_source(repo_id):
    """优先用本地完整副本（含 asr.offline_dir 离线目录）；否则交给 HF/魔搭 缓存。

    完整性由 `core.asr_models` 判定（按 index.json 核对分片），避免"配置在、权重缺"
    的半截目录被当成可用模型（实测会在加载时才炸）。
    """
    try:
        from core import asr_models
    except Exception:
        asr_models = None

    if asr_models is not None:
        spec = next((item for item in asr_models.MODELS.values() if item.repo == repo_id), None)
        if spec is not None:
            local = asr_models.model_path(spec)
            if local is not None:
                rprint(f"[green]Using local Qwen model: {local.resolve()}[/green]")
                return str(local.resolve())
            existing = next((path for path in asr_models.candidate_dirs(spec) if path.is_dir()), None)
            if existing is not None:
                raise RuntimeError(
                    f"Qwen 模型不完整：{existing}\n"
                    f"运行 `python -m app.models download {spec.key}` 续传/重下，"
                    "或在设置里选择其他模型目录。"
                )

    # 未知仓库（例如 mlx 变体）：退回旧行为，只信任 config.json
    name = repo_id.split("/")[-1]
    for base in (
        Path(str(_setting("model_dir", "./_model_cache/qwen3_asr"))),
        Path(str(load_key_or("model_dir", "./_model_cache"))),
        Path("./_model_cache/qwen3_asr"),
    ):
        local = base / name
        if (local / "config.json").is_file():
            rprint(f"[green]Using local Qwen model: {local.resolve()}[/green]")
            return str(local.resolve())
    return repo_id


def qwen_language(language):
    """Map whisper.language to a Qwen language name; None lets Qwen detect it."""
    if not language or language == "auto":
        return None
    if language not in ISO_TO_QWEN:
        raise ValueError(f"Qwen3-ASR does not support language '{language}'. Supported: {sorted(ISO_TO_QWEN)}")
    return ISO_TO_QWEN[language]


def primary_language(name):
    """Qwen may report 'Chinese,English' for code-switched audio; the first language is primary.

    Returns the supported Qwen language name, or None.
    """
    first = (name or "").split(",")[0].strip()
    first = first[:1].upper() + first[1:].lower()
    return first if first in QWEN_TO_ISO else None


def iso_language(name):
    return QWEN_TO_ISO.get(primary_language(name))


# ------------------------------------------------------------------
# Audio
# ------------------------------------------------------------------

def load_audio_segment(path, start, end):
    """Decode [start, end) to 16 kHz mono float32 with the FFmpeg CLI.

    librosa.load 在某些 GUI 主线程里会死锁（见 whisperX_local）。
    """
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(start), "-i", str(path),
           "-t", str(end - start), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1"]
    proc = run_hidden(cmd, capture_output=True)
    if proc.returncode:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"FFmpeg could not decode {path} ({start}-{end}s): {stderr or f'exit code {proc.returncode}'}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def match_length(wav, length):
    """Trim or zero-pad so the vocal track shares the raw track's sample indices.

    demucs_vl writes stems that start sample-aligned with raw.mp3 (FFmpeg decode and
    encode, so MP3 encoder delay is trimmed); only the decoded tail length can differ.
    """
    if len(wav) >= length:
        return wav[:length]
    return np.concatenate([wav, np.zeros(length - len(wav), dtype=wav.dtype)])


def split_windows(wav, sr=SAMPLE_RATE, window_seconds=WINDOW_SECONDS, search_seconds=CUT_SEARCH_SECONDS):
    """Split samples into contiguous (start, end) windows of at most window_seconds, cut at low energy."""
    total, max_len = len(wav), int(window_seconds * sr)
    search, frame = int(search_seconds * sr), max(1, int(0.1 * sr))
    windows, start = [], 0
    while total - start > max_len:
        right = start + max_len
        left = max(start + 1, right - search)
        energy = np.convolve(np.abs(wav[left:right]), np.ones(frame, dtype=np.float32), mode="valid")
        cut = left + int(np.argmin(energy)) + frame // 2 if len(energy) else right
        windows.append((start, cut))
        start = cut
    windows.append((start, total))
    return windows


# ------------------------------------------------------------------
# Language probes and degenerate output
# ------------------------------------------------------------------

def probe_ranges(length, sr=SAMPLE_RATE, probe_seconds=PROBE_SECONDS, count=PROBES_PER_WINDOW):
    """Up to `count` probe clips of probe_seconds spread evenly over a window of `length` samples."""
    probe = int(probe_seconds * sr)
    if length <= probe * 3 // 2:
        return [(0, length)]
    count = max(1, min(count, length // probe))
    ranges = []
    for i in range(count):
        center = int((i + 0.5) * length / count)
        a = min(max(0, center - probe // 2), length - probe)
        ranges.append((a, a + probe))
    return ranges


def _normalized(text):
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def repeated_sentence_share(text):
    """同一句（≥8 个字母/数字）出现 3+ 次时，这些句子覆盖的字符占比。

    整段复读时模型会把同一块内容写很多遍（措辞基本一致），单个短周期正则抓不到；
    用句子级重复率可以稳定识别（正常转录几乎为 0）。
    """
    total = len(_normalized(text))
    if total < REPEAT_MIN_CHARS:
        return 0.0
    counts, sizes = Counter(), {}
    for sentence in _SENTENCE_END.split(text or ""):
        norm = _normalized(sentence)
        if len(norm) >= REPEAT_SENTENCE_MIN_CHARS:
            counts[norm] += 1
            sizes[norm] = len(norm)
    repeated = sum(sizes[sentence] * count for sentence, count in counts.items()
                   if count >= REPEAT_SENTENCE_MIN_COUNT)
    return repeated / total


def is_repetitive(text):
    """A unit of 1-40 letters/digits repeated 4+ times in a row covers half the transcript.

    也覆盖“整块内容循环复读”：同一批句子反复出现，覆盖 ≥50% 的转录字符。
    """
    norm = _normalized(text)
    if len(norm) < REPEAT_MIN_CHARS:
        return False
    longest = max((m.end() - m.start() for m in _REPEATED_UNIT.finditer(norm)), default=0)
    if longest >= REPEAT_COVERAGE * len(norm):
        return True
    return repeated_sentence_share(text) >= REPEAT_SENTENCE_COVERAGE


def degeneration(text, heard=()):
    """Why a window transcript looks degenerate, or None.

    `heard` are probe transcripts of clips inside the window in the same language; the full
    window must contain at least that speech. Silence or music-only probes hear nothing, so
    windows like that are never flagged for being short.
    """
    if is_repetitive(text):
        return "the same phrase repeats over most of the transcript"
    reference = sum(len(_normalized(t)) for t in heard)
    length = len(_normalized(text))
    if reference >= PROBE_MIN_CHARS and length < PROBE_COVERAGE * reference:
        return f"only {length} letters/digits, while shorter probe clips of it had {reference}"
    return None


def _vote(probes):
    """Most frequent probe language; ties go to the language with more recognized text."""
    if not probes:
        return None
    counts, amount = Counter(), Counter()
    for name, text in probes:
        counts[name] += 1
        amount[name] += len(_normalized(text))
    return max(counts, key=lambda name: (counts[name], amount[name]))


def token_budget(seconds):
    return min(MAX_NEW_TOKENS, TOKEN_MARGIN + math.ceil(seconds * TOKENS_PER_SECOND))


def probe_token_budget(seconds):
    return min(token_budget(seconds), PROBE_TOKEN_MARGIN + math.ceil(seconds * PROBE_TOKENS_PER_SECOND))


def _run_batch(run, clips, languages, max_tokens=None):
    """Run multiple clips in one batch when the session supports it, else sequentially."""
    if not clips:
        return []
    batch_fn = getattr(run, "batch", None)
    if callable(batch_fn):
        return batch_fn(clips, languages, max_tokens=max_tokens)
    return [run(clip, lang, max_tokens) for clip, lang in zip(clips, languages)]


def probe_window(run, raw, a, b, seconds=PROBE_SECONDS, count=PROBES_PER_WINDOW):
    """Auto-language probe clips of raw[a:b] -> ([(language, text)] usable for voting, rejected count)."""
    ranges = probe_ranges(b - a, probe_seconds=seconds, count=count)
    if not ranges:
        return [], 0
    clips = [raw[a + pa:a + pb] for pa, pb in ranges]
    budget = probe_token_budget(max((pb - pa) / SAMPLE_RATE for pa, pb in ranges))
    outputs = _run_batch(run, clips, [None] * len(clips), max_tokens=budget)
    probes, rejected = [], 0
    for lang, text in outputs:
        name = primary_language(lang)
        if not text:
            continue
        # A looping probe says nothing reliable about the language.
        if name and not is_repetitive(text):
            probes.append((name, text))
        else:
            rejected += 1
    return probes, rejected


def _probe_many(run, raw, windows, seconds=PROBE_SECONDS, count=PROBES_PER_WINDOW):
    """Batch-probe all windows in a single model call -> (per_window_probes, total_rejected)."""
    job_meta = []
    clips = []
    max_sec = 0.0
    for win_idx, (a, b) in enumerate(windows):
        for pa, pb in probe_ranges(b - a, probe_seconds=seconds, count=count):
            clips.append(raw[a + pa:a + pb])
            job_meta.append(win_idx)
            max_sec = max(max_sec, (pb - pa) / SAMPLE_RATE)

    per_window = [[] for _ in windows]
    rejected = 0
    if not clips:
        return per_window, rejected

    outputs = _run_batch(run, clips, [None] * len(clips), max_tokens=probe_token_budget(max_sec))
    for win_idx, (lang, text) in zip(job_meta, outputs):
        name = primary_language(lang)
        if not text:
            continue
        if name and not is_repetitive(text):
            per_window[win_idx].append((name, text))
        else:
            rejected += 1
    return per_window, rejected


def plan_languages(run, raw, windows):
    """auto: [(language or None, [(language, probe text)])] per window from probe votes."""
    if not windows:
        return []
    per_window, rejected = _probe_many(run, raw, windows)
    overall = _vote([probe for probes in per_window for probe in probes])
    if overall is None and rejected:
        # Speech was heard but every probe looped or had no supported language: listening
        # without a language would repeat the failure, so try more, shorter clips first.
        rprint(f"[yellow]⚠️ All {rejected} language probe(s) were unusable; probing again with "
               f"{REPROBE_SECONDS} s clips...[/yellow]")
        per_window, _ = _probe_many(run, raw, windows, REPROBE_SECONDS, REPROBES_PER_WINDOW)
        overall = _vote([probe for probes in per_window for probe in probes])
        if overall is None:
            raise ValueError("Qwen3-ASR could not determine the language: every probe clip looped or "
                             "returned an unsupported language. Set the recognition language explicitly.")
    plan = []
    for (a, b), probes in zip(windows, per_window):
        # A window whose probes heard nothing (e.g. music) follows the rest of the segment.
        language = _vote(probes) or overall
        votes = ", ".join(f"{name}×{n}" for name, n in Counter(name for name, _ in probes).items()) or "none"
        rprint(f"[cyan]🌐 {a / SAMPLE_RATE:.1f}-{b / SAMPLE_RATE:.1f}s language: {language or 'auto'} (probes: {votes})[/cyan]")
        plan.append((language, probes))
    return plan


def missed_speech(text, spoken):
    """Transcript far shorter than what auto-language probes heard (any language), or None."""
    reference = sum(len(_normalized(t)) for t in spoken)
    length = len(_normalized(text))
    if reference >= PROBE_MIN_CHARS and length < CROSS_LANGUAGE_COVERAGE * reference:
        return f"only {length} letters/digits, while auto-detected probe clips of it had {reference}"
    return None


# Scripts a transcript in each language is written in. Other languages Qwen3-ASR knows use Latin.
EXPECTED_SCRIPTS = {
    "zh": {"Han"}, "yue": {"Han"}, "ja": {"Han", "Kana"}, "ko": {"Hangul"},
    "ru": {"Cyrillic"}, "mk": {"Cyrillic"}, "el": {"Greek"}, "ar": {"Arabic"}, "fa": {"Arabic"},
    "hi": {"Devanagari"}, "th": {"Thai"},
}
_SCRIPT_PREFIXES = (("CJK", "Han"), ("IDEOGRAPHIC", "Han"), ("HIRAGANA", "Kana"), ("KATAKANA", "Kana"),
                    ("HALFWIDTH KATAKANA", "Kana"), ("HANGUL", "Hangul"), ("HALFWIDTH HANGUL", "Hangul"),
                    ("LATIN", "Latin"), ("FULLWIDTH LATIN", "Latin"), ("CYRILLIC", "Cyrillic"), ("GREEK", "Greek"),
                    ("ARABIC", "Arabic"), ("DEVANAGARI", "Devanagari"), ("THAI", "Thai"))
# One CJK character is about a syllable, roughly three Latin letters.
_SCRIPT_WEIGHT = {"Han": 3, "Kana": 3, "Hangul": 3}
# Conservative: only near-total mismatches, on enough text. zh with plenty of English words,
# en with a few CJK names, or ja written with many kanji stay well inside these limits.
SCRIPT_MIN_WEIGHT = 100
SCRIPT_MIN_SHARE = 0.2      # expected scripts must be at least 20% of the weighted letters
JA_MIN_KANA_SHARE = 0.05    # Japanese without kana (<5% of CJK letters) is Chinese
ZH_MAX_KANA_SHARE = 0.2     # "Chinese" with over 20% kana is Japanese
# Per-window check right after each forced window (fail on the first window instead of after
# the whole segment). A single window can legitimately be mostly another script (an English
# clip inside a Chinese video), so it only fails on near-total mismatches with plenty of text.
WINDOW_SCRIPT_LIMITS = {"min_weight": 300, "min_share": 0.05, "ja_min_kana": 0.02, "zh_max_kana": 0.5}


def script_counts(text):
    counts = Counter()
    for char in text or "":
        if not char.isalpha():
            continue
        try:
            name = unicodedata.name(char)
        except ValueError:
            continue
        for prefix, script in _SCRIPT_PREFIXES:
            if name.startswith(prefix):
                counts[script] += 1
                break
        else:
            counts["Other"] += 1
    return counts


def script_mismatch(text, iso, min_weight=SCRIPT_MIN_WEIGHT, min_share=SCRIPT_MIN_SHARE,
                    ja_min_kana=JA_MIN_KANA_SHARE, zh_max_kana=ZH_MAX_KANA_SHARE):
    """Why a transcript's writing system does not fit the selected language, or None (text only)."""
    counts = script_counts(text)
    weighted = {script: n * _SCRIPT_WEIGHT.get(script, 1) for script, n in counts.items()}
    total = sum(weighted.values())
    if total < min_weight:
        return None
    expected = EXPECTED_SCRIPTS.get(iso, {"Latin"})
    share = sum(weighted.get(script, 0) for script in expected) / total
    dominant = max(weighted, key=weighted.get)
    if share < min_share:
        return f"{1 - share:.0%} of the letters are not in the expected script ({dominant} text)"
    cjk = counts["Han"] + counts["Kana"]
    if cjk * 3 >= min_weight:
        kana = counts["Kana"] / cjk
        if iso == "ja" and kana < ja_min_kana:
            return f"only {kana:.0%} kana among the CJK characters (Chinese text)"
        if iso in ("zh", "yue") and kana > zh_max_kana:
            return f"{kana:.0%} kana among the CJK characters (Japanese text)"
    return None


def probe_mismatch(probes, language):
    """The language auto-detected probes heard instead of the selected one, or None."""
    reference = sum(len(_normalized(text)) for _, text in probes)
    if reference < PROBE_MIN_CHARS or any(iso_language(name) == iso_language(language) for name, _ in probes):
        return None
    return _vote(probes)


def language_mismatch_error(span, language, reason):
    return ValueError(
        f"Qwen3-ASR output for {span}: the selected recognition language ({language}) may not match the audio "
        f"({reason}). Use auto, or switch the Qwen3-ASR model size.")


def transcribe_window(run, raw, a, b, language, probes=None, offset=0.0, forced=False):
    """[(start, end, language, text)] for one window; retries shorter windows if degenerate.

    probes: auto-mode probe results for this window, or None (forced language) to probe
    lazily, only if the transcript is suspiciously sparse.
    """
    heard = [text for name, text in probes or () if name == language]
    seconds = (b - a) / SAMPLE_RATE
    listened = probes  # auto: the window's probes; forced: run lazily, only for suspicious output

    def listen():
        nonlocal listened
        if listened is None:
            listened = probe_window(run, raw, a, b)[0]
        return listened

    def check(text):
        reason = degeneration(text, heard)
        if reason or len(_normalized(text)) >= SPARSE_CHARS_PER_SECOND * seconds:
            return reason
        return missed_speech(text, [t for _, t in listen()])

    lang, text = run(raw[a:b], language)
    reason = check(text)
    if not reason:
        return [(a, b, lang, text)]
    span = f"{offset + a / SAMPLE_RATE:.1f}-{offset + b / SAMPLE_RATE:.1f}s"
    if forced:
        # A shorter retry can "succeed" in another language (1.7B forced to English wrote correct
        # Chinese in 60 s windows), which would then be aligned and split as the wrong language.
        # The probes (already run for sparse output; run now for loops) say what the audio is.
        heard_instead = probe_mismatch(listen(), language)
        if heard_instead:
            raise language_mismatch_error(
                span, language, f"{reason}; the probe clips sound like {heard_instead}")
    rprint(f"[yellow]⚠️ Qwen3-ASR output for {span} looks degenerate ({reason}); "
           f"retrying in {RETRY_WINDOW_SECONDS} s windows...[/yellow]")
    parts = split_windows(raw[a:b], window_seconds=RETRY_WINDOW_SECONDS, search_seconds=RETRY_SEARCH_SECONDS)
    valid_parts = [(sa, sb) for sa, sb in parts if sb - sa >= int(MIN_WINDOW_SECONDS * SAMPLE_RATE)]
    sub_clips = [raw[a + sa:a + sb] for sa, sb in valid_parts]
    sub_outs = _run_batch(run, sub_clips, [language] * len(valid_parts))
    pieces = [(a + sa, a + sb, sub_lang, sub_text)
              for (sa, sb), (sub_lang, sub_text) in zip(valid_parts, sub_outs)]
    reason = next((degeneration(t) for *_, t in pieces if degeneration(t)), None) \
        or check(" ".join(t for *_, t in pieces))
    if reason:
        if forced:
            advice = (f"The selected recognition language ({language}) may not match the audio: "
                      "try auto, or the other Qwen3-ASR model size.")
        else:
            advice = ("Set the recognition language explicitly instead of auto, try the other "
                      "Qwen3-ASR model size, or check the audio.")
        raise ValueError(f"Qwen3-ASR output for {span} is still degenerate after retrying ({reason}). {advice}")
    return pieces


# ------------------------------------------------------------------
# Words: restore punctuation that the aligner strips
# ------------------------------------------------------------------

def _is_token_char(ch):
    # Qwen3ForceAlignProcessor keeps letters, numbers and apostrophes only.
    return ch == "'" or unicodedata.category(ch)[0] in "LN"


def attach_words(text, items, offset=0.0, limit=None):
    """Map aligner tokens back onto the ASR text so words keep punctuation.

    Aligner tokens are ordered subsequences of the text with punctuation removed
    ("U.S.," -> "US"); each word takes its token's span plus adjacent punctuation,
    e.g. "Hello, world." -> ["Hello,", "world."], "你好，世界。" -> ["你", "好，", "世", "界。"].
    Times are clamped to [0, limit] (the clip length): text longer than the audio, e.g. a
    window the model translated, made the aligner return times past the end of the audio.
    """
    def clamp(value):
        value = max(0.0, float(value))
        return min(value, limit) if limit is not None else value

    # Nagisa normalizes Japanese tokens (e.g. ＡＩ -> AI, ｶﾞ -> ガ).
    # Match compatibility-decomposed characters, retaining their original offsets.
    # NFKD also lets a composed kana match a half-width base + voiced mark.
    normalized, original_ends = [], []
    for index, char in enumerate(text):
        part = unicodedata.normalize("NFKD", char)
        normalized.extend(part)
        original_ends.extend([index + 1] * len(part))
    words, pos, cursor, n = [], 0, 0, len(text)
    for token, start, end in items:
        if not token:
            continue
        k = cursor
        for ch in unicodedata.normalize("NFKD", token):
            while k < len(normalized) and normalized[k] != ch:
                k += 1
            if k >= len(normalized):
                break
            k += 1
        else:
            cursor = k
            j = original_ends[k - 1]
            if j <= pos and words:
                # One compatibility character can expand to several aligner tokens
                # (㍿ -> 株式 + 会社). Emit it once, covering all their timestamps.
                words[-1]["end"] = max(words[-1]["end"], round(offset + clamp(end), 3))
                continue
            while j < n and not text[j].isspace() and not _is_token_char(text[j]):
                j += 1
            surface = text[pos:j].strip()
            pos = j
            if len(surface) > MAX_WORD_LENGTH:
                surface = token
            start, end = clamp(start), clamp(end)
            words.append({"word": surface, "start": round(offset + start, 3),
                          "end": round(offset + max(start, end), 3)})
            continue
        # Token not found in order (should not happen); keep its bare text without consuming the transcript.
        start, end = clamp(start), clamp(end)
        words.append({"word": token, "start": round(offset + start, 3), "end": round(offset + max(start, end), 3)})
    if words and pos < n:
        # Trailing punctuation left after the last token (e.g. closing quotes).
        tail = text[pos:].strip()
        if tail and len(words[-1]["word"] + tail) <= MAX_WORD_LENGTH:
            words[-1]["word"] += tail
    return words


# ------------------------------------------------------------------
# Engines, Batching, CUDA Graph Decoder & Session Cache
# ------------------------------------------------------------------

_CACHE_LOCK = threading.Lock()
_KEEP_MODELS_DEPTH = 0
_CACHED_ASR = None      # (engine, source, model, decoder)
_CACHED_ALIGNER = None  # (engine, source, aligner)


def _free(engine, *, clear_cublas: bool = False):
    if engine == "audiocpp":
        return  # the audio.cpp server owns its models
    gc.collect()
    try:
        if engine == "mlx":
            import mlx.core as mx
            mx.clear_cache()
        else:
            from core.vram_utils import reclaim_torch_cuda_vram

            reclaim_torch_cuda_vram(clear_cublas=clear_cublas)
    except ImportError:
        pass  # the engine never loaded; keep the original error visible


def _torch_device():
    import torch
    if torch.cuda.is_available():
        dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        return "cuda:0", dtype
    return "cpu", torch.float32


def _enable_cuda_fast_math():
    try:
        import torch
        if not torch.cuda.is_available():
            return
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        if hasattr(torch, "set_float32_matmul_precision"):
            torch.set_float32_matmul_precision("high")
    except Exception:
        pass


def _is_oom_error(exc) -> bool:
    try:
        import torch
        if isinstance(exc, torch.cuda.OutOfMemoryError):
            return True
    except Exception:
        pass
    msg = str(exc or "").lower()
    return ("out of memory" in msg or "cudaerrormemoryallocation" in msg
            or "cublas_status_alloc_failed" in msg)


def _cuda_free_mb(device="cuda:0"):
    try:
        import torch
        if not torch.cuda.is_available() or not str(device).startswith("cuda"):
            return None
        free_bytes, _ = torch.cuda.mem_get_info(device)
        return free_bytes / (1024.0 * 1024.0)
    except Exception:
        return None


def _parse_optional_positive_int(raw, *, minimum=1, maximum=32):
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().lower()
    if not text or text in ("auto", "none", "null"):
        return None
    try:
        val = int(float(text))
    except (TypeError, ValueError):
        return None
    return max(minimum, min(maximum, val)) if val > 0 else None


def _estimate_cuda_batch_size(free_mb, clip_seconds, *, per_sec_mb, min_item_mb, reserve_mb, max_cap):
    if free_mb is None:
        return min(4, max_cap)
    usable_mb = max(0.0, float(free_mb) - float(reserve_mb))
    per_item_mb = max(float(min_item_mb), float(clip_seconds) * float(per_sec_mb))
    return max(1, min(int(max_cap), int(usable_mb // per_item_mb) or 1))


def _qwen_vram_reserve_mb():
    return 384.0 if bool(load_key_or("dubbing.low_vram_reserve", False)) else 1536.0


def _resolve_asr_batch_size(device, clip_seconds, configured=None, free_mb=None):
    if not str(device).startswith("cuda"):
        return 1
    if configured is None:
        configured = _setting("qwen_batch_size", "auto")
    explicit = _parse_optional_positive_int(configured, minimum=1, maximum=32)
    if explicit is not None:
        return explicit
    if free_mb is None:
        free_mb = _cuda_free_mb(device)
    cap = 16 if float(clip_seconds) >= 30.0 else 24
    return _estimate_cuda_batch_size(
        free_mb, clip_seconds, per_sec_mb=4.5, min_item_mb=90.0,
        reserve_mb=_qwen_vram_reserve_mb(), max_cap=cap,
    )


def _resolve_align_batch_size(device, clip_seconds, configured=None, free_mb=None):
    if not str(device).startswith("cuda"):
        return 1
    if configured is None:
        configured = _setting("qwen_align_batch_size", "auto")
    explicit = _parse_optional_positive_int(configured, minimum=1, maximum=16)
    if explicit is not None:
        return explicit
    if free_mb is None:
        free_mb = _cuda_free_mb(device)
    return _estimate_cuda_batch_size(
        free_mb, clip_seconds, per_sec_mb=3.0, min_item_mb=80.0,
        reserve_mb=_qwen_vram_reserve_mb(), max_cap=8,
    )


def _cuda_graph_enabled():
    val = _setting("qwen_cuda_graph", True)
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "no", "off")
    return bool(val)


def _subwindow_seconds(engine, device):
    base = AUDIOCPP_WINDOW_SECONDS if engine == "audiocpp" else WINDOW_SECONDS
    if engine != "transformers" or not str(device).startswith("cuda"):
        return base
    raw = _setting("qwen_window_seconds", None)
    val = _parse_optional_positive_int(raw, minimum=15, maximum=base)
    return val if val is not None else SUBWINDOW_SECONDS


class _QwenCudaGraphDecoder:
    """Batched StaticCache + CUDA Graph decoder for Qwen3-ASR (transformers on CUDA).

    Replaces HF `model.generate()` per-token Python overhead and eliminates full-prompt
    `lm_head` materialization during prefill, cutting 1.7B latency by ~10x while keeping
    token-identical greedy output. Falls back to eager StaticCache on any graph issue.
    """

    EOS_IDS = (151645, 151643)

    def __init__(self, asr_model, *, graph_enabled=True):
        self.asr_model = asr_model
        self.thinker = asr_model.model.thinker
        self.text_model = self.thinker.model
        self.device = self.thinker.device
        self.dtype = self.thinker.dtype
        self._graph_enabled = bool(graph_enabled) and str(self.device).startswith("cuda")
        self._graph_warned = False
        self._graphs = {}  # (batch_size, max_cache_len) -> slot dict

    def clear_graphs(self):
        if self._graphs:
            evicted = list(self._graphs.values())
            self._graphs.clear()
            del evicted
            gc.collect()
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass

    def _acquire_slot(self, batch_size, max_cache_len):
        import torch
        from transformers.cache_utils import StaticCache

        key = (int(batch_size), int(max_cache_len))
        slot = self._graphs.pop(key, None)
        min_val = torch.finfo(self.dtype).min
        if slot is not None:
            slot["static_cache"].reset()
            slot["decode_mask"].fill_(min_val)
            self._graphs[key] = slot
            return slot

        while len(self._graphs) >= MAX_CUDA_GRAPH_ENTRIES:
            old_key = next(iter(self._graphs))
            old_slot = self._graphs.pop(old_key)
            del old_slot
            gc.collect()
            torch.cuda.empty_cache()

        static_cache = StaticCache(config=self.text_model.config, max_cache_len=max_cache_len)
        decode_mask = torch.full((batch_size, 1, 1, max_cache_len), min_val, device=self.device, dtype=self.dtype)
        slot = {
            "static_cache": static_cache,
            "decode_mask": decode_mask,
            "buf_tok": torch.empty((batch_size, 1), device=self.device, dtype=torch.long),
            "buf_cache_pos": torch.empty((1,), device=self.device, dtype=torch.long),
            "buf_pos_ids": torch.empty((3, batch_size, 1), device=self.device, dtype=torch.long),
            "graph": None,
            "buf_out": None,
        }
        self._graphs[key] = slot
        return slot

    def _normalize_languages(self, languages, count):
        from qwen_asr.inference.utils import normalize_language_name, validate_language

        if not isinstance(languages, (list, tuple)):
            languages = [languages] * count
        out = []
        for lang in languages:
            if lang is None or str(lang).strip() == "":
                out.append(None)
            else:
                norm = normalize_language_name(str(lang))
                validate_language(norm)
                out.append(norm)
        return out

    def generate_batch(self, clips, languages, max_new_tokens):
        import torch
        from qwen_asr.inference.utils import normalize_audios, parse_asr_output

        max_new_tokens = max(1, int(max_new_tokens))
        langs_norm = self._normalize_languages(languages, len(clips))
        wavs = normalize_audios([(clip, SAMPLE_RATE) for clip in clips])
        prompts = [self.asr_model._build_text_prompt(context="", force_language=fl) for fl in langs_norm]

        inputs = self.asr_model.processor(text=prompts, audio=wavs, return_tensors="pt", padding=True)
        inputs = inputs.to(self.device).to(self.dtype)
        input_ids = inputs["input_ids"]
        attention_mask = inputs["attention_mask"]
        input_features = inputs["input_features"]
        feature_attention_mask = inputs["feature_attention_mask"]

        B, prompt_len = input_ids.shape
        max_cache_len = ((prompt_len + max_new_tokens + 4 + 255) // 256) * 256
        eos0, eos1 = self.EOS_IDS
        with torch.no_grad():
            slot = self._acquire_slot(B, max_cache_len)
            static_cache = slot["static_cache"]
            decode_mask = slot["decode_mask"]
            buf_tok = slot["buf_tok"]
            buf_cache_pos = slot["buf_cache_pos"]
            buf_pos_ids = slot["buf_pos_ids"]

            inputs_embeds = self.thinker.get_input_embeddings()(input_ids)
            audio_features = self.thinker.get_audio_features(
                input_features, feature_attention_mask=feature_attention_mask
            )
            audio_features = audio_features.to(inputs_embeds.device, inputs_embeds.dtype)
            audio_mask = self.thinker.get_placeholder_mask(input_ids, inputs_embeds=inputs_embeds)
            inputs_embeds = inputs_embeds.masked_scatter(audio_mask, audio_features)

            delta0 = (1 - attention_mask).sum(dim=-1).unsqueeze(1)
            position_ids, rope_deltas = self.thinker.get_rope_index(attention_mask)
            rope_deltas = rope_deltas - delta0

            prefill_pos = torch.arange(prompt_len, device=self.device, dtype=torch.long)
            out = self.text_model(
                attention_mask=attention_mask,
                position_ids=position_ids,
                past_key_values=static_cache,
                inputs_embeds=inputs_embeds,
                use_cache=True,
                cache_position=prefill_pos,
            )
            # Only compute lm_head for the final prompt token (saves multi-GB logits tensor).
            next_token = self.thinker.lm_head(out.last_hidden_state[:, -1:, :]).argmax(dim=-1)

            valid_prompt = attention_mask.to(torch.bool).view(B, 1, 1, prompt_len)
            decode_mask[:, :, :, :prompt_len].masked_fill_(valid_prompt, 0.0)

            generated = torch.empty((B, max_new_tokens), device=self.device, dtype=torch.long)
            generated[:, 0] = next_token[:, 0]
            finished = (next_token[:, 0] == eos0) | (next_token[:, 0] == eos1)

            def decode_step():
                h = self.text_model.embed_tokens(buf_tok)
                pos_emb = self.text_model.rotary_emb(h, buf_pos_ids)
                for layer in self.text_model.layers:
                    h = layer(
                        h,
                        attention_mask=decode_mask,
                        position_ids=buf_pos_ids[0],
                        past_key_values=static_cache,
                        cache_position=buf_cache_pos,
                        position_embeddings=pos_emb,
                    )
                return self.thinker.lm_head(self.text_model.norm(h)).argmax(dim=-1)

            def prepare_step(step_idx, tok_tensor):
                cur_pos = prompt_len + step_idx - 1
                buf_tok.copy_(tok_tensor)
                buf_cache_pos.fill_(cur_pos)
                buf_pos_ids.copy_((rope_deltas + cur_pos).unsqueeze(0).expand(3, B, 1))
                decode_mask[:, :, :, cur_pos] = 0.0

            if max_new_tokens <= 1 or bool(finished.all().item()):
                seq_len_out = 1
            else:
                use_graph = self._graph_enabled and max_new_tokens >= MIN_CUDA_GRAPH_TOKENS
                start_step = 1
                if use_graph and slot["graph"] is None and max_new_tokens > 2:
                    # Run step 1 eagerly so real KV cache slot `prompt_len` is filled cleanly.
                    prepare_step(1, next_token)
                    next_token = decode_step()
                    generated[:, 1] = next_token[:, 0]
                    finished |= (next_token[:, 0] == eos0) | (next_token[:, 0] == eos1)
                    start_step = 2
                    if start_step < max_new_tokens and not bool(finished.all().item()):
                        try:
                            # Capture on the trailing dummy slot (never attended to) so real KV stays untouched.
                            dummy_pos = max_cache_len - 1
                            buf_tok.copy_(next_token)
                            buf_cache_pos.fill_(dummy_pos)
                            buf_pos_ids.copy_((rope_deltas + dummy_pos).unsqueeze(0).expand(3, B, 1))
                            torch.cuda.synchronize(self.device)
                            caller_stream = torch.cuda.current_stream(device=self.device)
                            side_stream = torch.cuda.Stream(device=self.device)
                            side_stream.wait_stream(caller_stream)
                            with torch.cuda.stream(side_stream):
                                for _ in range(2):
                                    _ = decode_step()
                            caller_stream.wait_stream(side_stream)
                            graph = torch.cuda.CUDAGraph()
                            with torch.cuda.graph(graph, stream=side_stream):
                                buf_out = decode_step()
                            caller_stream.wait_stream(side_stream)
                            slot["graph"] = graph
                            slot["buf_out"] = buf_out
                        except Exception as error:
                            if _is_oom_error(error):
                                raise
                            self._graph_enabled = False
                            slot["graph"] = None
                            slot["buf_out"] = None
                            if not self._graph_warned:
                                self._graph_warned = True
                                rprint(f"[yellow]⚠️ Qwen CUDA Graph 捕获失败，自动回退常规解码：{error}[/yellow]")

                seq_len_out = start_step
                for step in range(start_step, max_new_tokens):
                    if (step & 31) == 0:
                        check_cancel()
                    prepare_step(step, next_token)
                    graph = slot["graph"] if use_graph else None
                    if graph is not None:
                        try:
                            graph.replay()
                            next_token = slot["buf_out"]
                        except Exception as error:
                            if _is_oom_error(error):
                                raise
                            self._graph_enabled = False
                            slot["graph"] = None
                            slot["buf_out"] = None
                            if not self._graph_warned:
                                self._graph_warned = True
                                rprint(f"[yellow]⚠️ Qwen CUDA Graph 回放失败，自动回退常规解码：{error}[/yellow]")
                            next_token = decode_step()
                    else:
                        next_token = decode_step()
                    generated[:, step] = next_token[:, 0]
                    finished |= (next_token[:, 0] == eos0) | (next_token[:, 0] == eos1)
                    seq_len_out = step + 1
                    if (step & 7) == 7 and bool(finished.all().item()):
                        break

        trimmed = []
        for row in generated[:, :seq_len_out].tolist():
            cut = next((idx for idx, tid in enumerate(row) if tid in self.EOS_IDS), len(row))
            trimmed.append(row[:cut])
        raw_texts = self.asr_model.processor.batch_decode(
            trimmed, skip_special_tokens=True, clean_up_tokenization_spaces=False
        )
        results = []
        for fl, raw_text in zip(langs_norm, raw_texts):
            lang, text = parse_asr_output(raw_text, user_language=fl)
            results.append((fl or lang, text.strip()))
        return results

    def transcribe_batch(self, clips, languages, max_tokens=None, batch_size=None):
        import torch

        if not clips:
            return []
        if not isinstance(languages, (list, tuple)):
            languages = [languages] * len(clips)

        max_clip_sec = max(len(c) / SAMPLE_RATE for c in clips)
        cur_bs = batch_size or _resolve_asr_batch_size(str(self.device), max_clip_sec)
        cur_bs = max(1, min(len(clips), int(cur_bs)))

        order = sorted(range(len(clips)), key=lambda idx: len(clips[idx]), reverse=True)
        results = [None] * len(clips)
        cursor = 0
        while cursor < len(order):
            check_cancel()
            end = min(len(order), cursor + cur_bs)
            batch_idx = order[cursor:end]
            batch_clips = [clips[i] for i in batch_idx]
            batch_langs = [languages[i] for i in batch_idx]
            budget = max_tokens or max(token_budget(len(c) / SAMPLE_RATE) for c in batch_clips)
            try:
                batch_out = self.generate_batch(batch_clips, batch_langs, budget)
            except Exception as error:
                if _is_oom_error(error) and cur_bs > 1:
                    self.clear_graphs()
                    torch.cuda.empty_cache()
                    next_bs = max(1, cur_bs // 2)
                    rprint(f"[yellow]⚠️ Qwen ASR 批处理显存不足（batch={cur_bs}），自动降为 batch={next_bs} 重试[/yellow]")
                    cur_bs = next_bs
                    continue
                raise
            for orig_idx, out in zip(batch_idx, batch_out):
                results[orig_idx] = out
            cursor = end
        return results


def release_cached_models(kind="all"):
    """Release cached Qwen ASR / ForcedAligner models and CUDA Graph buffers."""
    global _CACHED_ASR, _CACHED_ALIGNER
    engines = set()
    to_drop = []
    all_cleared = False
    with _CACHE_LOCK:
        if kind in ("all", "asr") and _CACHED_ASR is not None:
            entry = _CACHED_ASR
            _CACHED_ASR = None
            engines.add(entry[0])
            to_drop.append((entry[3], entry[2]))
            del entry
        if kind in ("all", "aligner") and _CACHED_ALIGNER is not None:
            entry = _CACHED_ALIGNER
            _CACHED_ALIGNER = None
            engines.add(entry[0])
            to_drop.append((None, entry[2]))
            del entry
        all_cleared = (_CACHED_ASR is None and _CACHED_ALIGNER is None)
    while to_drop:
        decoder, _model = to_drop.pop()
        if decoder is not None:
            decoder.clear_graphs()
        del decoder, _model
    del to_drop
    for engine in engines:
        _free(engine, clear_cublas=all_cleared)


@contextmanager
def keep_models_loaded():
    """Keep Qwen ASR / ForcedAligner models cached across calls within a transcription run."""
    global _KEEP_MODELS_DEPTH
    with _CACHE_LOCK:
        _KEEP_MODELS_DEPTH += 1
    try:
        yield
    finally:
        should_release = False
        with _CACHE_LOCK:
            _KEEP_MODELS_DEPTH = max(0, _KEEP_MODELS_DEPTH - 1)
            if _KEEP_MODELS_DEPTH == 0:
                should_release = True
        if should_release:
            release_cached_models("all")


def _wav_base64(clip):
    """16 kHz mono float32 samples -> base64 PCM16 WAV for an audio.cpp request."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(SAMPLE_RATE)
        stream.writeframes((np.clip(clip, -1.0, 1.0) * 32767).astype("<i2").tobytes())
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _audiocpp(model, request):
    """POST one request to the audio.cpp server's generic task route and return its JSON result."""
    import requests
    check_cancel()
    url = str(_setting("audiocpp_url", AUDIOCPP_URL)).rstrip("/")
    try:
        response = requests.post(f"{url}/v1/tasks/run", json={"model": model, "request": request}, timeout=600)
    except requests.Timeout as error:
        raise RuntimeError(f"audio.cpp model '{model}' timed out. Check that the audio.cpp server is running "
                           f"and reachable at {url}, and consider raising the request timeout (currently 600s).") from error
    except requests.ConnectionError as error:
        raise RuntimeError(f"The audio.cpp server is not reachable at {url}. Start audiocpp_server with the "
                           "Qwen3 models in its config, or set whisper.qwen_engine to auto.") from error
    if not response.ok:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = response.text[:300]
        raise RuntimeError(f"audio.cpp model '{model}' failed (HTTP {response.status_code}): {message}")
    try:
        return response.json()
    except ValueError as error:
        raise RuntimeError(f"audio.cpp model '{model}' returned malformed JSON.") from error


@contextmanager
def asr_session(engine, repo_id):
    """Load Qwen3-ASR once and yield run(clip, qwen_language or None, max_tokens=None) -> (language, text)."""
    global _CACHED_ASR
    if engine == "audiocpp":
        def run(clip, language, max_tokens=None):
            # One window per call: VideoLingo windows the audio, so audio.cpp must not re-chunk it.
            request = {"audio_base64": _wav_base64(clip), "audio_chunk_mode": "none",
                       "max_tokens": max_tokens or token_budget(len(clip) / SAMPLE_RATE)}
            if language:
                request["language"] = language
            out = _audiocpp(repo_id, request)
            if not isinstance(out, dict) or not isinstance(out.get("text"), str):
                raise RuntimeError(f"audio.cpp model '{repo_id}' response is missing 'text' (expected a string).")
            return language or out.get("language"), out["text"].strip()
        run.device = "cpu"
        run.engine = engine
        yield run
        return

    source = _model_source(repo_id)
    state = {"model": None, "decoder": None}
    cached_reuse = False
    try:
        if engine == "mlx":
            from mlx_audio.stt.utils import load_model
            state["model"] = load_model(source)

            def run(clip, language, max_tokens=None):
                check_cancel()
                active_model = state.get("model")
                if active_model is None:
                    raise RuntimeError("Qwen ASR session is closed")
                out = active_model.generate(
                    clip, language=language,
                    max_tokens=max_tokens or token_budget(len(clip) / SAMPLE_RATE),
                    chunk_duration=WINDOW_SECONDS + 1, min_chunk_duration=MIN_WINDOW_SECONDS,
                )
                detected = language or ",".join(dict.fromkeys(l for l in (out.language or []) if l))
                return detected, out.text.strip()
            run.device = "mps"
            run.engine = engine
        else:
            from qwen_asr import Qwen3ASRModel
            device, dtype = _torch_device()
            if str(device).startswith("cuda"):
                _enable_cuda_fast_math()

            with _CACHE_LOCK:
                keep_loaded = _KEEP_MODELS_DEPTH > 0
                if keep_loaded and _CACHED_ASR is not None and _CACHED_ASR[:2] == (engine, source):
                    _, _, cached_model, cached_decoder = _CACHED_ASR
                    state["model"] = cached_model
                    state["decoder"] = cached_decoder
                    del cached_model, cached_decoder
                    cached_reuse = True

            if not cached_reuse:
                # Clear stale ASR or low-headroom aligner before loading a new ASR model.
                release_cached_models("asr")
                if str(device).startswith("cuda"):
                    free_mb = _cuda_free_mb(device)
                    if free_mb is not None and free_mb < 5000.0:
                        release_cached_models("aligner")
                rprint(f"[cyan]🎮 Qwen3-ASR device:[/cyan] {device}, [cyan]dtype:[/cyan] {dtype}")
                state["model"] = Qwen3ASRModel.from_pretrained(
                    source, dtype=dtype, device_map=device,
                    max_inference_batch_size=16, max_new_tokens=MAX_NEW_TOKENS,
                )
                state["decoder"] = (
                    _QwenCudaGraphDecoder(state["model"], graph_enabled=_cuda_graph_enabled())
                    if str(device).startswith("cuda")
                    else None
                )
                if keep_loaded:
                    with _CACHE_LOCK:
                        _CACHED_ASR = (engine, source, state["model"], state["decoder"])

            def run_batch(clips, languages, max_tokens=None):
                if not clips:
                    return []
                if not isinstance(languages, (list, tuple)):
                    languages = [languages] * len(clips)
                active_decoder = state.get("decoder")
                if active_decoder is not None:
                    return active_decoder.transcribe_batch(clips, languages, max_tokens=max_tokens)
                active_model = state.get("model")
                if active_model is None:
                    raise RuntimeError("Qwen ASR session is closed")
                results = []
                for clip, language in zip(clips, languages):
                    check_cancel()
                    active_model.max_new_tokens = max_tokens or token_budget(len(clip) / SAMPLE_RATE)
                    out = active_model.transcribe(audio=(clip, SAMPLE_RATE), language=language)[0]
                    results.append((language or out.language, out.text.strip()))
                return results

            def run(clip, language, max_tokens=None):
                return run_batch([clip], [language], max_tokens=max_tokens)[0]

            run.batch = run_batch
            run.device = device
            run.engine = engine
        yield run
    finally:
        active_decoder = state.get("decoder")
        state.clear()
        with _CACHE_LOCK:
            still_kept = (_KEEP_MODELS_DEPTH > 0 and _CACHED_ASR is not None
                          and _CACHED_ASR[:2] == (engine, source))
            no_cached = (_CACHED_ASR is None and _CACHED_ALIGNER is None)
        if active_decoder is not None:
            active_decoder.clear_graphs()
        active_decoder = None
        if not still_kept:
            _free(engine, clear_cublas=no_cached)


def _transcribe(engine, repo_id, clips, language):
    """Return [(qwen_language_name, text)] per clip."""
    with asr_session(engine, repo_id) as run:
        return _run_batch(run, clips, [language] * len(clips))


def _align_transformers_batched(aligner, jobs, device):
    import torch

    if not jobs:
        return []
    max_clip_sec = max(len(clip) / SAMPLE_RATE for clip, _, _ in jobs)
    cur_bs = _resolve_align_batch_size(device, max_clip_sec)
    cur_bs = max(1, min(len(jobs), int(cur_bs)))

    order = sorted(range(len(jobs)), key=lambda idx: len(jobs[idx][0]), reverse=True)
    results = [None] * len(jobs)
    cursor = 0
    while cursor < len(order):
        check_cancel()
        end = min(len(order), cursor + cur_bs)
        batch_idx = order[cursor:end]
        batch_audios = [(jobs[i][0], SAMPLE_RATE) for i in batch_idx]
        batch_texts = [jobs[i][1] for i in batch_idx]
        batch_langs = [jobs[i][2] for i in batch_idx]
        try:
            aligned_batch = aligner.align(audio=batch_audios, text=batch_texts, language=batch_langs)
        except Exception as error:
            if _is_oom_error(error) and cur_bs > 1:
                torch.cuda.empty_cache()
                next_bs = max(1, cur_bs // 2)
                rprint(f"[yellow]⚠️ Qwen ForcedAligner 显存不足（batch={cur_bs}），自动降为 batch={next_bs} 重试[/yellow]")
                cur_bs = next_bs
                continue
            raise
        for orig_idx, item_list in zip(batch_idx, aligned_batch):
            results[orig_idx] = [(item.text, item.start_time, item.end_time) for item in item_list]
        cursor = end
    return results


def _align(engine, repo_id, jobs):
    """jobs: [(clip, text, qwen_language)] -> [[(token, start, end)]] relative to each clip."""
    global _CACHED_ALIGNER
    if not jobs:
        return []
    if engine == "audiocpp":
        results = []
        for clip, text, lang in jobs:
            out = _audiocpp(repo_id, {"audio_base64": _wav_base64(clip), "text": text, "language": lang})
            if not isinstance(out, dict) or not isinstance(out.get("words"), list):
                raise RuntimeError(f"audio.cpp model '{repo_id}' response is missing 'words' (expected a list).")
            if text.strip() and not out["words"]:
                raise RuntimeError(f"audio.cpp model '{repo_id}' returned empty 'words' for non-empty text.")
            for w in out["words"]:
                if (not isinstance(w, dict) or not isinstance(w.get("word"), str)
                        or any(type(w.get(field)) not in (int, float) or not math.isfinite(w[field])
                               for field in ("start_sample", "end_sample"))):
                    raise RuntimeError(f"audio.cpp model '{repo_id}' returned a malformed 'words' item "
                                       "(expected word, start_sample and end_sample with numeric samples).")
            results.append([(w["word"], w["start_sample"] / SAMPLE_RATE, w["end_sample"] / SAMPLE_RATE)
                            for w in out["words"]])
        return results
    source = _model_source(repo_id)
    aligner, results = None, []
    cached_reuse = False
    try:
        if engine == "mlx":
            from mlx_audio.stt.utils import load_model
            aligner = load_model(source)
            for clip, text, lang in jobs:
                check_cancel()
                result = aligner.generate(clip, text=text, language=lang)
                results.append([(item.text, item.start_time, item.end_time) for item in result])
        else:
            from qwen_asr import Qwen3ForcedAligner
            device, dtype = _torch_device()
            if str(device).startswith("cuda"):
                _enable_cuda_fast_math()

            with _CACHE_LOCK:
                keep_loaded = _KEEP_MODELS_DEPTH > 0
                if keep_loaded and _CACHED_ALIGNER is not None and _CACHED_ALIGNER[:2] == (engine, source):
                    _, _, aligner = _CACHED_ALIGNER
                    cached_reuse = True

            if not cached_reuse:
                release_cached_models("aligner")
                if str(device).startswith("cuda"):
                    free_mb = _cuda_free_mb(device)
                    if free_mb is not None and free_mb < 3500.0:
                        with _CACHE_LOCK:
                            asr_entry = _CACHED_ASR
                        if asr_entry is not None and asr_entry[3] is not None:
                            asr_entry[3].clear_graphs()
                        asr_entry = None
                        _free("transformers")
                        free_mb = _cuda_free_mb(device)
                    if free_mb is not None and free_mb < 2800.0:
                        release_cached_models("asr")
                aligner = Qwen3ForcedAligner.from_pretrained(source, dtype=dtype, device_map=device)
                if keep_loaded:
                    with _CACHE_LOCK:
                        _CACHED_ALIGNER = (engine, source, aligner)

            results = _align_transformers_batched(aligner, jobs, device)
    finally:
        with _CACHE_LOCK:
            still_kept = (_KEEP_MODELS_DEPTH > 0 and _CACHED_ALIGNER is not None
                          and _CACHED_ALIGNER[:2] == (engine, source))
            no_other_cached = (_CACHED_ASR is None and _CACHED_ALIGNER is None)
        if not still_kept:
            aligner = None
            _free(engine, clear_cublas=no_other_cached)
    return results


# ------------------------------------------------------------------
# Entry point (same signature as whisperX_local.transcribe_audio)
# ------------------------------------------------------------------

@except_handler("Qwen ASR processing error:")
def detect_language(audio_file: str, seconds: float = 30.0):
    """用 Qwen 只跑前 N 秒来探测语言，返回 ISO 代码（zh/ja/ko/en…）。

    仅供 `asr.backend: auto` + `whisper.language: auto` 的分流用：先探语言，
    再决定用 Qwen 还是 whisper 跑整段，避免"用错后端跑完整条视频"。
    """
    engine = resolve_engine()
    repo = MODELS[engine][model_size()]
    window = load_audio_segment(audio_file, 0.0, max(5.0, float(seconds)))
    with asr_session(engine, repo) as run:
        language, text = run(window, None, DETECT_LANGUAGE_MAX_TOKENS)
    rprint(f"[cyan]🌐 Qwen 语言探测：{language}（{text[:30]!r}）[/cyan]")
    return iso_language(language)


def _split_subwindows(raw, a, b, sub_sec):
    """Split logical window [a, b) into sub-windows when sub_sec < (b - a) / sr."""
    if (b - a) / SAMPLE_RATE <= sub_sec:
        return [(a, b)]
    parts = split_windows(raw[a:b], window_seconds=sub_sec, search_seconds=SUBWINDOW_SEARCH_SECONDS)
    valid = [(a + sa, a + sb) for sa, sb in parts if sb - sa >= int(MIN_WINDOW_SECONDS * SAMPLE_RATE)]
    return valid or [(a, b)]


def _validate_window_pieces(run, raw, a, b, language, probes, sub_pieces, offset, forced, retry_sec, retry_search):
    """Validate one logical window's transcribed sub-pieces; retry degenerate parts in batches."""
    heard = [text for name, text in (probes or ()) if name == language]
    seconds = (b - a) / SAMPLE_RATE
    listened = probes

    def listen():
        nonlocal listened
        if listened is None:
            listened = probe_window(run, raw, a, b)[0]
        return listened

    def check(text):
        reason = degeneration(text, heard)
        if reason or len(_normalized(text)) >= SPARSE_CHARS_PER_SECOND * seconds:
            return reason
        return missed_speech(text, [t for _, t in listen()])

    bad_sub = next((idx for idx, (*_, text) in enumerate(sub_pieces) if is_repetitive(text)), None)
    combined = " ".join(text for *_, text in sub_pieces)
    reason = ("the same phrase repeats over most of the transcript" if bad_sub is not None else None) or check(combined)
    if not reason:
        return sub_pieces

    span = f"{offset + a / SAMPLE_RATE:.1f}-{offset + b / SAMPLE_RATE:.1f}s"
    if forced:
        heard_instead = probe_mismatch(listen(), language)
        if heard_instead:
            raise language_mismatch_error(
                span, language, f"{reason}; the probe clips sound like {heard_instead}")

    rprint(f"[yellow]⚠️ Qwen3-ASR output for {span} looks degenerate ({reason}); "
           f"retrying in {retry_sec} s windows...[/yellow]")
    parts = split_windows(raw[a:b], window_seconds=retry_sec, search_seconds=retry_search)
    valid_parts = [(a + sa, a + sb) for sa, sb in parts if sb - sa >= int(MIN_WINDOW_SECONDS * SAMPLE_RATE)]
    retry_clips = [raw[pa:pb] for pa, pb in valid_parts]
    retry_outs = _run_batch(run, retry_clips, [language] * len(valid_parts))
    pieces = [(pa, pb, sub_lang, sub_text)
              for (pa, pb), (sub_lang, sub_text) in zip(valid_parts, retry_outs)]
    reason = next((degeneration(t) for *_, t in pieces if degeneration(t)), None) \
        or check(" ".join(t for *_, t in pieces))
    if reason:
        if forced:
            advice = (f"The selected recognition language ({language}) may not match the audio: "
                      "try auto, or the other Qwen3-ASR model size.")
        else:
            advice = ("Set the recognition language explicitly instead of auto, try the other "
                      "Qwen3-ASR model size, or check the audio.")
        raise ValueError(f"Qwen3-ASR output for {span} is still degenerate after retrying ({reason}). {advice}")
    return pieces


def _transcribe_once(raw_audio_file, vocal_audio_file, start, end, configured):
    engine = resolve_engine()
    size = model_size()
    models = MODELS[engine]
    forced = qwen_language(configured)
    rprint(f"[green]▶️ Qwen3-ASR {size} + ForcedAligner ({engine}) for segment {start:.2f}s to {end:.2f}s...[/green]")

    raw = load_audio_segment(raw_audio_file, start, end)
    if vocal_audio_file == raw_audio_file:
        vocal = raw
    else:
        # Windows are cut on the raw track, so the vocal track must use the same sample indices.
        vocal = match_length(load_audio_segment(vocal_audio_file, start, end), len(raw))
    # Drop slivers (< 0.1 s) left by segment boundaries; they carry no speech.
    window_seconds = AUDIOCPP_WINDOW_SECONDS if engine == "audiocpp" else WINDOW_SECONDS
    windows = [(a, b) for a, b in split_windows(raw, window_seconds=window_seconds)
               if b - a >= int(MIN_WINDOW_SECONDS * SAMPLE_RATE)]
    # Aligners can attach opening words to intro music. Bound ASR and alignment
    # to the same conservatively padded speech window, preserving all offsets.
    windows = trim_speech_windows(raw, windows)

    # 1. transcribe raw audio (auto: probe the language first, then force it per window)
    t0 = time.time()
    pieces = []  # [(win_idx, pa, pb, lang, text)]
    with asr_session(engine, models[size]) as run:
        plan = [(forced, None)] * len(windows) if forced else plan_languages(run, raw, windows)
        sub_sec = _subwindow_seconds(engine, getattr(run, "device", "cpu"))
        use_batched_sub = (engine == "transformers" and sub_sec < window_seconds)

        if use_batched_sub:
            win_subwindows = [_split_subwindows(raw, a, b, sub_sec) for a, b in windows]

            def run_windows(win_indices):
                sub_jobs = []
                for win_idx in win_indices:
                    language, _ = plan[win_idx]
                    for pa, pb in win_subwindows[win_idx]:
                        sub_jobs.append((win_idx, pa, pb, raw[pa:pb], language))
                outs = _run_batch(run, [j[3] for j in sub_jobs], [j[4] for j in sub_jobs])
                per_win = {win_idx: [] for win_idx in win_indices}
                for (win_idx, pa, pb, _, _), (out_lang, out_text) in zip(sub_jobs, outs):
                    per_win[win_idx].append((pa, pb, out_lang, out_text))

                validated = []
                for win_idx in win_indices:
                    a, b = windows[win_idx]
                    language, probes = plan[win_idx]
                    win_pieces = _validate_window_pieces(
                        run, raw, a, b, language, probes, per_win[win_idx], start,
                        forced=bool(forced),
                        retry_sec=SUBWINDOW_RETRY_SECONDS,
                        retry_search=SUBWINDOW_RETRY_SEARCH_SECONDS,
                    )
                    if forced:
                        mismatch = script_mismatch(
                            " ".join(t for *_, t in win_pieces), configured, **WINDOW_SCRIPT_LIMITS
                        )
                        if mismatch:
                            raise language_mismatch_error(
                                f"{start + a / SAMPLE_RATE:.1f}-{start + b / SAMPLE_RATE:.1f}s", forced, mismatch
                            )
                    for pa, pb, out_lang, out_text in win_pieces:
                        validated.append((win_idx, pa, pb, out_lang, out_text))
                return validated

            if forced and len(windows) > 1:
                pieces.extend(run_windows([0]))
                pieces.extend(run_windows(list(range(1, len(windows)))))
            elif windows:
                pieces.extend(run_windows(list(range(len(windows)))))
        else:
            for win_idx, ((a, b), (language, probes)) in enumerate(zip(windows, plan)):
                window = transcribe_window(run, raw, a, b, language, probes, start, forced=bool(forced))
                if forced:
                    # Text only, no inference: a clearly wrong language fails on its first window.
                    mismatch = script_mismatch(" ".join(text for *_, text in window), configured, **WINDOW_SCRIPT_LIMITS)
                    if mismatch:
                        raise language_mismatch_error(
                            f"{start + a / SAMPLE_RATE:.1f}-{start + b / SAMPLE_RATE:.1f}s", forced, mismatch)
                for pa, pb, out_lang, out_text in window:
                    pieces.append((win_idx, pa, pb, out_lang, out_text))
    rprint(f"[cyan]⏱️ time transcribe:[/cyan] {time.time() - t0:.2f}s")

    if forced:
        # A wrong forced language often transcribes fine in the audio's own language (Korean
        # forced to English stays Korean). Checked on the text only, no extra inference; the
        # whole segment is checked with the looser limits after the per-window checks above.
        mismatch = script_mismatch(" ".join(text for *_, text in pieces), configured)
        if mismatch:
            raise language_mismatch_error(f"{start:.1f}-{end:.1f}s", forced, mismatch)
        detected = configured
    else:
        # Segment language for downstream steps: the language covering the most audio.
        votes = Counter()
        for _, a, b, lang, text in pieces:
            if text and iso_language(lang):
                votes[iso_language(lang)] += b - a
        detected = max(votes, key=votes.get) if votes else None
        if not detected and any(text for *_, text in pieces):
            raise ValueError("Qwen3-ASR could not detect the language; set the recognition language and retry.")

    # 2. align by vocal audio
    t0 = time.time()
    todo = [(win_idx, a, b, text, (primary_language(lang) or ISO_TO_QWEN[detected]))
            for win_idx, a, b, lang, text in pieces if text]
    jobs = [(vocal[a:b], text, lang) for _, a, b, text, lang in todo]
    aligned = _align(engine, models["aligner"], jobs) if jobs else []
    rprint(f"[cyan]⏱️ time align:[/cyan] {time.time() - t0:.2f}s")

    joiner = "" if detected in ("zh", "yue", "ja") else " "
    grouped = {}
    for (win_idx, a, b, text, _), items in zip(todo, aligned):
        # Windows lie inside the decoded segment, so start + b / SAMPLE_RATE never passes the audio end.
        words = attach_words(text, items, start + a / SAMPLE_RATE, limit=(b - a) / SAMPLE_RATE)
        if not words:
            continue
        bucket = grouped.setdefault(win_idx, {"texts": [], "words": []})
        bucket["texts"].append(text)
        bucket["words"].extend(words)

    segments = []
    for win_idx in sorted(grouped):
        bucket = grouped[win_idx]
        words = bucket["words"]
        segments.append({
            "text": joiner.join(bucket["texts"]),
            "start": words[0]["start"],
            "end": words[-1]["end"],
            "words": words,
        })
    return {"language": detected, "segments": segments}


@except_handler("Qwen ASR processing error:")
def transcribe_audio(raw_audio_file, vocal_audio_file, start, end):
    """指定语言但音频明显是另一种文字时，自动改用 Qwen 的语言检测重试一次。"""
    configured = load_key("whisper.language")
    try:
        return _transcribe_once(raw_audio_file, vocal_audio_file, start, end, configured)
    except ValueError as error:
        if qwen_language(configured) and "may not match the audio" in str(error):
            rprint("[yellow]⚠️ 选定的识别语言与音频文字不符，改用自动检测重试一次…[/yellow]")
            from core.config_utils import update_key

            update_key("whisper.language", "auto", add_missing=True)
            rprint("[yellow]   已把识别语言改为 auto，避免后续视频继续用错语言。[/yellow]")
            return _transcribe_once(raw_audio_file, vocal_audio_file, start, end, "auto")
        raise
