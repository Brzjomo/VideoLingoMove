"""启动前预检 + 启动原生窗口，并把本次输出写进 logs/。

价值：把"窗口没出来"从一句空白变成明确诊断（缺包 / 缺 ffmpeg / 环境没接好），
同时留一份日志便于回溯。

用法：
    python launch.py [--no-log] [视频或目录 ...]
"""

from __future__ import annotations

import argparse
import datetime
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Windows 控制台默认 GBK，打印 emoji 会抛 UnicodeEncodeError
try:
    from easy_util import ensure_utf8_console

    ensure_utf8_console()
except Exception:
    pass

# 把项目内 ffmpeg/ 接进 PATH 与 DLL 搜索路径，并把模型/下载缓存指到项目内
try:
    import runtime_libraries

    _runtime_report = runtime_libraries.setup()
except Exception:
    _runtime_report = None

LOG_DIR = Path("logs")


def log_path() -> Path:
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return LOG_DIR / f"videolingo_{stamp}.log"


def preflight():
    """返回 (errors, notes)。errors 非空即不应继续启动。"""
    errors, notes = [], []

    for module, pip_name in (("PySide6", "PySide6-Essentials"), ("torch", "torch")):
        try:
            __import__(module)
        except Exception as error:
            errors.append(f"缺少 {module}（pip install {pip_name}）：{error}")

    missing = [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]
    if missing:
        errors.append(f"未找到 {' / '.join(missing)}（转码与音频处理必需）")

    try:
        import torch

        if not torch.cuda.is_available():
            notes.append("当前 torch 无法使用 CUDA，转录会走 CPU，非常慢。")
        else:
            notes.append(f"GPU：{torch.cuda.get_device_name(0)}")
    except Exception:
        pass

    for module, label in (("qwen_asr", "Qwen3-ASR"), ("whisperx", "WhisperX")):
        try:
            __import__(module)
        except Exception:
            notes.append(f"未安装 {label}，对应 ASR 后端不可用（可在设置里切换）。")

    if not Path("config.yaml").exists():
        notes.append("尚无 config.yaml，首次运行会从 config.example.yaml 自动创建。")
    return errors, notes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="启动 VideoLingo（原生窗口）")
    parser.add_argument("--no-log", action="store_true", help="不写运行日志")
    parser.add_argument("paths", nargs="*", help="启动时预加入的视频或目录")
    args = parser.parse_args(argv)

    errors, notes = preflight()
    for note in notes:
        print(f"[launch] ℹ️  {note}")
    for error in errors:
        print(f"[launch] ❌ {error}")
    if errors:
        print("[launch] 提示：可运行 `python installer.py --check` 获取完整体检报告。")
        return 1

    cmd = [sys.executable, "app/main.py", *args.paths]
    if args.no_log:
        return subprocess.run(cmd).returncode

    LOG_DIR.mkdir(exist_ok=True)
    target = log_path()
    print(f"[launch] 🚀 启动原生窗口…")
    print(f"[launch] 📝 运行日志：{target}")
    if _runtime_report is not None:
        for var, value in runtime_libraries.cache_env_report().items():
            print(f"[launch] 📁 {var} = {value or '（未设置）'}")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONWARNINGS": "ignore"}
    with open(target, "w", encoding="utf-8", errors="replace") as log:
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env,
        )
        for line in process.stdout:
            sys.stdout.write(line)
            log.write(line)
            log.flush()
        return process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
