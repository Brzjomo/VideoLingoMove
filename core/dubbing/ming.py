"""TTS provider: Ming-3.0-tts via a persistent subprocess worker."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from core.subprocess_utils import popen_hidden


class TTSError(RuntimeError):
    pass


class MingProvider:
    """Keep MingTTS loaded in its own Python environment.

    The app environment is not necessarily compatible with Ming's torch /
    transformers pins, so the worker runs with `dubbing.ming_python`.
    """

    def __init__(self, repo: str, python: str, model: str, device: str = "cuda:0",
                 log: Callable[[str], None] = print):
        self.repo = Path(repo)
        self.python = str(python)
        self.model = str(model)
        self.device = str(device)
        self.log = log
        self.process: Optional[subprocess.Popen] = None
        self.sample_rate = 44100
        self._counter = 0

    @property
    def worker_script(self) -> Path:
        return Path(__file__).with_name("ming_worker.py")

    def start(self) -> None:
        if self.process and self.process.poll() is None:
            return
        if not Path(self.python).is_file():
            raise TTSError(f"配音 Python 不存在：{self.python}")
        if not self.repo.is_dir():
            raise TTSError(f"Ming-3.0-tts 目录不存在：{self.repo}")
        self.log(f"启动配音引擎：{self.model}（{self.device}）")
        env = os.environ.copy()
        env["TQDM_DISABLE"] = "1"
        env["PYTHONUTF8"] = "1"
        self.process = popen_hidden(
            [self.python, str(self.worker_script), "--repo", str(self.repo),
             "--model", self.model, "--device", self.device],
            cwd=str(self.repo),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        ready = self.process.stdout.readline() if self.process.stdout else ""
        if not ready.strip():
            stderr = self.process.stderr.read() if self.process.stderr else ""
            raise TTSError(f"配音引擎启动失败：{stderr[-1000:]}")
        try:
            data = json.loads(ready)
        except json.JSONDecodeError:
            raise TTSError(f"配音引擎返回异常：{ready[:500]}")
        if not data.get("ready"):
            raise TTSError(f"配音引擎未就绪：{data}")
        self.sample_rate = int(data.get("sample_rate", 44100))
        self.log(f"配音引擎就绪：{self.sample_rate} Hz")

    def synthesize(self, text: str, reference_wav: Optional[Path], reference_text: str,
                   output_wav: Path, task: str = "TTS", ip: Optional[str] = None) -> float:
        self.start()
        assert self.process and self.process.stdin and self.process.stdout
        self._counter += 1
        job = {
            "id": str(self._counter),
            "text": text,
            "reference_text": reference_text,
            "output": str(Path(output_wav).resolve()),
            "language": "Chinese",
            "task": task,
            "ip": ip or "",
        }
        if reference_wav is not None:
            job["reference_wav"] = str(Path(reference_wav).resolve())
        self.process.stdin.write(json.dumps(job, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            stderr = self.process.stderr.read() if self.process.stderr else ""
            raise TTSError(f"配音引擎退出：{stderr[-800:]}")
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            raise TTSError(f"配音引擎返回异常：{line[:500]}")
        if data.get("error"):
            raise TTSError(str(data["error"]))
        return float(data["duration"])

    def close(self) -> None:
        process, self.process = self.process, None
        if not process:
            return
        try:
            if process.stdin and process.poll() is None:
                process.stdin.write('{"action":"quit"}\n')
                process.stdin.flush()
            process.wait(timeout=5)
        except Exception:
            process.terminate()
            try:
                process.wait(timeout=3)
            except Exception:
                process.kill()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.close()
