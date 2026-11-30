"""Qwen3-ASR 本地基准：RTF / 显存峰值 / 转录文本 / 对齐耗时。

只做测量，不改项目配置、不写 output/。用于回答"1.7b 还是 0.6b、比 whisper 慢多少"。

用法（在项目根目录）：

    # 第一次会下载模型（可用镜像）
    python scripts/bench_qwen_asr.py --video "D:\\clip.mp4" --seconds 120 --mirror https://hf-mirror.com

    # 之后模型已在 _model_cache/qwen3_asr 下，直接跑
    python scripts/bench_qwen_asr.py --video "D:\\clip.mp4" --seconds 120

输出：`.bench/qwen_<时间>.json`（结构化结果）+ 终端摘要。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_RATE = 16000
MAX_NEW_TOKENS = 2400
TOKENS_PER_SECOND = 13
TOKEN_MARGIN = 32
MODEL_ROOT = ROOT / "_model_cache" / "qwen3_asr"
MODELS = {
    "1.7b": "Qwen/Qwen3-ASR-1.7B",
    "0.6b": "Qwen/Qwen3-ASR-0.6B",
    "aligner": "Qwen/Qwen3-ForcedAligner-0.6B",
}
#: 国内直连 HuggingFace 实测只有 0.2 MB/s，ModelScope 能到 40+ MB/s，所以默认优先魔搭
MODELSCOPE_FILES_API = (
    "https://modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master&Recursive=true"
)
MODELSCOPE_FILE_URL = "https://modelscope.cn/models/{repo}/resolve/master/{path}"


def find_ffmpeg() -> str:
    """系统 ffmpeg 优先；否则用项目内 ffmpeg/*/bin/ffmpeg.exe。"""
    system = shutil.which("ffmpeg")
    if system:
        return system
    for candidate in sorted((ROOT / "ffmpeg").glob("*/bin/ffmpeg.exe")):
        return str(candidate)
    raise SystemExit("找不到 ffmpeg：请把它放进 PATH 或项目 ffmpeg/ 目录")


