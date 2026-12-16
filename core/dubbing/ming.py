"""TTS provider: Ming-3.0-tts via a persistent subprocess worker."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from core.subprocess_utils import popen_hidden, run_hidden

from .local_pool import is_cuda_fatal_error, is_cuda_oom_error


class TTSError(RuntimeError):
    pass


class MingProvider:
    """Keep MingTTS loaded in its own Python environment.

    The app environment is not necessarily compatible with Ming's torch /
    transformers pins, so the worker runs with `dubbing.ming_python`.

    设计要点（v4.3.28，2026-12 配音稳定性修复）：

    * worker 的 stderr 不再丢进 DEVNULL，而是追加写入
      ``output/dubbing/ming_worker.stderr.log``：引擎崩溃时能把真实原因
      （CUDA 异常 / 缺文件 / 盘掉线…）带回给任务日志。
    * Ming 整个运行环境放在外置盘（本项目是 M: USB SSD）时，盘短暂掉线会让
      «启动失败» 或 «进程异常退出»。``drive_wait`` 允许先等盘恢复再启动；
      ``synthesize_with_retry`` 在 worker 崩溃后自动重启并重试当前句子。
    * 重试只针对 worker 崩溃（``_crashed``），普通业务错误不重试。
    """

    def __init__(self, repo: str, python: str, model: str, device: str = "cuda:0",
                 log: Callable[[str], None] = print, *,
                 worker_id: str = "local", cuda_graph: bool = True,
                 drive_wait: float = 0.0, retry_attempts: int = 3,
                 retry_delay: float = 5.0, start_timeout: float = 900.0,
                 request_timeout: float = 300.0):
        self.repo = Path(repo)
        self.python = str(python)
        self.model = str(model)
        self.device = str(device)
        self.log = log
        self.worker_id = str(worker_id or "local")
        self.cuda_graph = bool(cuda_graph)
        self.cuda_graph_active = False
        self.process: Optional[subprocess.Popen] = None
        self.sample_rate = 44100
        self._counter = 0
        self.drive_wait = max(0.0, float(drive_wait or 0.0))
        self.retry_attempts = max(1, int(retry_attempts or 1))
        self.retry_delay = max(0.0, float(retry_delay or 0.0))
        self.start_timeout = max(0.0, float(start_timeout or 0.0))
        self.request_timeout = max(0.0, float(request_timeout or 0.0))
        self._stderr_path: Optional[Path] = None
        self._stderr_file = None
        self._crashed = False
        self._poisoned = False
        self.defer_cuda_error_recovery = False

    def is_healthy(self) -> bool:
        """Return True only when worker subprocess is alive and CUDA context is not poisoned."""
        return (
            self.process is not None
            and self.process.poll() is None
            and not self._poisoned
            and not self._crashed
        )

    @property
    def worker_script(self) -> Path:
        return Path(__file__).with_name("ming_worker.py")

    # ------------------------------------------------------------------ 诊断

    def _stderr_target(self) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.worker_id).strip("_") or "local"
        filename = "ming_worker.stderr.log" if safe_id == "local" else f"ming_worker_{safe_id}.stderr.log"
        try:
            directory = Path("output") / "dubbing"
            directory.mkdir(parents=True, exist_ok=True)
            return directory / filename
        except OSError:
            return Path(tempfile.gettempdir()) / filename

    def _log_prefix(self) -> str:
        if self.worker_id == "local":
            return ""
        if self.worker_id.startswith("local-"):
            return f"[本地-{self.worker_id[6:]}] "
        return f"[{self.worker_id}] "

    def _stderr_tail(self, limit: int = 1500) -> str:
        """读 worker stderr 日志的最后一段，用于错误提示。"""
        path = self._stderr_path
        if not path or not path.is_file():
            return ""
        try:
            size = path.stat().st_size
            with path.open("rb") as handle:
                if size > limit:
                    handle.seek(-limit, os.SEEK_END)
                data = handle.read()
            return data.decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def _close_stderr(self) -> None:
        handle, self._stderr_file = self._stderr_file, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    @staticmethod
    def _exit_code_text(code: Optional[int]) -> str:
        if code is None:
            return "未知"
        if code < 0:
            code &= 0xFFFFFFFF
        return f"{code}（0x{code & 0xFFFFFFFF:08X}）"

    def _crash_message(self, headline: str) -> str:
        code = self.process.poll() if self.process else None
        detail = self._stderr_tail()
        return f"{headline}，退出码 {self._exit_code_text(code)}：{detail or 'worker 没有输出错误信息'}"

    # ------------------------------------------------------------------ 生命周期

    def _wait_for_runtime(self) -> str:
        """Ming 运行环境不可用时（外置盘掉线/未挂载）先等一会儿。"""
        def problem() -> str:
            if not Path(self.python).is_file():
                return (f"配音 Python 不存在：{self.python}"
                        "（Ming 所在磁盘可能已断开/未挂载）")
            if not self.repo.is_dir():
                return (f"Ming-3.0-tts 目录不存在：{self.repo}"
                        "（Ming 所在磁盘可能已断开/未挂载）")
            return ""

        issue = problem()
        if not issue:
            return ""
        if self.drive_wait <= 0:
            raise TTSError(issue)
        self.log(f"{issue}；最多等待 {self.drive_wait:.0f} 秒后自动继续…")
        deadline = time.monotonic() + self.drive_wait
        while time.monotonic() < deadline:
            time.sleep(3.0)
            issue = problem()
            if not issue:
                self.log("Ming 运行环境已恢复，继续配音")
                return ""
        raise TTSError(issue + f"；已等待 {self.drive_wait:.0f} 秒")

    @staticmethod
    def _close_pipes(process: Optional[subprocess.Popen]) -> None:
        if process is None:
            return
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _readline_with_timeout(self, timeout: float, context: str) -> str:
        """读一行 worker 输出；超时（GPU 挂死/驱动卡住）就杀掉 worker 交给重试。

        管道 readline 没有跨平台超时，这里用定时器强杀进程：进程一死管道即 EOF，
        主线程就能继续走“崩溃 → 重启重试”的流程，不会整晚卡在一句上。
        """
        process = self.process
        assert process and process.stdout
        timed_out = {"value": False}
        timer: Optional[threading.Timer] = None

        def on_timeout() -> None:
            timed_out["value"] = True
            self.log(f"配音引擎 {timeout:.0f}s 内没有响应（{context}），强制结束以便重试")
            self._kill_process(process)

        if timeout > 0:
            timer = threading.Timer(timeout, on_timeout)
            timer.daemon = True
            timer.start()
        try:
            line = process.stdout.readline()
        except (OSError, ValueError):
            line = ""
        finally:
            if timer is not None:
                timer.cancel()
        if timed_out["value"]:
            self._crashed = True
            raise TTSError(f"配音引擎无响应（{context}，超过 {timeout:.0f}s）")
        return line

    def _kill_process(
        self,
        process: Optional[subprocess.Popen] = None,
        *,
        taskkill_timeout: float = 5.0,
        wait_timeout: float = 5.0,
    ) -> None:
        target = process if process is not None else self.process
        if process is None:
            self.process = None
        if target is None:
            return
        try:
            if target.poll() is None and os.name == "nt":
                # venv 里的 python.exe 其实是 py.exe 启动器，会再拉起一个真正的
                # python 子进程；只 terminate 启动器会把持着显存的子进程留成孤儿。
                try:
                    run_hidden(["taskkill", "/F", "/T", "/PID", str(target.pid)],
                               capture_output=True, text=True, timeout=taskkill_timeout)
                except Exception:  # noqa: BLE001 - taskkill 超时或受限时走兜底强杀
                    pass
            if target.poll() is None:
                target.kill()
        except Exception:  # noqa: BLE001 - 清理失败不应掩盖真正的错误
            pass
        try:
            target.wait(timeout=wait_timeout)
        except Exception:  # noqa: BLE001
            pass
        self._close_pipes(target)

    def start(self) -> None:
        if self.process and self.process.poll() is None:
            return
        if self.process is not None:
            # 上一轮 worker 已经死了：回收句柄，避免句柄/handle 泄漏
            self._kill_process()
        self._crashed = False
        self._poisoned = False
        self.cuda_graph_active = False
        self._wait_for_runtime()
        if not self.worker_script.is_file():
            raise TTSError(f"配音 worker 脚本不存在：{self.worker_script}")
        prefix = self._log_prefix()
        self.log(f"{prefix}启动配音引擎：{self.model}（{self.device}）")
        env = os.environ.copy()
        env["TQDM_DISABLE"] = "1"
        env["PYTHONUTF8"] = "1"
        # 长时间连续合成时减少 CUDA 显存碎片，降低显存不足/驱动崩溃概率（Windows PyTorch 不支持 expandable_segments）
        if os.name != "nt":
            env.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
        self._stderr_path = self._stderr_target()
        self._close_stderr()
        cmd = [
            self.python,
            str(self.worker_script),
            "--repo",
            str(self.repo),
            "--model",
            self.model,
            "--device",
            self.device,
            "--worker-id",
            self.worker_id,
        ]
        if not self.cuda_graph:
            cmd.append("--no-cuda-graph")
        try:
            self._stderr_file = open(self._stderr_path, "a", encoding="utf-8",
                                     errors="replace")
            self._stderr_file.write(
                f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start ({self.worker_id}) "
                f"{self.model} ({self.device}) =====\n")
            self._stderr_file.flush()
            self.process = popen_hidden(
                cmd,
                cwd=str(self.repo),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except OSError as error:
            self._close_stderr()
            raise TTSError(f"配音引擎启动失败：{type(error).__name__}: {error}") from error
        try:
            ready = self._readline_with_timeout(self.start_timeout, "加载模型")
        except TTSError:
            self._kill_process()
            self._close_stderr()
            raise
        if not ready.strip():
            message = self._crash_message("配音引擎启动失败")
            self._kill_process()
            self._close_stderr()
            raise TTSError(message)
        try:
            data = json.loads(ready)
        except json.JSONDecodeError:
            self._kill_process()
            self._close_stderr()
            raise TTSError(f"配音引擎返回异常：{ready[:500]}")
        if not data.get("ready"):
            self._kill_process()
            self._close_stderr()
            raise TTSError(f"配音引擎未就绪：{data}")
        self.sample_rate = int(data.get("sample_rate", 44100))
        self.cuda_graph_active = bool(data.get("cuda_graph", False))
        cg_note = "（CUDA Graph 加速）" if self.cuda_graph_active else ""
        self.log(f"{self._log_prefix()}配音引擎就绪：{self.sample_rate} Hz{cg_note}")

    # ------------------------------------------------------------------ 合成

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
        try:
            self.process.stdin.write(json.dumps(job, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as error:
            self._crashed = True
            raise TTSError(self._crash_message(f"配音引擎已断开（{error}）")) from error
        line = self._readline_with_timeout(self.request_timeout, "合成配音")
        if not line:
            self._crashed = True
            raise TTSError(self._crash_message("配音引擎异常退出"))
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            raise TTSError(f"配音引擎返回异常：{line[:500]}")
        if data.get("error"):
            err_text = str(data["error"])
            fatal_cuda = bool(data.get("fatal_cuda")) or is_cuda_fatal_error(err_text)
            cuda_oom = bool(data.get("cuda_oom")) or is_cuda_oom_error(err_text)
            if fatal_cuda:
                self._poisoned = True
                self._crashed = True
                self.close(timeout=1.0, force=True)
            elif cuda_oom and self.defer_cuda_error_recovery:
                self._poisoned = True
            raise TTSError(err_text)
        return float(data["duration"])

    def synthesize_with_retry(self, text: str, reference_wav: Optional[Path],
                              reference_text: str, output_wav: Path,
                              task: str = "TTS", ip: Optional[str] = None) -> float:
        """worker 崩溃时自动重启并重试当前句子（最多 retry_attempts 次）。

        其它错误（返回 JSON error，如参数/文本问题）不重试，直接抛出。
        """
        attempts = self.retry_attempts
        delay = self.retry_delay
        last_error: Optional[TTSError] = None
        for attempt in range(1, attempts + 1):
            try:
                return self.synthesize(text, reference_wav, reference_text,
                                       output_wav, task=task, ip=ip)
            except TTSError as error:
                last_error = error
                if self.defer_cuda_error_recovery and (
                    is_cuda_oom_error(str(error)) or is_cuda_fatal_error(str(error))
                ):
                    raise
                crashed = self._crashed
                if attempt >= attempts or not crashed:
                    raise
                self.log(f"配音引擎崩溃（{attempt}/{attempts}）：{error}；"
                         f"{delay:.0f}s 后重启并重试当前句子")
                self.close()
                if delay > 0:
                    time.sleep(delay)
                delay = min(max(delay * 2.0, 3.0), 30.0)
        assert last_error is not None
        raise last_error

    def close(self, *, timeout: float = 5.0, force: bool = False) -> None:
        process = self.process
        self.process = None
        if process is None:
            self._close_stderr()
            return
        try:
            if not force:
                if process.stdin and process.poll() is None:
                    process.stdin.write('{"action":"quit"}\n')
                    process.stdin.flush()
                process.wait(timeout=timeout)
        except Exception:  # noqa: BLE001 - 已退出/管道已断都属正常
            pass
        finally:
            if process.poll() is None:
                if force:
                    self._kill_process(process, taskkill_timeout=3.0, wait_timeout=2.0)
                else:
                    self._kill_process(process)
            else:
                self._close_pipes(process)
            self._close_stderr()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.close()





