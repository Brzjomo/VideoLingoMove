"""并发基准：翻译（step4.2）与润色（step5.2）在不同 worker 数下的墙钟时间。

用合成数据（不依赖视频/ASR），只测 LLM 往返，便于比较并发收益：

    python scripts/bench_workers.py --runs 1,8

每个 run 在独立临时目录里跑，互不干扰；会真实调用 API（费用很小）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 基准会在临时目录里 chdir，配置必须用绝对路径，否则读不到 config.yaml
os.environ.setdefault("VIDEOLINGO_CONFIG", str(ROOT / "config.yaml"))


def _make_synthetic(chars_per_sentence=30, sentences=120):
    """返回 (词级行, 句子行)：词级用于对齐，句子级用于翻译。"""
    words, lines = [], []
    for s in range(sentences):
        text = "".join(chr(0x4E00 + (s * 31 + i) % 800) for i in range(chars_per_sentence))
        lines.append(text)
        for i, ch in enumerate(text):
            words.append({"text": ch, "start": s * 3 + i * 0.05, "end": s * 3 + i * 0.05 + 0.05})
    return words, lines


def _write_workspace(base: Path, words, lines):
    import pandas as pd

    log = base / "output" / "log"
    log.mkdir(parents=True)
    pd.DataFrame(words).to_excel(log / "cleaned_chunks.xlsx", index=False)
    (log / "sentence_splitbymeaning.txt").write_text("\n".join(lines), encoding="utf-8")
    (log / "terminology.json").write_text(json.dumps({"topic": "合成基准", "terms": []},
                                                     ensure_ascii=False), encoding="utf-8")


def bench_translate(workers: int, words, lines) -> dict:
    from core import pricing, step4_2_translate_all as step4

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        _write_workspace(base, words, lines)
        old_cwd = os.getcwd()
        os.chdir(base)
        try:
            os.environ["VIDEOLINGO_API_MAX_WORKERS"] = str(workers)
            pricing.reset()
            pricing.start_video(f"synthetic-w{workers}")
            started = time.time()
            step4.translate_all()
            elapsed = time.time() - started
            ledger = pricing.active_ledger()
        finally:
            os.chdir(old_cwd)
    return {"workers": workers, "seconds": round(elapsed, 1),
            "calls": len(ledger.entries), "amount": round(ledger.amount, 4)}


def bench_polish(workers: int, rows=120) -> dict:
    from core import pricing, step5_2_polish_subs as step5

    # 清掉本地历史缓存，否则第二次跑会直接命中、测不出并发
    for name in ("polish_subs_nothink.json", "polish_audit.json", "polish_subs.json"):
        path = Path("output/gpt_log") / name
        if path.exists():
            path.unlink()

    sources = [f"第 {i} 行中文原文，用来测试润色并发" for i in range(rows)]
    translations = [f"English translation of line {i}, long enough to look real." for i in range(rows)]
    old = os.environ.get("VIDEOLINGO_API_MAX_WORKERS")
    os.environ["VIDEOLINGO_API_MAX_WORKERS"] = str(workers)
    try:
        pricing.reset()
        pricing.start_video(f"polish-w{workers}")
        started = time.time()
        step5.polish_lines(sources, translations, use_thinking=False)
        elapsed = time.time() - started
        ledger = pricing.active_ledger()
    finally:
        if old is None:
            os.environ.pop("VIDEOLINGO_API_MAX_WORKERS", None)
        else:
            os.environ["VIDEOLINGO_API_MAX_WORKERS"] = old
    return {"workers": workers, "seconds": round(elapsed, 1),
            "calls": len(ledger.entries), "amount": round(ledger.amount, 4)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="翻译/润色并发基准")
    parser.add_argument("--runs", default="1,8", help="逗号分隔的并发数，默认 1,8")
    parser.add_argument("--rows", type=int, default=120, help="合成句数")
    parser.add_argument("--skip-polish", action="store_true")
    parser.add_argument("--skip-translate", action="store_true")
    args = parser.parse_args(argv)
    runs = [int(item) for item in args.runs.split(",") if item.strip()]

    os.environ.setdefault("VIDEOLINGO_TRANSCRIPTION_ONLY", "false")
    os.environ.setdefault("VIDEOLINGO_TARGET_LANGUAGE", "English")
    os.environ.setdefault("VIDEOLINGO_WHISPER_LANGUAGE", "zh")
    os.environ.setdefault("VIDEOLINGO_SUBTITLE_POLISH_TRANSLATION", "true")

    words, lines = _make_synthetic(sentences=args.rows)
    results = {"translate": [], "polish": []}
    for workers in runs:
        if not args.skip_translate:
            results["translate"].append(bench_translate(workers, words, lines))
            print(json.dumps(results["translate"][-1], ensure_ascii=False), flush=True)
        if not args.skip_polish:
            results["polish"].append(bench_polish(workers, rows=args.rows))
            print(json.dumps(results["polish"][-1], ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