def decode_audio(video: Path, seconds: float) -> "object":
    """用 ffmpeg 解出 16 kHz 单声道 float32（与上游 qwen 后端一致，避开 librosa 死锁）。"""
    import numpy as np

    cmd = [
        find_ffmpeg(), "-nostdin", "-v", "error",
        "-i", str(video), "-t", str(seconds),
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode:
        raise SystemExit(f"ffmpeg 解码失败：{proc.stderr.decode('utf-8', 'replace')[-800:]}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def _weights_complete(local: Path) -> bool:
    """权重是否真的下完：按 index.json 逐个核对分片，且没有残留的 .incomplete。

    只看 config.json 会误判：下载中断时配置文件往往已经落盘，权重却是半截，
    于是加载时报 FileNotFoundError（实测踩过）。
    """
    if (local / "config.json").is_file() is False:
        return False
    index = local / "model.safetensors.index.json"
    if index.is_file():
        try:
            weight_map = json.loads(index.read_text(encoding="utf-8")).get("weight_map", {})
        except (OSError, ValueError):
            return False
        shards = set(weight_map.values())
        if not shards:
            return False
        for shard in shards:
            path = local / shard
            if not path.is_file() or path.stat().st_size == 0:
                return False
    else:
        if not any(local.glob("*.safetensors")):
            return False
    download_cache = local / ".cache" / "huggingface" / "download"
    if download_cache.is_dir() and any(download_cache.rglob("*.incomplete")):
        return False
    return True


def _download_modelscope(repo: str, local: Path) -> None:
    """从魔搭按文件下载（支持断点续传）。国内实测 40+ MB/s，HF 只有 0.2。"""
    import requests

    response = requests.get(MODELSCOPE_FILES_API.format(repo=repo), timeout=30)
    response.raise_for_status()
    files = (response.json().get("Data") or {}).get("Files") or []
    total = sum(int(item.get("Size") or 0) for item in files if item.get("Type") != "tree")
    print(f"[download] 魔搭 {repo}：{len(files)} 个文件，共 {total / 1e9:.2f} GB")

    for item in files:
        if item.get("Type") == "tree":
            continue
        path = str(item.get("Path") or "")
        size = int(item.get("Size") or 0)
        if not path:
            continue
        target = local / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size == size:
            continue

        part = target.with_name(target.name + ".part")
        done = part.stat().st_size if part.is_file() else 0
        headers = {"Range": f"bytes={done}-"} if done else {}
        started = time.time()
        with requests.get(
            MODELSCOPE_FILE_URL.format(repo=repo, path=path),
            stream=True, timeout=60, headers=headers,
        ) as stream:
            if done and stream.status_code == 200:
                done = 0  # 服务器没理 Range，只能从头来
                part.unlink(missing_ok=True)
            stream.raise_for_status()
            with open(part, "ab" if done else "wb") as handle:
                written = done
                step = 512 << 20  # 每 0.5 GB 报一次，避免刷屏
                next_mark = (done // step + 1) * step if size else 0
                for chunk in stream.iter_content(1 << 20):
                    handle.write(chunk)
                    written += len(chunk)
                    if size and written >= next_mark:
                        print(f"  {path}: {written / 1e9:.2f}/{size / 1e9:.2f} GB")
                        next_mark += step
        if size and part.stat().st_size != size:
            raise SystemExit(
                f"下载不完整：{path} 得到 {part.stat().st_size} 字节，应为 {size}"
            )
        part.replace(target)
        print(f"  [ok] {path} ({size / 1e9:.2f} GB, {time.time() - started:.1f}s)")


def _download_huggingface(repo_id: str, local: Path) -> None:
    from huggingface_hub import snapshot_download

    kwargs = dict(repo_id=repo_id, local_dir=str(local))
    try:
        snapshot_download(**kwargs)
    except TypeError:  # 旧版 huggingface_hub 的签名
        snapshot_download(**kwargs, local_dir_use_symlinks=False)


def ensure_model(repo_id: str, source: str = "auto") -> str:
    """本地目录优先；缺失或半截时下载/续传到 _model_cache/qwen3_asr/<名字>。"""
    local = MODEL_ROOT / repo_id.split("/")[-1]
    if _weights_complete(local):
        return str(local)

    local.parent.mkdir(parents=True, exist_ok=True)
    print(f"[download] {repo_id} → {local}")
    start = time.time()
    if source in ("auto", "modelscope"):
        try:
            _download_modelscope(repo_id, local)
        except SystemExit:
            raise
        except Exception as error:
            if source == "modelscope":
                raise
            print(f"[download] 魔搭失败（{type(error).__name__}: {error}），回退 HuggingFace")
            _download_huggingface(repo_id, local)
    else:
        _download_huggingface(repo_id, local)

    if not _weights_complete(local):
        raise SystemExit(
            f"模型下载不完整：{local}\n"
            "常见原因：网络中断。删掉该目录后重跑，或换 --source hf / --source modelscope 再试。"
        )
    print(f"[download] 完成，用时 {time.time() - start:.1f}s")
    return str(local)


def token_budget(seconds: float) -> int:
    return min(MAX_NEW_TOKENS, int(TOKENS_PER_SECOND * seconds) + TOKEN_MARGIN)


def load_asr(model_dir: str):
    import torch
    from qwen_asr import Qwen3ASRModel

    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    if device == "cpu":
        dtype = torch.float32
    model = Qwen3ASRModel.from_pretrained(
        model_dir, dtype=dtype, device_map=device,
        max_inference_batch_size=1, max_new_tokens=MAX_NEW_TOKENS,
    )
    return model, device


def bench_one(size: str, audio, language: str | None, download_source: str = "auto") -> dict:
    import torch

    source = ensure_model(MODELS[size], download_source)
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()

    seconds = len(audio) / SAMPLE_RATE
    load_start = time.time()
    model, device = load_asr(source)
    load_seconds = time.time() - load_start

    model.max_new_tokens = token_budget(seconds)
    start = time.time()
    result = model.transcribe(audio=(audio, SAMPLE_RATE), language=language)[0]
    asr_seconds = time.time() - start

    peak_gb = torch.cuda.max_memory_allocated() / 1e9 if torch.cuda.is_available() else 0.0
    text = (result.text or "").strip()
    detected = getattr(result, "language", None)

    del model
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    return {
        "model": size,
        "repo": MODELS[size],
        "device": device,
        "audio_seconds": round(seconds, 2),
        "load_seconds": round(load_seconds, 2),
        "asr_seconds": round(asr_seconds, 2),
        "rtf": round(asr_seconds / seconds, 4),
        "peak_vram_gb": round(peak_gb, 2),
        "detected_language": detected,
        "chars": len(text),
        "text": text,
    }


def bench_aligner(audio, text: str, language: str | None, seconds: float, download_source: str = "auto") -> dict:
    import torch

    source = ensure_model(MODELS["aligner"], download_source)
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()

    from qwen_asr import Qwen3ForcedAligner

    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    if device == "cpu":
        dtype = torch.float32

    load_start = time.time()
    aligner = Qwen3ForcedAligner.from_pretrained(source, dtype=dtype, device_map=device)
    load_seconds = time.time() - load_start

    start = time.time()
    items = aligner.align(audio=(audio, SAMPLE_RATE), text=text, language=language)[0]
    align_seconds = time.time() - start
    peak_gb = torch.cuda.max_memory_allocated() / 1e9 if torch.cuda.is_available() else 0.0

    words = [
        {"text": item.text, "start": round(item.start_time, 2), "end": round(item.end_time, 2)}
        for item in items
    ]
    del aligner
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    return {
        "model": "aligner",
        "audio_seconds": round(seconds, 2),
        "load_seconds": round(load_seconds, 2),
        "align_seconds": round(align_seconds, 2),
        "rtf": round(align_seconds / seconds, 4) if seconds else 0.0,
        "peak_vram_gb": round(peak_gb, 2),
        "words": len(words),
        "first_words": words[:8],
        "last_words": words[-4:],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Qwen3-ASR 本地基准")
    parser.add_argument("--video", required=True, help="输入视频/音频路径")
    parser.add_argument("--seconds", type=float, default=120.0, help="截取前 N 秒（默认 120）")
    parser.add_argument("--models", default="1.7b,0.6b", help="逗号分隔：1.7b,0.6b")
    parser.add_argument("--language", default="", help="Qwen 语言名（如 English）；空 = 自动")
    parser.add_argument("--mirror", default="", help="HF 镜像，如 https://hf-mirror.com")
    parser.add_argument("--source", default="auto", choices=["auto", "modelscope", "hf"],
                        help="模型下载源：auto=魔搭优先，失败回退 HF")
    parser.add_argument("--out", default="", help="JSON 输出路径（默认 .bench/qwen_<时间>.json）")
    args = parser.parse_args(argv)

    video = Path(args.video)
    if not video.is_file():
        raise SystemExit(f"找不到视频：{video}")

    try:  # Windows 控制台默认 GBK，非 ASCII 输出会直接崩
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if args.mirror:
        os.environ["HF_ENDPOINT"] = args.mirror
    print(f"[env] HF_ENDPOINT = {os.environ.get('HF_ENDPOINT', '(官方)')}")

    audio = decode_audio(video, args.seconds)
    seconds = len(audio) / SAMPLE_RATE
    print(f"[audio] {seconds:.2f}s @ {SAMPLE_RATE}Hz（来自 {video.name}）")

    language = args.language.strip() or None
    report = {
        "video": str(video),
        "audio_seconds": round(seconds, 2),
        "language": language,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "runs": [],
        "aligner": None,
    }

    texts: dict[str, str] = {}
    detected: dict[str, str | None] = {}
    for size in [item.strip() for item in args.models.split(",") if item.strip()]:
        if size not in ("1.7b", "0.6b"):
            raise SystemExit(f"未知模型 {size!r}，只支持 1.7b / 0.6b")
        print(f"\n===== {size} =====")
        result = bench_one(size, audio, language, args.source)
        texts[size] = result.pop("text")
        detected[size] = result["detected_language"]
        report["runs"].append(result)
        print(
            f"加载 {result['load_seconds']}s｜转录 {result['asr_seconds']}s｜"
            f"RTF {result['rtf']:.3f}｜显存峰值 {result['peak_vram_gb']}GB｜"
            f"语言 {result['detected_language']}｜{result['chars']} 字"
        )
        print("文本前 160 字：", texts[size][:160].replace("\n", " "))

    if texts:
        align_size = "1.7b" if texts.get("1.7b") else next(iter(texts))
        print(f"\n===== aligner（对齐 {align_size} 的文本）=====")
        align_language = detected.get(align_size) or language
        aligner = bench_aligner(audio, texts[align_size], align_language, seconds, args.source)
        report["aligner"] = aligner
        report["aligner"]["for_model"] = align_size
        print(
            f"加载 {aligner['load_seconds']}s｜对齐 {aligner['align_seconds']}s｜"
            f"RTF {aligner['rtf']:.3f}｜显存峰值 {aligner['peak_vram_gb']}GB｜"
            f"{aligner['words']} 个词"
        )
        if aligner["first_words"]:
            print("前几个词：", aligner["first_words"])
        if aligner["last_words"]:
            print("最后几个词：", aligner["last_words"])

    out_path = Path(args.out) if args.out else Path(".bench") / f"qwen_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(report, texts=texts)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[result] {out_path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
