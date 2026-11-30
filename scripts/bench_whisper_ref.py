"""whisper large-v3（WhisperX 封装）参考跑分：给"去掉 whisper"提供对照。

与 bench_qwen_asr.py 用同一段音频、同一个 ffmpeg 解码口径，输出同样的字段：
加载/转录耗时、RTF、显存峰值、文本与分段。

用法：
    python scripts/bench_whisper_ref.py --video "D:\\clip.mp4" --seconds 120
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from bench_qwen_asr import ROOT, SAMPLE_RATE, decode_audio

MODEL_CACHE = ROOT / "_model_cache"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="whisper large-v3 参考跑分")
    parser.add_argument("--video", required=True)
    parser.add_argument("--seconds", type=float, default=120.0)
    parser.add_argument("--model", default="large-v3")
    parser.add_argument("--compute", default="float16")
    parser.add_argument("--language", default="", help="留空 = 自动检测")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    try:
        import sys

        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    import torch
    import whisperx

    audio = decode_audio(Path(args.video), args.seconds)
    seconds = len(audio) / SAMPLE_RATE
    print(f"[audio] {seconds:.2f}s @ {SAMPLE_RATE}Hz")

    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()

    load_start = time.time()
    model = whisperx.load_model(
        args.model, device="cuda" if torch.cuda.is_available() else "cpu",
        compute_type=args.compute, download_root=str(MODEL_CACHE),
    )
    load_seconds = time.time() - load_start

    start = time.time()
    result = model.transcribe(
        audio, batch_size=8, language=args.language.strip() or None,
    )
    asr_seconds = time.time() - start

    peak_gb = torch.cuda.max_memory_allocated() / 1e9 if torch.cuda.is_available() else 0.0
    segments = [
        {"start": round(float(seg.get("start", 0)), 2),
         "end": round(float(seg.get("end", 0)), 2),
         "text": str(seg.get("text", "")).strip()}
        for seg in result.get("segments", [])
    ]
    text = " ".join(seg["text"] for seg in segments).strip()

    print(
        f"加载 {load_seconds:.2f}s｜转录 {asr_seconds:.2f}s｜RTF {asr_seconds / seconds:.3f}｜"
        f"显存峰值 {peak_gb:.2f}GB｜语言 {result.get('language')}｜{len(text)} 字｜{len(segments)} 段"
    )
    print("文本前 160 字：", text[:160].replace("\n", " "))

    out_path = Path(args.out) if args.out else Path(".bench") / f"whisper_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "model": args.model,
                "audio_seconds": round(seconds, 2),
                "load_seconds": round(load_seconds, 2),
                "asr_seconds": round(asr_seconds, 2),
                "rtf": round(asr_seconds / seconds, 4),
                "peak_vram_gb": round(peak_gb, 2),
                "language": result.get("language"),
                "chars": len(text),
                "segments": len(segments),
                "text": text,
                "segments_data": segments,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[result] {out_path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
