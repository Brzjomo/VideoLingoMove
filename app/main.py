"""VideoLingo 原生窗口：拖入 → 队列 → 处理 → 结果。

为什么不用浏览器
----------------
浏览器拿不到拖入文件/目录的绝对路径（File API 只给字节），"拖一个文件夹进来"在
网页里做不到；原生窗口的 QDropEvent 直接给路径，这是这层壳存在的主要理由。

线程模型
--------
* UI 线程只负责渲染；
* `QueueWorker(QThread)` 串行跑队列，每个视频调 `app.engine.run_task()`；
* 引擎内部用 `core.task_runner.TaskRunner` 执行步骤，暂停/停止通过它的
  `pause()/stop()` 生效（core 里的长循环会调 `eu.check_cancel()`）；
* core 的 `print`/rich 输出被重定向到窗口日志。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import inspect
import itertools
import os
import queue as queue_module
import sys
import threading
import time
from functools import partial
from pathlib import Path

# 让 `python app/main.py` 也能 import core；项目里所有路径都相对 cwd
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# 把项目内 ffmpeg / 缓存目录接进本进程（幂等）
try:
    import runtime_libraries

    runtime_libraries.setup()
except Exception:
    pass

from PySide6.QtCore import QDir, QLockFile, QObject, Qt, QThread, QTimer, Signal  # noqa: E402

from core.config_utils import load_key_or  # noqa: E402

from app import __version__  # noqa: E402
from PySide6.QtGui import QAction, QColor, QPainter, QPen  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView, QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView,
    QLabel, QMainWindow,
    QMenu,
    QMessageBox, QPlainTextEdit, QPushButton, QStyle, QStyleOptionProgressBar,
    QStyledItemDelegate, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)


PROGRESS_ROLE = Qt.ItemDataRole.UserRole


class ProgressBarDelegate(QStyledItemDelegate):
    """第 3 列进度条委托：零子控件直接绘制原生进度条，避免大量行时子控件拖慢滚动与刷新。"""

    def paint(self, painter, option, index) -> None:  # noqa: N802 - Qt 命名
        raw = index.data(PROGRESS_ROLE)
        if raw is None:
            super().paint(painter, option, index)
            return
        try:
            value = max(0, min(100, int(raw)))
        except (TypeError, ValueError):
            value = 0

        widget = option.widget
        style = widget.style() if widget is not None else QApplication.style()
        opt = QStyleOptionProgressBar()
        if widget is not None:
            opt.initFrom(widget)
        opt.state = option.state | QStyle.StateFlag.State_Horizontal
        opt.rect = option.rect.adjusted(4, 5, -4, -5)
        opt.minimum = 0
        opt.maximum = 100
        opt.progress = value
        opt.text = f"{value}%"
        opt.textVisible = True
        opt.textAlignment = Qt.AlignmentFlag.AlignCenter

        painter.save()
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        style.drawControl(QStyle.ControlElement.CE_ProgressBar, opt, painter, widget)
        painter.restore()


class StreamBridge(QObject):
    """把任意线程的 stdout/stderr 转成 Qt 信号（线程安全合批缓冲，避免高频 print 阻塞事件循环）。"""

    text = Signal(str)
    flush_ready = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._notified = False

    def write(self, chunk):  # noqa: D401 - file-like 协议
        if not chunk:
            return
        notify = False
        with self._lock:
            self._chunks.append(str(chunk))
            if not self._notified:
                self._notified = True
                notify = True
        if notify:
            self.flush_ready.emit()

    def drain(self) -> str:
        with self._lock:
            self._notified = False
            if not self._chunks:
                return ""
            combined = "".join(self._chunks)
            self._chunks.clear()
            return combined

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


class DropZone(QFrame):
    dropped = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMinimumHeight(110)
        self._hint = QLabel("把视频、多个视频或整个文件夹拖到这里\n"
                            "（支持 mp4/mkv/mov/ts 等常见格式，以及音频）", self)
        self._hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint.setStyleSheet("color: #666; font-size: 14px;")
        layout = QVBoxLayout(self)
        layout.addWidget(self._hint)

    def dragEnterEvent(self, event):  # noqa: N802 - Qt 命名
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.setStyleSheet("QFrame { border: 2px dashed #2d7ff9; border-radius: 10px; }")
        else:
            event.ignore()

    def dragLeaveEvent(self, event):  # noqa: N802
        self.setStyleSheet("")

    def dropEvent(self, event):  # noqa: N802
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        self.setStyleSheet("")
        if paths:
            self.dropped.emit(paths)
            event.acceptProposedAction()

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor("#9aa4b2"), 2, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 10, 10)
        super().paintEvent(event)


class QueueWorker(QThread):
    """串行跑一批任务；暂停/停止作用于整个队列，而不是当前这一项。

    为什么要在队列层再放一道闸门：`core.task_runner.TaskRunner` 的暂停只对
    当前任务有效。当前项如果在暂停请求到达前刚好跑完（例如最后一步是压制，
    或暂停点落在收尾阶段），旧实现会直接开始下一项，用户按一次「暂停」只能
    停住一项。这里用 `_resume_event` 把线程停在"开始下一项"之前，当前项结束
    也不会偷偷开下一条；`_keep_runner` 还会让暂停期间新建的 runner 带着暂停
    启动，避免它先跑出第一个检查点。
    """

    log = Signal(str)
    updated = Signal(int, dict)
    done = Signal()
    balance_insufficient = Signal(int, str, str)

    def __init__(self, items, parent=None, task=None):
        super().__init__(parent)
        self.items = list(items)
        self.task = task
        # 重新配音是单条一次性任务，不是整批队列：暂停/停止不要牵连列表里其它项
        self.is_batch = task is None
        self._runner = None
        self._current_index = -1
        self._lock = threading.Lock()
        self._paused = False
        self._stop_requested = False
        self._asr_only_after_balance = False
        self._balance_notified = False
        self._balance_paused_index = -1
        self._resume_event = threading.Event()
        self._resume_event.set()

    # ------------------------------------------------------------ 状态 ----

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def asr_only_mode(self) -> bool:
        return self._asr_only_after_balance

    @property
    def current_index(self) -> int:
        """正在跑的队列下标；-1 表示还没开始下一项（暂停或收尾）。"""
        return self._current_index

    # ------------------------------------------------------------ 执行 ----

    def run(self):  # noqa: D401 - QThread 入口
        from app import engine, task_queue as queue_mod

        task = self.task or engine.run_task
        try:
            pos = 0
            while pos < len(self.items):
                index, path = self.items[pos]
                if not self._wait_until_runnable():
                    break
                self._current_index = index
                self.updated.emit(index, {"status": queue_mod.RUNNING})

                def progress(fraction, label, _index=index):
                    runner = self._runner
                    raw = getattr(runner, "subprogress", None) if runner else None
                    self.updated.emit(_index, {
                        "progress": fraction,
                        "label": label,
                        # 步骤内细进度（配音 291/715）；-1 表示当前步骤没有
                        "subprogress": -1.0 if raw is None else float(raw),
                        "subprogress_meta": dict(getattr(runner, "subprogress_meta", None) or {})
                        if runner else {},
                        "step_label": str(label or ""),
                        "step_elapsed": float(getattr(runner, "step_elapsed", 0.0) or 0.0)
                        if runner else 0.0,
                        "step_index": int(getattr(runner, "current_step", -1)) if runner else -1,
                        "total_steps": int(getattr(runner, "total_steps", 0)) if runner else 0,
                    })

                try:
                    kwargs = dict(progress=progress, log=self.log.emit,
                                  on_runner=self._keep_runner)
                    if self.task is None:
                        # 只有整条流水线会产出原文/译文 SRT；重新配音任务没有
                        kwargs["on_text"] = lambda duration, chars, _index=index: \
                            self.updated.emit(_index, {"duration": duration, "chars": chars})
                        if self._accepts_kwarg(task, "on_trans_text"):
                            kwargs["on_trans_text"] = lambda duration, chars, trans_chars, _index=index: \
                                self.updated.emit(_index, {
                                    "duration": duration,
                                    "chars": chars,
                                    "trans_chars": trans_chars,
                                })
                        if self._asr_only_after_balance and self._accepts_kwarg(task, "asr_only"):
                            kwargs["asr_only"] = True
                    result = task(path, **kwargs)
                    if getattr(result, "insufficient_balance", False):
                        policy = str(
                            load_key_or("api.on_insufficient_balance", "pause") or "pause"
                        ).strip().lower()
                        if policy not in ("pause", "asr_only"):
                            policy = "pause"
                        asr_completed = bool(getattr(result, "asr_completed", False))
                        base_payload = {
                            "elapsed": result.seconds,
                            "amount": result.amount,
                            "result_dir": result.result_dir,
                            "error": result.error,
                            "duration": result.duration,
                            "chars": result.chars,
                            "progress": 0.25 if asr_completed else 0.0,
                        }
                        if policy == "asr_only" or self._asr_only_after_balance:
                            status = (
                                queue_mod.ASR_ONLY
                                if asr_completed
                                else queue_mod.WAITING_BALANCE
                            )
                            self.updated.emit(index, {**base_payload, "status": status})
                            self._asr_only_after_balance = True
                            if not self._balance_notified:
                                self._balance_notified = True
                                self.balance_insufficient.emit(index, result.error, "asr_only")
                            pos += 1
                            continue

                        self.updated.emit(index, {
                            **base_payload,
                            "status": queue_mod.WAITING_BALANCE,
                        })
                        self._current_index = -1
                        self.pause_for_balance(index)
                        self.balance_insufficient.emit(index, result.error, "pause")
                        if not self._wait_until_runnable():
                            break
                        if self._asr_only_after_balance:
                            if asr_completed:
                                self.updated.emit(index, {
                                    "status": queue_mod.ASR_ONLY,
                                    "progress": 0.25,
                                    "error": (
                                        "LLM 账户余额不足，仅完成 ASR 并已写入本地缓存；"
                                        "充值后点「开始」继续翻译"
                                    ),
                                })
                            pos += 1
                            continue
                        # 充值/换 Key 后点击「继续」：重试当前项（ASR 命中缓存直奔翻译）
                        continue

                    if getattr(result, "asr_only", False):
                        status = queue_mod.ASR_ONLY
                        progress_val = 0.25
                    elif getattr(result, "skipped", False):
                        status = queue_mod.SKIPPED
                        progress_val = 1.0
                    elif result.ok:
                        status = queue_mod.DONE
                        progress_val = 1.0
                    elif result.error == "已停止":
                        status = queue_mod.STOPPED
                        progress_val = 0.0
                    else:
                        status = queue_mod.FAILED
                        progress_val = 0.0
                    self.updated.emit(index, {
                        "status": status,
                        "elapsed": result.seconds,
                        "amount": result.amount,
                        "result_dir": result.result_dir,
                        "error": result.error,
                        "duration": result.duration,
                        "chars": result.chars,
                        "progress": progress_val,
                    })
                    pos += 1
                except Exception as error:  # noqa: BLE001 - 单个任务失败不能拖垮队列
                    self.log.emit(f"任务异常：{type(error).__name__}: {error}")
                    self.updated.emit(index, {"status": queue_mod.FAILED, "error": str(error)})
                    pos += 1
                finally:
                    self._current_index = -1
        finally:
            self._current_index = -1
            self.done.emit()

    @staticmethod
    def _accepts_kwarg(fn, name: str) -> bool:
        target = getattr(fn, "side_effect", None)
        if callable(target):
            fn = target
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        return (
            name in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )

    def _wait_until_runnable(self) -> bool:
        """整批暂停闸门；返回 False 表示整批已被停止。"""
        while True:
            if self._stop_requested:
                return False
            if self._resume_event.wait(0.2):
                return not self._stop_requested

    # ------------------------------------------------------------ 控制 ----

    def _keep_runner(self, runner) -> None:
        # 与 pause_or_resume()/stop() 用同一把锁串行化：暂停/停止可能赶在
        # runner 创建之前到达，这里补在新 runner 上，否则它会先跑完第一个
        # 检查点才响应。
        with self._lock:
            self._runner = runner
            if self._stop_requested:
                runner.stop()
            elif self._paused:
                runner.pause()

    def pause_for_balance(self, index: int) -> None:
        """因余额不足自动暂停整批队列。"""
        with self._lock:
            if self._stop_requested:
                return
            self._paused = True
            self._balance_paused_index = index
            self._resume_event.clear()

    def continue_asr_only(self) -> bool:
        """从余额不足暂停切换为「继续仅做 ASR（跳过翻译与配音）」。"""
        with self._lock:
            if self._stop_requested:
                return False
            self._asr_only_after_balance = True
            self._balance_paused_index = -1
            self._paused = False
            self._resume_event.set()
            runner = self._runner
            if runner is not None:
                runner.resume()
        return True

    def pause_or_resume(self) -> bool:
        """切换整批暂停；返回 True 表示现在处于暂停。"""
        with self._lock:
            if self._stop_requested:
                return False
            self._paused = not self._paused
            paused = self._paused
            if paused:
                self._resume_event.clear()
            else:
                self._balance_paused_index = -1
                self._resume_event.set()
            runner = self._runner
            if runner is not None:
                if paused:
                    runner.pause()
                else:
                    runner.resume()
        return paused

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            self._paused = False
            self._balance_paused_index = -1
            self._resume_event.set()  # 闸门前等待时也要能退出
            runner = self._runner
            if runner is not None:
                runner.stop()


class DurationWorker(QThread):
    """后台串行探测视频时长并估算处理耗时。

    为什么单独一个常驻线程：拖入一批视频时每个都要 ffprobe + 读字幕 + 拟合历史，
    放在 UI 线程会让窗口卡住；放在 QueueWorker 里又会和真正的处理抢队列。这里用
    一个 ``queue.PriorityQueue`` 串行做，任务互相不阻塞，也不会并发读历史文件。

    结果用 ``estimated(path, info)`` 回主线程；主线程按路径找行，删除/重排都不会
    把结果贴错行。``bump()`` 让旧代次的在途结果作废（设置变化/新历史数据后重算）。
    """

    estimated = Signal(str, object)
    estimated_batch = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        # 优先级：真实字幕/已知时长的刷新（0）排在普通“按时长估”（1）前面；
        # 批量拖入很多网络盘视频时，当前正在跑的那条也能尽快用真实字数刷新。
        self._tasks: "queue_module.PriorityQueue" = queue_module.PriorityQueue()
        self._sequence = itertools.count()
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._generation = 0
        self._loaded_generation = -1
        self._stop_requested = False
        self._stop_event = threading.Event()
        self.start()

    def schedule(self, paths, *, known_duration=None, known_chars=None,
                 known_trans_chars=None, reload_model: bool = False,
                 result_dirs=None, known_durations=None) -> None:
        """排入待估算路径；同一路径的“按时长估算”在途时不重复排。

        ``result_dirs`` 可选 ``{path: result_dir}``：已有归档的条目直接读
        task.json/字幕，不再探测源视频（外置盘上会快很多）。
        ``known_durations`` 可选 ``{path: duration}``：已知视频时长的条目直接复用，
        重算队列时不再反复读取归档或调用 ffprobe。
        """
        tasks = []
        result_dirs = result_dirs or {}
        known_durations = known_durations or {}
        has_known = (known_duration is not None
                     or known_chars is not None
                     or known_trans_chars is not None)
        with self._lock:
            generation = self._generation
            for path in paths:
                path = str(path)
                if not has_known and path in self._pending:
                    continue
                self._pending.add(path)
                priority = 0 if has_known else 1
                eff_duration = (
                    known_duration if known_duration is not None
                    else known_durations.get(path)
                )
                tasks.append((priority, next(self._sequence),
                              (generation, path, eff_duration, known_chars,
                               known_trans_chars, reload_model, result_dirs.get(path))))
        for task in tasks:
            self._tasks.put(task)

    def bump(self) -> int:
        """开启新一代估算：丢弃在途/排队中的旧结果，返回新代次。"""
        with self._lock:
            self._generation += 1
            self._pending.clear()
            return self._generation

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def _finish(self, path: str) -> None:
        with self._lock:
            self._pending.discard(path)

    def run(self):  # noqa: D401 - QThread 入口
        from app import duration_estimate

        model = None
        profile = None
        warm_slots = 0
        batch: list[tuple[str, dict]] = []
        batch_generation = -1
        last_emit = time.monotonic()

        def flush_batch() -> None:
            nonlocal batch, batch_generation, last_emit
            if not batch:
                return
            with self._lock:
                cur_gen = self._generation
            if batch_generation >= cur_gen:
                self.estimated_batch.emit(batch)
            batch = []
            batch_generation = -1
            last_emit = time.monotonic()

        while not self._stop_requested:
            try:
                _priority, _sequence, task = self._tasks.get(timeout=0.05 if batch else 0.2)
            except queue_module.Empty:
                flush_batch()
                continue
            if task is None:
                break
            (generation, path, known_duration, known_chars,
             known_trans_chars, _reload_model, result_dir) = task
            with self._lock:
                stale = generation < self._generation
            if stale:
                self._finish(path)
                continue
            if batch and generation != batch_generation:
                batch = []
                batch_generation = -1
            try:
                # 每个代次只重载一次模型：_reestimate_pending() 会给一批任务都带
                # reload_model=True，逐条重扫历史/重拟合会白费很多 IO；同时保证
                # 设置变化后新入队的任务（即使 reload_model=False）也会用新设置。
                if model is None or self._loaded_generation != generation:
                    duration_estimate.ensure_history(cancel_event=self._stop_event)
                    if self._stop_requested:
                        self._finish(path)
                        break
                    model = duration_estimate.load_model(force=True)
                    # 同一批任务共用一次设置快照，避免每条都重新解析 config.yaml
                    profile = duration_estimate.current_profile()
                    warm_slots = duration_estimate.live_colab_warm_slots(profile)
                    self._loaded_generation = generation
                if self._stop_requested:
                    self._finish(path)
                    break
                info = duration_estimate.estimate_path(
                    path, model=model, profile=profile,
                    known_duration=known_duration, known_chars=known_chars,
                    known_trans_chars=known_trans_chars,
                    warm_colab_slots=warm_slots,
                    result_dir=result_dir,
                    cancel_event=self._stop_event)
            except Exception as error:  # noqa: BLE001 - 单个估算失败不能拖垮线程
                info = {"path": str(path),
                        "error": f"{type(error).__name__}: {error}"}
            with self._lock:
                stale = generation < self._generation
            self._finish(path)
            if stale:
                continue
            info["generation"] = generation
            batch.append((str(path), info))
            batch_generation = generation
            now_mono = time.monotonic()
            if len(batch) >= 40 or (now_mono - last_emit) >= 0.08:
                flush_batch()

    def request_stop(self) -> None:
        self._stop_requested = True
        self._stop_event.set()
        self._tasks.put((0, -1, None))

    def stop(self, timeout_ms: int = 10000) -> bool:
        self.request_stop()
        return self.wait(timeout_ms)


def format_duration(seconds) -> str:
    """秒数 → HH:MM:SS（小时不封顶）。"""
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    hours, rest = divmod(max(0, total), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


_DETACHED_THREADS: list[QThread] = []


def _detach_running_thread(thread) -> None:
    """把仍在收尾的 QThread 从窗口解绑，避免析构父对象时崩溃。"""
    if thread is None:
        return
    try:
        running = thread.isRunning()
    except RuntimeError:
        return
    if not running:
        return
    for sig_name in ("log", "updated", "done", "estimated", "balance_insufficient"):
        sig = getattr(thread, sig_name, None)
        if sig is not None:
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
    try:
        thread.setParent(None)
    except RuntimeError:
        pass
    _DETACHED_THREADS.append(thread)
    try:
        thread.finished.connect(
            lambda _t=thread: _DETACHED_THREADS.remove(_t)
            if _t in _DETACHED_THREADS else None
        )
    except (RuntimeError, TypeError):
        pass


class _ShutdownWorker(QThread):
    """后台并发停止任务并释放 Colab / 本地配音资源，不阻塞 UI 线程。"""

    done = Signal()

    def __init__(self, queue_worker, duration_worker, log_emit):
        super().__init__(None)
        self._queue_worker = queue_worker
        self._duration_worker = duration_worker
        self._log_emit = log_emit

    def run(self):  # noqa: D401 - QThread 入口
        try:
            colab_mod = sys.modules.get("core.dubbing.colab_pool")
            local_mod = sys.modules.get("core.dubbing.local_pool")

            def _release_colab(timeout: float = 6.0) -> None:
                if colab_mod is not None and colab_mod.has_colab_pool():
                    pool = colab_mod.get_colab_pool()
                    if pool.has_active_slots():
                        pool.release_all(
                            log=self._log_emit,
                            reason="应用退出释放",
                            fast=True,
                            timeout=timeout,
                        )

            def _release_local() -> None:
                if local_mod is not None and local_mod.has_local_pool():
                    pool = local_mod.get_local_pool()
                    if pool.has_providers():
                        pool.release_all(
                            log=self._log_emit,
                            reason="应用退出释放",
                            fast=True,
                            include_active=True,
                        )

            def _wait_duration() -> None:
                if self._duration_worker is not None:
                    try:
                        if self._duration_worker.isRunning():
                            self._duration_worker.wait(1500)
                    except RuntimeError:
                        pass

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
                futs = [
                    executor.submit(_release_colab, 6.0),
                    executor.submit(_release_local),
                    executor.submit(_wait_duration),
                ]
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        fut.result()
                    except Exception:  # noqa: BLE001
                        pass

            if self._queue_worker is not None:
                try:
                    if self._queue_worker.isRunning():
                        self._queue_worker.wait(3000)
                except RuntimeError:
                    pass

            _release_colab(3.0)
            _release_local()
        finally:
            self.done.emit()


class _QueuePersistWorker:
    """后台串行落盘 `.state/queue.json`，避免 UI 线程在 700 项队列上同步 os.fsync()。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._pending: tuple[dict, str | None] | None = None
        self._writing = False
        self._stopped = False
        self._thread: threading.Thread | None = None
        self.last_error: str = ""

    def _ensure_started(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stopped = False
            self._thread = threading.Thread(
                target=self._run, name="queue-persist", daemon=True
            )
            self._thread.start()

    def enqueue(self, payload: dict, path: str | None = None) -> None:
        with self._cond:
            self._ensure_started()
            self._pending = (payload, path)
            self._cond.notify_all()

    def clear_pending_and_wait_inflight(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self._cond:
            self._pending = None
            while self._writing and not self._stopped:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(rem)

    def stop(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def _run(self) -> None:
        from app import task_queue as queue_mod

        while True:
            with self._cond:
                while self._pending is None and not self._stopped:
                    self._cond.wait()
                if self._stopped and self._pending is None:
                    return
                item = self._pending
                self._pending = None
                self._writing = True
            try:
                payload, path = item
                queue_mod.save_queue_payload(payload, path)
                self.last_error = ""
            except Exception as error:  # noqa: BLE001
                self.last_error = f"{type(error).__name__}: {error}"
            finally:
                with self._cond:
                    self._writing = False
                    self._cond.notify_all()


class MainWindow(QMainWindow):
    log_message = Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"VideoLingo {__version__}")
        self.resize(1240, 800)
        self.items: list = []  # list[queue.QueueItem]
        self._path_to_row: dict[str, int] = {}
        self.worker: QueueWorker | None = None
        self._redub_row = -1
        self._redub_previous_status = ""
        self._cost_dialog = None
        self._balance_dialog = None
        self._colab_pool_busy = False
        self._local_pool_busy = False
        self._closing = False
        self._close_ready = False
        self._shutdown_worker = None
        self._shutdown_watchdog = None
        self._persist_worker = _QueuePersistWorker()
        self._stream_bridge: StreamBridge | None = None
        self._log_flush_timer = QTimer(self)
        self._log_flush_timer.setSingleShot(True)
        self._log_flush_timer.setInterval(60)
        self._log_flush_timer.timeout.connect(self._flush_stream_bridge)
        self._cached_profile: dict | None = None
        self._cached_profile_at: float = 0.0
        self._summary_dirty = True
        self._summary_coalesce_timer = QTimer(self)
        self._summary_coalesce_timer.setSingleShot(True)
        self._summary_coalesce_timer.setInterval(150)
        self._summary_coalesce_timer.timeout.connect(self.update_queue_summary)
        self.duration_worker = DurationWorker(self)
        self.duration_worker.estimated.connect(self.on_estimate_ready)
        self.duration_worker.estimated_batch.connect(self.on_estimates_batch)
        self.log_message.connect(self.append_log)
        # 队列总计里「预计完成时间」是墙钟时间：每秒刷新一次，处理中的那一项
        # 用实时 elapsed（扣掉暂停）更新剩余，完成时间才不会每秒往后漂。
        self._run_path = ""
        self._run_started_at = 0.0
        self._run_paused_total = 0.0
        self._run_paused_since = 0.0
        self._subprogress = -1.0
        self._subprogress_meta: dict = {}
        self._step_label = ""
        self._step_elapsed = 0.0
        self._step_index = -1
        self._total_steps = 0
        # 结束后保留最后一次“预计完成”时间，并记录实际完成时间用于对比。
        self._predicted_finish_at = 0.0
        self._actual_finished_at = 0.0
        self.summary_timer = QTimer(self)
        self.summary_timer.setInterval(1000)
        self.summary_timer.timeout.connect(self._on_summary_tick)
        self.summary_timer.start()
        self._persist_timer = QTimer(self)
        self._persist_timer.setSingleShot(True)
        self._persist_timer.setInterval(500)
        self._persist_timer.timeout.connect(self._persist_queue_async)

        central = QWidget()
        layout = QVBoxLayout(central)

        self.drop = DropZone()
        self.drop.dropped.connect(self.add_paths)
        layout.addWidget(self.drop)

        buttons = QHBoxLayout()
        self.btn_files = QPushButton("添加文件…")
        self.btn_dir = QPushButton("添加文件夹…")
        self.btn_start = QPushButton("开始")
        self.btn_pause = QPushButton("暂停")
        self.btn_stop = QPushButton("停止")
        self.btn_open = QPushButton("打开结果目录")
        self.btn_models = QPushButton("本地模型管理…")
        self.btn_colab = QPushButton("Colab 算力…")
        self.btn_settings = QPushButton("设置…")
        for button in (self.btn_files, self.btn_dir, self.btn_start, self.btn_pause,
                       self.btn_stop, self.btn_open, self.btn_models, self.btn_colab, self.btn_settings):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(QLabel("源语言"))
        self.source_language = QComboBox()
        from app.settings import LANGUAGES

        for label, code in LANGUAGES:
            self.source_language.addItem(label, code)
        current_language = str(load_key_or("whisper.language", "auto") or "auto")
        self.source_language.setCurrentIndex(
            max(0, self.source_language.findData(current_language)))
        buttons.addWidget(self.source_language)
        layout.addLayout(buttons)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["文件", "视频时长", "状态", "进度", "耗时", "速度(时长/耗时)", "预计耗时", "费用"])
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(56)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        default_widths = {1: 82, 2: 112, 3: 116, 4: 82, 5: 116, 6: 96, 7: 84}
        for column, width in default_widths.items():
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(column, width)
        header.sectionDoubleClicked.connect(
            lambda col: self.table.resizeColumnToContents(col) if col > 0 else None
        )
        self.table.setItemDelegateForColumn(3, ProgressBarDelegate(self.table))
        header_tips = {
            1: "源视频/音频的总时长（ffprobe）",
            5: "视频时长 ÷ 处理耗时；1.00× = 实时，数值越大处理越快",
            6: "按字幕文本长度 + 历史处理数据 + 当前设置估算；新增视频后后台自动计算",
        }
        for column, tip in header_tips.items():
            header_item = self.table.horizontalHeaderItem(column)
            if header_item is not None:
                header_item.setToolTip(tip)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        # 整行选中：Ctrl/Shift 可多选，「删除选中」一次删掉所有选中行
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.cellDoubleClicked.connect(lambda row, column: self.open_row_result(row))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_row_menu)

        queue_bar = QHBoxLayout()
        self.btn_remove = QPushButton("删除选中")
        self.btn_clear = QPushButton("清空已完成")
        self.btn_clear_all = QPushButton("清空列表")
        self.btn_clear_all.setToolTip("清空队列里的所有任务（含未开始/已完成/失败）；已归档的结果文件不受影响")
        self.btn_retry = QPushButton("重试失败")
        self.btn_up = QPushButton("上移")
        self.btn_down = QPushButton("下移")
        for button in (self.btn_remove, self.btn_clear, self.btn_clear_all,
                       self.btn_retry, self.btn_up, self.btn_down):
            queue_bar.addWidget(button)
        queue_bar.addStretch(1)
        layout.addLayout(queue_bar)
        layout.addWidget(self.table, 3)
        # 列表下方的固定统计：视频总数 / 视频总时长（时长来自后台探测，见 DurationWorker）
        self.queue_totals = QLabel("")
        self.queue_totals.setStyleSheet("color: #666; padding: 2px 4px;")
        self.queue_totals.setVisible(False)
        layout.addWidget(self.queue_totals)
        self.queue_summary = QLabel("")
        self.queue_summary.setStyleSheet("color: #666; padding: 2px 4px;")
        self.queue_summary.setVisible(False)
        layout.addWidget(self.queue_summary)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        layout.addWidget(self.log_view, 2)

        self.status = self.statusBar()
        self.colab_status_label = QLabel("")
        self.colab_status_label.setStyleSheet("color: #555; padding-right: 8px;")
        self.status.addPermanentWidget(self.colab_status_label)
        self.setCentralWidget(central)

        self.btn_files.clicked.connect(self.pick_files)
        self.btn_dir.clicked.connect(self.pick_dir)
        self.btn_start.clicked.connect(self.start_queue)
        self.btn_pause.clicked.connect(self.toggle_pause)
        self.btn_stop.clicked.connect(self.stop_queue)
        self.btn_open.clicked.connect(self.open_results)
        self.source_language.currentIndexChanged.connect(self.on_source_language_changed)
        self.btn_models.clicked.connect(self.open_models)
        self.btn_colab.clicked.connect(self.open_colab)
        self.btn_settings.clicked.connect(self.open_settings)
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_clear.clicked.connect(self.clear_finished)
        self.btn_clear_all.clicked.connect(self.clear_all)
        self.btn_retry.clicked.connect(self.retry_failed)
        self.btn_up.clicked.connect(lambda: self.move_selected(-1))
        self.btn_down.clicked.connect(lambda: self.move_selected(1))
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.restore_queue()

    # ------------------------------------------------------------ 日志 ----

    def attach_stream_bridge(self, bridge: StreamBridge) -> None:
        self._stream_bridge = bridge
        bridge.flush_ready.connect(self._schedule_log_flush)

    def _schedule_log_flush(self) -> None:
        timer = getattr(self, "_log_flush_timer", None)
        if timer is not None and not timer.isActive():
            timer.start()

    def _flush_stream_bridge(self) -> None:
        bridge = getattr(self, "_stream_bridge", None)
        if bridge is None:
            return
        chunk = bridge.drain()
        if chunk:
            self.append_log(chunk)

    def append_log(self, text: str) -> None:
        lines = [
            line.rstrip()
            for line in str(text).replace("\r", "\n").splitlines()
            if line.strip()
        ]
        if lines:
            self.log_view.appendPlainText("\n".join(lines))

    # ------------------------------------------------------------ 入队 ----

    def pick_files(self) -> None:
        from app.ingest import dialog_filter

        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频/音频", str(Path.home()), dialog_filter(),
        )
        if files:
            self.add_paths(files)

    def pick_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "选择文件夹", str(Path.home()))
        if directory:
            self.add_paths([directory])

    def add_paths(self, paths) -> None:
        from app import task_queue as queue_mod
        from app.ingest import expand_paths

        # 「源文件旁已有同名 .srt 就跳过」：只影响新入队，不动已在队列里的任务
        skip_with_subtitle = bool(
            load_key_or("subtitle.skip_if_source_has_subtitle", False))
        skipped: list = []
        found = expand_paths(
            paths, skip_with_subtitle=skip_with_subtitle, skipped=skipped)
        if skipped:
            self.append_log(
                f"已跳过 {len(skipped)} 个已有同名字幕的视频"
                f"（subtitle.skip_if_source_has_subtitle = true）：")
            for path in skipped[:10]:
                self.append_log(f"  · {Path(path).name}")
            if len(skipped) > 10:
                self.append_log(f"  … 另有 {len(skipped) - 10} 个")
        if not found:
            if skipped:
                QMessageBox.information(
                    self, "都已有字幕，已跳过",
                    f"找到的 {len(skipped)} 个视频旁边都有同名 .srt，按设置已全部跳过。\n"
                    "如需处理它们，请在「设置」里关闭「已有字幕的视频跳过」。")
            else:
                QMessageBox.information(
                    self, "没有可处理的文件", "拖入的内容里没有受支持的视频/音频格式。")
            return
        existing = {str(Path(item.path)) for item in self.items}
        added = 0
        added_paths = []
        for path in found:
            if str(path) in existing:
                continue
            self.items.append(queue_mod.QueueItem(path=str(path)))
            existing.add(str(path))
            added += 1
            added_paths.append(str(path))
        if added:
            # 队列不再处于“上一批已结束”的状态，清掉旧的完成/预计完成记录
            self._actual_finished_at = 0.0
            self._predicted_finish_at = 0.0
        self.rebuild_table()
        self.persist_queue()
        if added_paths:
            # 新增视频：后台探测时长并按历史数据算一次预计耗时
            self.duration_worker.schedule(added_paths)
        message = f"已加入 {added} 个任务，共 {len(self.items)} 个"
        if skipped:
            message += f"；跳过 {len(skipped)} 个已有字幕的视频"
        self.statusBar().showMessage(message)

    # ------------------------------------------------------------ 队列表格 ----

    def restore_queue(self) -> None:
        from app import task_queue as queue_mod

        try:
            restored, meta = queue_mod.load_queue_state()
        except Exception:
            restored, meta = [], {}
        self._actual_finished_at = float(meta.get("finished_at") or 0)
        self._predicted_finish_at = float(meta.get("estimated_finish_at") or 0)
        if restored:
            self.items = restored
            self.rebuild_table()
            self.append_log(f"已恢复上次队列：{len(restored)} 个任务（不会自动开始）")
            # 旧队列没有时长/估算字段：补算缺失项（已有结果的直接读 task.json）
            self._schedule_estimates(self.items, only_missing=True)

    def _schedule_persist_queue(self) -> None:
        timer = getattr(self, "_persist_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._persist_queue_async()

    def _persist_queue_async(self) -> None:
        from app import task_queue as queue_mod

        timer = getattr(self, "_persist_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        if getattr(self.persist_queue, "__func__", None) is not MainWindow.persist_queue:
            self.persist_queue()
            return
        try:
            payload = queue_mod.build_queue_payload(
                self.items,
                finished_at=self._actual_finished_at or None,
                estimated_finish_at=self._predicted_finish_at or None,
            )
            worker = getattr(self, "_persist_worker", None)
            if worker is not None:
                worker.enqueue(payload)
            else:
                queue_mod.save_queue_payload(payload)
        except Exception as error:  # noqa: BLE001 - 持久化失败不能影响处理
            self.append_log(f"⚠️ 队列保存失败：{type(error).__name__}: {error}")

    def persist_queue(self) -> None:
        from app import task_queue as queue_mod

        timer = getattr(self, "_persist_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        worker = getattr(self, "_persist_worker", None)
        if worker is not None:
            worker.clear_pending_and_wait_inflight()
        try:
            queue_mod.save_queue(
                self.items,
                finished_at=self._actual_finished_at or None,
                estimated_finish_at=self._predicted_finish_at or None)
        except Exception as error:  # noqa: BLE001 - 持久化失败不能影响处理
            self.append_log(f"⚠️ 队列保存失败：{type(error).__name__}: {error}")

    def _duration_text(self, item) -> str:
        if item.duration > 0:
            return format_duration(item.duration)
        from app import task_queue as queue_mod

        if (not item.estimate_ready
                and item.status in (queue_mod.PENDING, queue_mod.RUNNING, queue_mod.PAUSED)):
            return "…"
        return "-"

    def _speed_text(self, item) -> str:
        if item.duration > 0 and item.seconds > 0:
            return f"{item.duration / item.seconds:.2f}×"
        return "-"

    def _estimate_text(self, item) -> str:
        if item.estimate > 0:
            return f"≈{format_duration(item.estimate)}"
        from app import task_queue as queue_mod

        if (not item.estimate_ready
                and item.status in (queue_mod.PENDING, queue_mod.RUNNING, queue_mod.PAUSED)):
            return "计算中…"
        return "-"

    def _speed_tooltip(self, item) -> str:
        if item.duration > 0 and item.seconds > 0:
            return (f"视频 {format_duration(item.duration)} ÷ 处理 {format_duration(item.seconds)}"
                    f" = {item.duration / item.seconds:.2f}×\n"
                    "1.00× = 实时；越大处理越快")
        return "处理完成后显示（视频时长 ÷ 处理耗时）"

    def _estimate_tooltip(self, item) -> str:
        lines = [item.estimate_note] if item.estimate_note else []
        if item.seconds and item.duration:
            lines.append(f"实际：{format_duration(item.seconds)}"
                         f"（视频 {format_duration(item.duration)}）")
        return "\n".join(lines) or "正在计算预计处理时长…"

    @staticmethod
    def _default_progress_value(status: str) -> int:
        from app import task_queue as queue_mod

        if status in (queue_mod.DONE, queue_mod.SKIPPED):
            return 100
        if status == queue_mod.ASR_ONLY:
            return 25
        return 0

    @staticmethod
    def _apply_status_style(cell: QTableWidgetItem, status: str) -> None:
        from app import task_queue as queue_mod

        if status == queue_mod.WAITING_BALANCE:
            cell.setForeground(QColor("#b45309"))
        elif status == queue_mod.ASR_ONLY:
            cell.setForeground(QColor("#0f766e"))
        else:
            if cell.data(Qt.ItemDataRole.ForegroundRole) is not None:
                cell.setData(Qt.ItemDataRole.ForegroundRole, None)

    @staticmethod
    def _set_cell_text(cell: QTableWidgetItem | None, text: str) -> None:
        if cell is not None and cell.text() != text:
            cell.setText(text)

    @staticmethod
    def _set_cell_tooltip(cell: QTableWidgetItem | None, tooltip: str) -> None:
        if cell is not None and cell.toolTip() != tooltip:
            cell.setToolTip(tooltip)

    def _row_progress(self, row: int) -> int:
        if row < 0 or row >= self.table.rowCount():
            return 0
        cell = self.table.item(row, 3)
        if cell is None:
            return 0
        raw = cell.data(PROGRESS_ROLE)
        if raw is None:
            return 0
        try:
            return max(0, min(100, int(raw)))
        except (TypeError, ValueError):
            return 0

    def _set_row_progress(self, row: int, value: int) -> None:
        if row < 0 or row >= self.table.rowCount():
            return
        clamped = max(0, min(100, int(value)))
        cell = self.table.item(row, 3)
        if cell is None:
            cell = QTableWidgetItem()
            cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.setData(PROGRESS_ROLE, clamped)
            self.table.setItem(row, 3, cell)
            return
        if cell.data(PROGRESS_ROLE) != clamped:
            cell.setData(PROGRESS_ROLE, clamped)

    def _populate_row(self, row: int, item) -> None:
        from app import task_queue as queue_mod

        name = Path(item.path).name or item.path
        name_item = QTableWidgetItem(name)
        name_item.setToolTip(item.path)
        self.table.setItem(row, 0, name_item)

        duration_item = QTableWidgetItem(self._duration_text(item))
        duration_item.setToolTip(item.path)
        self.table.setItem(row, 1, duration_item)

        status_item = QTableWidgetItem(queue_mod.STATUS_LABELS.get(item.status, item.status))
        self._apply_status_style(status_item, item.status)
        if item.result_dir:
            status_item.setToolTip(f"{item.error}\n{item.result_dir}".strip())
        elif item.error:
            status_item.setToolTip(item.error)
        self.table.setItem(row, 2, status_item)

        progress_item = QTableWidgetItem()
        progress_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        progress_item.setData(PROGRESS_ROLE, self._default_progress_value(item.status))
        self.table.setItem(row, 3, progress_item)

        self.table.setItem(row, 4, QTableWidgetItem(
            format_duration(item.seconds) if item.seconds else "-"))

        speed_item = QTableWidgetItem(self._speed_text(item))
        speed_item.setToolTip(self._speed_tooltip(item))
        self.table.setItem(row, 5, speed_item)

        estimate_item = QTableWidgetItem(self._estimate_text(item))
        estimate_item.setToolTip(self._estimate_tooltip(item))
        self.table.setItem(row, 6, estimate_item)

        self.table.setItem(row, 7, QTableWidgetItem(
            f"{item.amount:.3f} 元" if item.amount else "-"))

    def _append_row(self, item, *, update_summary: bool = True) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        self._populate_row(row, item)
        self._path_to_row[item.path] = row
        if update_summary:
            self.update_queue_summary()

    def _update_duration_cell(self, row: int) -> None:
        if row < 0 or row >= len(self.items) or row >= self.table.rowCount():
            return
        item = self.items[row]
        cell = self.table.item(row, 1)
        self._set_cell_text(cell, self._duration_text(item))
        self._set_cell_tooltip(cell, item.path)

    def _update_speed_cell(self, row: int) -> None:
        if row < 0 or row >= len(self.items) or row >= self.table.rowCount():
            return
        item = self.items[row]
        cell = self.table.item(row, 5)
        self._set_cell_text(cell, self._speed_text(item))
        self._set_cell_tooltip(cell, self._speed_tooltip(item))

    def _update_estimate_cell(self, row: int) -> None:
        if row < 0 or row >= len(self.items) or row >= self.table.rowCount():
            return
        item = self.items[row]
        cell = self.table.item(row, 6)
        self._set_cell_text(cell, self._estimate_text(item))
        self._set_cell_tooltip(cell, self._estimate_tooltip(item))

    def _rebuild_path_index(self) -> None:
        self._path_to_row = {item.path: index for index, item in enumerate(self.items)}

    def _row_for_path(self, path: str) -> int:
        row = self._path_to_row.get(path, -1)
        if 0 <= row < len(self.items) and self.items[row].path == path:
            return row
        self._rebuild_path_index()
        return self._path_to_row.get(path, -1)

    def rebuild_table(self) -> None:
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(self.items))
            for row, item in enumerate(self.items):
                self._populate_row(row, item)
            self._rebuild_path_index()
        finally:
            self.table.setUpdatesEnabled(True)
        self.update_queue_summary()

    def _refresh_row_cells(self, row: int, *, reset_progress: bool = False) -> None:
        if row < 0 or row >= len(self.items) or row >= self.table.rowCount():
            return
        item = self.items[row]
        self._refresh_status_cell(row)
        self._update_duration_cell(row)
        self._update_speed_cell(row)
        self._update_estimate_cell(row)
        if reset_progress:
            self._set_row_progress(row, self._default_progress_value(item.status))

    def _refresh_status_cell(self, row: int) -> None:
        """按 item.status 重画状态列（保留 tooltip 里的错误/结果目录）。"""
        from app import task_queue as queue_mod

        if row < 0 or row >= len(self.items) or row >= self.table.rowCount():
            return
        cell = self.table.item(row, 2)
        if cell is None:
            return
        item = self.items[row]
        self._set_cell_text(cell, queue_mod.STATUS_LABELS.get(item.status, item.status))
        self._apply_status_style(cell, item.status)
        if item.result_dir:
            self._set_cell_tooltip(cell, f"{item.error}\n{item.result_dir}".strip())
        else:
            self._set_cell_tooltip(cell, item.error)

    def _set_item_status(self, row: int, status: str) -> None:
        if row < 0 or row >= len(self.items):
            return
        if self.items[row].status != status:
            self.items[row].status = status
        self._refresh_status_cell(row)

    def _set_queue_paused(self, paused: bool) -> None:
        """整批暂停/继续：把列表里所有还没结束的项一起改状态。

        暂停时「排队中」的项也显示「已暂停」，恢复时回到「排队中」；正在跑的
        那一项恢复成「运行中」，不会重新排队。
        """
        from app import task_queue as queue_mod

        worker = self.worker
        current = worker.current_index if worker is not None else -1
        self.table.setUpdatesEnabled(False)
        try:
            for row, item in enumerate(self.items):
                if paused:
                    if item.status in (queue_mod.PENDING, queue_mod.RUNNING):
                        self._set_item_status(row, queue_mod.PAUSED)
                elif item.status == queue_mod.PAUSED:
                    self._set_item_status(
                        row, queue_mod.RUNNING if row == current else queue_mod.PENDING)
        finally:
            self.table.setUpdatesEnabled(True)
        self.update_queue_summary()
        self._persist_queue_async()

    def _normalize_queue_statuses(self) -> None:
        """队列线程结束后不留「运行中/已暂停」：没有线程跑它们，就该回到排队中。"""
        from app import task_queue as queue_mod

        changed = False
        self.table.setUpdatesEnabled(False)
        try:
            for row, item in enumerate(self.items):
                if item.status in (queue_mod.PAUSED, queue_mod.RUNNING):
                    item.status = queue_mod.PENDING
                    self._refresh_status_cell(row)
                    changed = True
        finally:
            self.table.setUpdatesEnabled(True)
        if changed:
            self.update_queue_summary()

    def _selected_row(self) -> int:
        return self.table.currentRow()

    def _selected_rows(self) -> list[int]:
        """所有选中的行（升序）；没有选区时退回光标所在行。"""
        model = self.table.selectionModel()
        rows = sorted({index.row() for index in model.selectedRows()}) if model else []
        if not rows:
            current = self.table.currentRow()
            rows = [current] if current >= 0 else []
        return rows

    def remove_selected(self) -> None:
        """删除所有选中行（支持 Ctrl/Shift 多选）。"""
        rows = self._selected_rows()
        if not rows:
            return
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "正在处理", "先停止当前任务再修改队列。")
            return
        removed = 0
        for row in sorted(rows, reverse=True):
            if 0 <= row < len(self.items):
                del self.items[row]
                removed += 1
        if not removed:
            return
        self.table.clearSelection()
        self.rebuild_table()
        self.persist_queue()
        self.statusBar().showMessage(f"已删除 {removed} 个任务")

    def clear_finished(self) -> None:
        from app import task_queue as queue_mod

        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "正在处理", "先停止当前任务再修改队列。")
            return
        before = len(self.items)
        self.items = [item for item in self.items
                      if item.status not in (queue_mod.DONE, queue_mod.SKIPPED)]
        self.rebuild_table()
        self.persist_queue()
        self.statusBar().showMessage(f"已清空 {before - len(self.items)} 个已完成任务")

    def clear_all(self) -> None:
        """清空整个队列（含未开始、已完成、失败/停止的任务）；不删 `results/` 里的归档。"""
        from app import task_queue as queue_mod

        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "正在处理", "先停止当前任务再清空列表。")
            return
        if not self.items:
            self.statusBar().showMessage("队列已经是空的")
            return
        pending = sum(1 for item in self.items if item.status == queue_mod.PENDING)
        done = sum(1 for item in self.items if item.status == queue_mod.DONE)
        skipped = sum(1 for item in self.items if item.status == queue_mod.SKIPPED)
        asr_only = sum(1 for item in self.items if item.status == queue_mod.ASR_ONLY)
        waiting_balance = sum(1 for item in self.items if item.status == queue_mod.WAITING_BALANCE)
        failed = sum(1 for item in self.items
                     if item.status in (queue_mod.FAILED, queue_mod.STOPPED))
        parts = [f"未开始 {pending}", f"已完成 {done}", f"已跳过 {skipped}"]
        if asr_only:
            parts.append(f"仅完成ASR {asr_only}")
        if waiting_balance:
            parts.append(f"余额不足 {waiting_balance}")
        parts.append(f"失败或停止 {failed}")
        answer = QMessageBox.question(
            self, "清空列表",
            f"将移除队列中的 {len(self.items)} 个任务"
            f"（{' / '.join(parts)}）。\n"
            "已归档的结果文件不会被删除。确定清空吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        removed = len(self.items)
        self.items = []
        self._actual_finished_at = 0.0
        self._predicted_finish_at = 0.0
        self.rebuild_table()
        self.persist_queue()
        self.statusBar().showMessage(f"已清空列表（{removed} 个任务）")

    def retry_failed(self) -> None:
        from app import task_queue as queue_mod

        retry_statuses = (
            queue_mod.FAILED, queue_mod.STOPPED, queue_mod.PAUSED,
            queue_mod.WAITING_BALANCE,
        )
        retried_rows: list[int] = []
        if any(item.status in retry_statuses for item in self.items):
            self._actual_finished_at = 0.0
            self._predicted_finish_at = 0.0
        for row, item in enumerate(self.items):
            if item.status in retry_statuses:
                item.status = queue_mod.PENDING
                item.error = ""
                retried_rows.append(row)
        if retried_rows:
            if self.table.rowCount() == len(self.items):
                self.table.setUpdatesEnabled(False)
                try:
                    for row in retried_rows:
                        self._refresh_row_cells(row, reset_progress=True)
                finally:
                    self.table.setUpdatesEnabled(True)
                self.update_queue_summary()
            else:
                self.rebuild_table()
            self._persist_queue_async()
            self.statusBar().showMessage(f"已把 {len(retried_rows)} 个任务重新排队")

    def move_selected(self, delta: int) -> None:
        row = self._selected_row()
        target = row + delta
        if row < 0 or target < 0 or target >= len(self.items):
            return
        if self.worker is not None and self.worker.isRunning():
            return
        self.items[row], self.items[target] = self.items[target], self.items[row]
        self.rebuild_table()
        self.table.selectRow(target)
        self.persist_queue()

    def show_row_menu(self, position) -> None:
        row = self.table.rowAt(position.y())
        if row < 0:
            return
        # 右键落在已选中的行上时保留多选，让「删除」一次删掉所有选中项
        if row not in self._selected_rows():
            self.table.selectRow(row)
        menu = QMenu(self)
        open_dir = QAction("打开结果文件夹", self)
        open_dir.triggered.connect(lambda: self.open_row_result(row))
        open_video = QAction("打开成片", self)
        open_video.triggered.connect(lambda: self.open_row_file(row, "video"))
        open_srt = QAction("打开字幕", self)
        open_srt.triggered.connect(lambda: self.open_row_file(row, "srt"))
        cost = QAction("费用明细…", self)
        cost.setToolTip("查看该视频逐阶段、逐次调用的费用（读取 results 里的台账）")
        cost.triggered.connect(lambda: self.show_row_cost(row))
        redub = QAction("重新配音…", self)
        redub.setEnabled(bool(self.items[row].result_dir)
                         and Path(self.items[row].result_dir).is_dir())
        redub.triggered.connect(lambda: self.redub_row(row))
        remove = QAction("删除", self)
        remove.triggered.connect(self.remove_selected)
        retry = QAction("重试", self)
        retry.triggered.connect(self.retry_failed)
        up = QAction("上移", self)
        up.triggered.connect(lambda: self.move_selected(-1))
        down = QAction("下移", self)
        down.triggered.connect(lambda: self.move_selected(1))
        for action in (open_dir, open_video, open_srt, cost):
            menu.addAction(action)
        menu.addSeparator()
        for action in (redub, remove, retry, up, down):
            menu.addAction(action)
        menu.exec(self.table.viewport().mapToGlobal(position))

    def show_row_cost(self, row: int) -> None:
        """右键「费用明细…」：读取该行结果目录里归档的台账并展示。"""
        from app.cost_dialog import CostDialog

        if row < 0 or row >= len(self.items):
            return
        item = self.items[row]
        video = Path(item.path).name if item.path else ""
        dialog = CostDialog(
            self,
            Path(item.result_dir) if item.result_dir else None,
            video=video,
            amount=float(item.amount or 0.0),
            seconds=float(item.seconds or 0.0),
        )
        self._cost_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._cost_dialog = None

    def redub_row(self, row: int) -> None:
        """按结果目录里的既有字幕重新合成配音，不重新转录/翻译。"""
        from app import engine, task_queue as queue_mod
        from app.redub_dialog import ReDubDialog
        from core.config_utils import load_key_or
        from core.dubbing.timeline import default_subtitle

        if row < 0 or row >= len(self.items):
            return
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "任务运行中", "请等待当前任务结束后再重新配音。")
            return
        item = self.items[row]
        result_dir = Path(item.result_dir) if item.result_dir else None
        if result_dir is None or not result_dir.is_dir():
            QMessageBox.warning(self, "没有结果目录", "这个条目还没有归档结果，无法重新配音。")
            return
        candidate = default_subtitle(result_dir)
        if candidate is None:
            QMessageBox.warning(self, "没有字幕", "结果目录里没有找到 trans.srt 或其他字幕文件。")
            return
        source = Path(item.path) if item.path else None
        if source is None or not source.is_file():
            metadata = result_dir / "details" / "task.json"
            if metadata.is_file():
                try:
                    import json

                    source = Path(json.loads(metadata.read_text(encoding="utf-8")).get("source", ""))
                except Exception:  # noqa: BLE001
                    source = None
        if source is None or not source.is_file():
            videos = sorted((result_dir / "details").glob("*.mp4"),
                            key=lambda path: path.stat().st_mtime, reverse=True)
            source = videos[0] if videos else None
        if not load_key_or("dubbing.enabled", False):
            QMessageBox.warning(self, "配音未启用", "请先在「配音设置」里启用生成配音。")
            return
        dialog = ReDubDialog(self, source, result_dir, candidate)
        if dialog.exec() != QDialog.Accepted:
            return
        if dialog.subtitle_path is None or dialog.video_path is None:
            return
        self._redub_row = row
        self._redub_previous_status = item.status
        self.log_view.clear()
        self.append_log(f"重新配音：{dialog.video_path.name} ← {dialog.subtitle_path}")
        self._mark_colab_busy_if_enabled()
        task = partial(
            engine.run_dubbing_task,
            subtitle_path=str(dialog.subtitle_path),
            result_dir=str(result_dir),
        )
        self._end_run()
        self.worker = QueueWorker([(row, str(dialog.video_path))], self, task=task)
        self.worker.log.connect(self.append_log)
        self.worker.updated.connect(self.on_task_update)
        self.worker.done.connect(self.on_all_done)
        self.worker.start()
        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_stop.setEnabled(True)
        self.btn_pause.setText("暂停")

    def open_row_result(self, row) -> None:
        if row < 0 or row >= len(self.items):
            return
        item = self.items[row]
        if item.result_dir and Path(item.result_dir).is_dir():
            self._open_path(Path(item.result_dir))
            return
        self._open_path(Path(item.path).parent)

    def open_row_file(self, row, kind: str) -> None:
        if row < 0 or row >= len(self.items):
            return
        item = self.items[row]
        base = Path(item.result_dir) if item.result_dir else None
        candidate = None
        if base and base.is_dir():
            if kind == "video":
                candidates = [path for path in list((base / "details").glob("*.mp4"))
                              + list(base.glob("*.mp4"))
                              if not path.name.endswith(".prev.mp4")]
                candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
                for path in (base / "details" / "output_sub.mp4", base / "output_sub.mp4"):
                    if path.is_file() and path not in candidates:
                        candidates.append(path)
                for path in candidates:
                    if path.is_file():
                        candidate = path
                        break
            else:
                # 新归档顶层只有“视频同名”的双语字幕；旧归档退回 trans_src.srt
                top = sorted(p for p in base.glob("*.srt")
                             if p.name not in ("src.srt", "trans.srt", "src_trans.srt"))
                if top:
                    candidate = top[0]
                elif (base / "trans_src.srt").is_file():
                    candidate = base / "trans_src.srt"
                else:
                    candidate = base / "details" / "trans_src.srt"
        if candidate and candidate.is_file():
            self._open_path(candidate)
            return
        if (kind == "video" and item.path and Path(item.path).is_file()
                and load_key_or("dubbing.enabled", False)
                and load_key_or("dubbing.overwrite_source", False)):
            # 直接写回原视频时结果目录不存成片，直接打开源视频
            self._open_path(Path(item.path))
            return
        self.statusBar().showMessage(f"还没有{'成片' if kind == 'video' else '字幕'}（任务未完成或未归档）")

    def _open_path(self, path: Path) -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # noqa: S606
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(path)])
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "打开失败", str(error))

    # ------------------------------------------------------------ 运行 ----

    def start_queue(self) -> None:
        from app import task_queue as queue_mod

        if self.worker is not None and self.worker.isRunning():
            return
        self._close_balance_dialog()
        # 「开始」会从被中断的地方继续：排队中 + 上次暂停/停止/余额不足/仅ASR 留下的项都重新排队，
        # 已完成的不重跑；失败项仍要用户显式「重试失败」。
        runnable = []
        reset_rows: list[int] = []
        for index, item in enumerate(self.items):
            if item.status in (
                queue_mod.PENDING, queue_mod.STOPPED, queue_mod.PAUSED,
                queue_mod.WAITING_BALANCE, queue_mod.ASR_ONLY,
            ):
                if item.status != queue_mod.PENDING:
                    item.status = queue_mod.PENDING
                    item.error = ""
                    reset_rows.append(index)
                runnable.append((index, item.path))
        if not runnable:
            QMessageBox.information(self, "没有待处理任务", "队列里只有已完成/失败任务；可先「重试失败」或拖入新文件。")
            return
        self._end_run()
        self._predicted_finish_at = 0.0
        self._actual_finished_at = 0.0
        self.log_view.clear()
        if self.table.rowCount() == len(self.items):
            self.table.setUpdatesEnabled(False)
            try:
                for row in reset_rows:
                    self._refresh_row_cells(row, reset_progress=True)
            finally:
                self.table.setUpdatesEnabled(True)
            self.update_queue_summary()
        else:
            self.rebuild_table()
        self._invalidate_profile_cache()
        self._mark_colab_busy_if_enabled()
        self.worker = QueueWorker(runnable, self)
        self.worker.log.connect(self.append_log)
        self.worker.updated.connect(self.on_task_update)
        self.worker.balance_insufficient.connect(self.on_balance_insufficient)
        self.worker.done.connect(self.on_all_done)
        self.worker.start()
        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_stop.setEnabled(True)
        self.btn_pause.setText("暂停")
        self.statusBar().showMessage(f"开始处理 {len(runnable)} 个任务")

    def on_task_update(self, index: int, data: dict) -> None:
        from app import task_queue as queue_mod

        if index < 0 or index >= len(self.items) or index >= self.table.rowCount():
            return
        item = self.items[index]
        row = index
        final = False
        status = data.get("status")
        if isinstance(status, str) and status in queue_mod.STATUS_LABELS:
            item.status = status
            cell = self.table.item(row, 2)
            self._set_cell_text(cell, queue_mod.STATUS_LABELS[status])
            self._apply_status_style(cell, status)
            final = status in (queue_mod.DONE, queue_mod.SKIPPED,
                               queue_mod.WAITING_BALANCE, queue_mod.ASR_ONLY,
                               queue_mod.FAILED, queue_mod.STOPPED)
            if status == queue_mod.RUNNING and index != self._redub_row:
                self._begin_run(item)
            if final and item.path == self._run_path:
                self._end_run()
        if "progress" in data:
            self._set_row_progress(row, int(float(data["progress"]) * 100))
        if "subprogress" in data:
            try:
                self._subprogress = float(data.get("subprogress"))
            except (TypeError, ValueError):
                self._subprogress = -1.0
        if "subprogress_meta" in data:
            meta = data.get("subprogress_meta")
            self._subprogress_meta = dict(meta) if isinstance(meta, dict) else {}
        if "step_label" in data:
            self._step_label = str(data.get("step_label") or "")
        if "step_elapsed" in data:
            try:
                self._step_elapsed = max(0.0, float(data.get("step_elapsed") or 0))
            except (TypeError, ValueError):
                self._step_elapsed = 0.0
        if "step_index" in data:
            try:
                self._step_index = int(data.get("step_index"))
            except (TypeError, ValueError):
                self._step_index = -1
        if "total_steps" in data:
            try:
                self._total_steps = int(data.get("total_steps") or 0)
            except (TypeError, ValueError):
                self._total_steps = 0
        if "label" in data and item.status not in (
            queue_mod.PAUSED, queue_mod.WAITING_BALANCE, queue_mod.ASR_ONLY
        ):
            self._set_cell_text(self.table.item(row, 2), str(data["label"]))
        if "elapsed" in data and index != self._redub_row:
            # 重新配音只重跑配音，不能把整条流水线的历史耗时覆盖成几分钟
            item.seconds = float(data["elapsed"])
            self._set_cell_text(self.table.item(row, 4), format_duration(item.seconds))
            self._update_speed_cell(row)
        if "duration" in data:
            duration = float(data["duration"] or 0)
            if duration > 0:
                item.duration = duration
                self._update_duration_cell(row)
                self._update_speed_cell(row)
        if "chars" in data:
            chars = int(data["chars"] or 0)
            if chars > 0:
                item.chars = chars
                item.chars_source = "subtitle"
                # 真实字幕出来了：用实际文本量重新估一次（不等待任务结束）
                if item.duration > 0 and "trans_chars" not in data:
                    self.duration_worker.schedule(
                        [item.path], known_duration=item.duration, known_chars=item.chars,
                        known_trans_chars=item.trans_chars or None,
                        reload_model=False,
                        result_dirs={item.path: item.result_dir}
                        if item.result_dir else None)
        if "trans_chars" in data:
            trans_chars = int(data["trans_chars"] or 0)
            if trans_chars > 0:
                item.trans_chars = trans_chars
                if item.duration > 0:
                    self.duration_worker.schedule(
                        [item.path], known_duration=item.duration,
                        known_chars=item.chars or None,
                        known_trans_chars=trans_chars,
                        reload_model=False,
                        result_dirs={item.path: item.result_dir}
                        if item.result_dir else None)
        if "amount" in data and index != self._redub_row:
            item.amount = float(data["amount"])
            self._set_cell_text(self.table.item(row, 7), f"{item.amount:.3f} 元")
        if "result_dir" in data:
            item.result_dir = str(data["result_dir"] or "")
        if "error" in data:
            item.error = str(data["error"] or "")
        if item.result_dir:
            self._set_cell_tooltip(self.table.item(row, 2), f"{item.error}\n{item.result_dir}".strip())
        elif item.error:
            self._set_cell_tooltip(self.table.item(row, 2), item.error)
        if final and index == self._redub_row:
            # 重新配音失败/中断不应把已完成任务改回失败或已停止，
            # 否则再点「开始」会把整条流水线重跑一遍。
            if (item.status in (queue_mod.FAILED, queue_mod.STOPPED)
                    and self._redub_previous_status == queue_mod.DONE):
                item.status = queue_mod.DONE
                self._set_cell_text(self.table.item(row, 2), queue_mod.STATUS_LABELS[queue_mod.DONE])
                self._set_cell_tooltip(self.table.item(row, 2), f"重新配音中断：{item.error or '已停止'}")
            self._redub_row = -1
            self._redub_previous_status = ""
        if final:
            self.update_queue_summary()
            self._persist_queue_async()
            if item.status == queue_mod.DONE:
                self._on_item_final(row)
        else:
            self._schedule_summary_update()

    def _apply_estimate(self, path: str, info) -> bool:
        """把单条估算结果写回内存模型与表格行；返回是否发生变更。"""
        if not isinstance(info, dict):
            return False
        generation = int(info.get("generation", -1) or 0)
        if generation < self.duration_worker.generation:
            return False  # 设置/历史已经变化，旧代次结果丢弃
        row = self._row_for_path(str(path))
        if row < 0:
            return False
        item = self.items[row]
        if info.get("error"):
            if not item.estimate_ready:
                item.estimate_ready = True
                item.estimate_note = f"估算失败：{info['error']}"
                self._update_estimate_cell(row)
                return True
            return False
        duration = float(info.get("duration") or 0)
        if duration > 0:
            item.duration = duration
            self._update_duration_cell(row)
        chars = int(info.get("chars") or 0)
        chars_source = str(info.get("chars_source") or "")
        # 结果到达顺序不固定：真实字幕 > 归档原文 > 按时长估算。低优先级的结果
        # 只能补时长，不能把已经更准的字数/估算覆盖掉。
        priority = {"known": 3, "subtitle": 3, "archive": 2, "duration": 1, "none": 0}
        if priority.get(chars_source, 0) < priority.get(item.chars_source, 0):
            self._update_speed_cell(row)
            self._update_estimate_cell(row)
            return True
        if chars > 0:
            item.chars = chars
            item.chars_source = chars_source
        trans_chars = int(info.get("trans_chars") or 0)
        if trans_chars > 0:
            item.trans_chars = trans_chars
        stages = info.get("stages")
        if isinstance(stages, dict) and stages:
            item.estimate_stages = dict(stages)
        estimate = float(info.get("estimate") or 0)
        if estimate > 0:
            item.estimate = estimate
            item.estimate_low = float(info.get("low") or 0)
            item.estimate_high = float(info.get("high") or 0)
            item.estimate_note = str(info.get("note") or "")
            item.estimate_ready = True
        elif not item.estimate_ready:
            item.estimate_ready = True
            item.estimate_note = str(info.get("note") or "无法估算该视频")
        self._update_speed_cell(row)
        self._update_estimate_cell(row)
        return True

    def on_estimate_ready(self, path: str, info) -> None:
        """后台估算结果：按路径找行（删除/重排后也不会贴错）。"""
        if self._apply_estimate(path, info):
            self._schedule_persist_queue()
            self._schedule_summary_update()

    def on_estimates_batch(self, batch: list) -> None:
        """批量应用估算结果：一次关闭重绘 + 一次节流摘要刷新，避免信号风暴。"""
        if not batch:
            return
        changed = False
        self.table.setUpdatesEnabled(False)
        try:
            for path, info in batch:
                if self._apply_estimate(path, info):
                    changed = True
        finally:
            self.table.setUpdatesEnabled(True)
        if changed:
            self._schedule_persist_queue()
            self._schedule_summary_update()

    def _schedule_estimates(self, items, *, only_missing: bool = True) -> None:
        paths = []
        result_dirs = {}
        known_durations = {}
        for item in items:
            if only_missing and item.duration > 0 and item.estimate_ready:
                continue
            paths.append(item.path)
            if item.result_dir:
                result_dirs[item.path] = item.result_dir
            if item.duration > 0:
                known_durations[item.path] = item.duration
        if paths:
            self.duration_worker.schedule(
                paths,
                result_dirs=result_dirs,
                known_durations=known_durations,
            )

    def _reestimate_pending(self) -> None:
        """设置或历史变化后，后台重算所有未完成项的预计耗时。"""
        from app import task_queue as queue_mod

        self.duration_worker.bump()
        pending = [item for item in self.items
                   if item.status not in (queue_mod.DONE, queue_mod.SKIPPED)]
        if pending:
            plain_paths = []
            result_dirs = {}
            known_durations = {}
            for item in pending:
                if item.result_dir:
                    result_dirs[item.path] = item.result_dir
                if item.duration > 0:
                    known_durations[item.path] = item.duration
                if item.chars > 0 and item.chars_source in ("subtitle", "known"):
                    self.duration_worker.schedule(
                        [item.path],
                        known_duration=item.duration or None,
                        known_chars=item.chars,
                        known_trans_chars=item.trans_chars or None,
                        reload_model=True,
                        result_dirs={item.path: item.result_dir} if item.result_dir else None,
                    )
                else:
                    plain_paths.append(item.path)
            if plain_paths:
                self.duration_worker.schedule(plain_paths,
                                              reload_model=True,
                                              result_dirs=result_dirs,
                                              known_durations=known_durations)

    def _on_item_final(self, row: int) -> None:
        """一项任务刚完成：历史已更新，重算排队中的项，并刷新本项的真实字数。"""
        from app import task_queue as queue_mod

        if row < 0 or row >= len(self.items):
            return
        self.duration_worker.bump()
        item = self.items[row]
        pending = [entry for entry in self.items
                   if entry.status not in (queue_mod.DONE, queue_mod.SKIPPED)]
        if (item.status == queue_mod.DONE and item.duration > 0
                and item.chars > 0 and item.chars_source == "subtitle"):
            self.duration_worker.schedule(
                [item.path], known_duration=item.duration, known_chars=item.chars,
                known_trans_chars=item.trans_chars or None,
                reload_model=True,
                result_dirs={item.path: item.result_dir} if item.result_dir else None)
        if pending:
            result_dirs = {entry.path: entry.result_dir
                           for entry in pending if entry.result_dir}
            known_durations = {entry.path: entry.duration
                               for entry in pending if entry.duration > 0}
            self.duration_worker.schedule([entry.path for entry in pending],
                                          reload_model=True,
                                          result_dirs=result_dirs,
                                          known_durations=known_durations)

    def _begin_run(self, item) -> None:
        if self._run_path == item.path and self._run_started_at > 0:
            return
        self._run_path = item.path
        self._run_started_at = time.time()
        self._run_paused_total = 0.0
        self._run_paused_since = 0.0
        self._subprogress = -1.0
        self._subprogress_meta: dict = {}
        self._step_label = ""
        self._step_elapsed = 0.0
        self._step_index = -1
        self._total_steps = 0
        # 失败/停止过的条目可能还留着上一次的 seconds；重试开始时先清掉，
        # 否则总计里的“实际耗时 + 本次实时耗时”会重复计算。
        if item.seconds:
            item.seconds = 0.0
            row = self._row_for_path(item.path)
            if row >= 0:
                cell = self.table.item(row, 4)
                if cell is not None:
                    cell.setText("-")
                self._update_speed_cell(row)
        worker = self.worker
        if worker is not None and getattr(worker, "paused", False):
            self._run_paused_since = time.time()

    def _end_run(self) -> None:
        self._run_path = ""
        self._run_started_at = 0.0
        self._run_paused_total = 0.0
        self._run_paused_since = 0.0
        self._subprogress = -1.0
        self._subprogress_meta: dict = {}
        self._step_label = ""
        self._step_elapsed = 0.0
        self._step_index = -1
        self._total_steps = 0

    def _live_elapsed(self) -> float:
        """当前运行项从开始到现在的实际耗时（扣掉暂停时间）。"""
        from app import task_queue as queue_mod

        if not self._run_path or self._run_started_at <= 0:
            return 0.0
        row = self._row_for_path(self._run_path)
        if row < 0:
            return 0.0
        if self.items[row].status not in (queue_mod.RUNNING, queue_mod.PAUSED):
            return 0.0
        now = time.time()
        paused = self._run_paused_total
        if self._run_paused_since:
            paused += now - self._run_paused_since
        return max(0.0, now - self._run_started_at - paused)

    def _current_remaining(self, estimate: float, live: float,
                           progress: float, *,
                           step_elapsed: float = 0.0,
                           step_progress: float = -1.0,
                           is_last_step: bool = False,
                           step_label: str = "",
                           stages: Optional[dict] = None,
                           subprogress_meta: Optional[dict] = None) -> float:
        """当前项剩余耗时：优先使用步骤遥测与分阶段模型，缺失时退回总进度外推。

        1. 配音阶段有 ``subprogress_meta`` 时，区分启动（booting）/滑动窗口合成
           （synthesizing）/后处理（post），避免 Colab 启动等待被线性外推炸表；
        2. 无细进度但有分阶段拆解 ``stages`` 与当前步骤名时，用“当前阶段剩余 + 未开始
           各阶段先验耗时”，避免早期快步骤完成后出现总剩余断崖；
        3. 均未提供时保持与早期接口兼容的兜底估算。
        """
        estimate = max(0.0, float(estimate or 0))
        live = max(0.0, float(live or 0))
        progress = max(0.0, min(1.0, float(progress or 0)))
        step_elapsed = max(0.0, float(step_elapsed or 0))
        step_progress = float(step_progress or -1.0)
        stages = dict(stages) if isinstance(stages, dict) else {}
        meta = dict(subprogress_meta) if isinstance(subprogress_meta, dict) else {}

        # 分支 1：配音实时遥测（区分启动 / 滑动窗口并行吞吐 / 后处理）
        phase = str(meta.get("phase") or "")
        if phase in ("booting", "synthesizing", "post"):
            est_dub_total = max(0.0, float(stages.get("dubbing") or 0.0))
            est_dub_synth = max(0.0, float(stages.get("dubbing_synth") or 0.0))
            est_dub_post = max(0.0, float(stages.get("dubbing_post") or 0.0))
            if phase == "booting":
                if est_dub_total > 0:
                    return max(est_dub_synth + est_dub_post, est_dub_total - step_elapsed)
                if estimate > 0:
                    return max(0.0, estimate - live)
                return 0.0
            if phase == "synthesizing":
                rem_chars = max(0, int(meta.get("remaining_chars") or 0))
                tot_chars = max(1, int(meta.get("total_pending_chars") or 1))
                done_jobs = max(0, int(meta.get("pending_done") or 0))
                recent_rate = float(meta.get("recent_chars_per_sec") or 0.0)
                if est_dub_synth > 0:
                    prior_synth_rem = est_dub_synth * (rem_chars / tot_chars)
                elif 0.02 <= step_progress < 0.999 and step_elapsed > 0:
                    prior_synth_rem = step_elapsed * (1.0 - step_progress) / step_progress
                else:
                    prior_synth_rem = 0.0
                if rem_chars <= 0:
                    synth_rem = 0.0
                elif recent_rate > 0 and done_jobs >= 2:
                    live_synth_rem = rem_chars / recent_rate
                    alpha = min(1.0, done_jobs / 8.0)
                    base_prior = prior_synth_rem if prior_synth_rem > 0 else live_synth_rem
                    synth_rem = alpha * live_synth_rem + (1.0 - alpha) * base_prior
                else:
                    synth_rem = prior_synth_rem
                return max(0.0, synth_rem + est_dub_post)
            # phase == "post"
            post_done = max(0, int(meta.get("post_done") or 0))
            post_total = max(1, int(meta.get("post_total") or 1))
            frac = min(1.0, post_done / post_total)
            if est_dub_post > 0:
                return max(0.0, est_dub_post * (1.0 - frac))
            if post_done > 0 and step_elapsed > 0:
                return max(0.0, step_elapsed * (1.0 - frac) / max(0.05, frac))
            return 10.0

        # 分支 2：无细进度但有分阶段模型与步骤名称
        if stages and step_label:
            label = str(step_label)
            if "转录" in label:
                cur_key = "asr"
            elif any(k in label for k in ("分组", "断句", "术语", "翻译", "切分", "时间轴")):
                cur_key = "translate"
            elif "润色" in label:
                cur_key = "polish"
            elif "压制" in label:
                cur_key = "burn"
            elif "配音" in label:
                cur_key = "dubbing"
            else:
                cur_key = ""
            order = ("asr", "translate", "polish", "burn", "dubbing")
            if cur_key in order:
                idx = order.index(cur_key)
                future_sum = sum(max(0.0, float(stages.get(k) or 0.0)) for k in order[idx + 1:])
                if cur_key == "dubbing" and step_elapsed > 0 and 0.02 <= step_progress <= 1.0:
                    cur_rem = 0.0 if step_progress >= 0.999 else step_elapsed * (1.0 - step_progress) / step_progress
                    return max(0.0, cur_rem + future_sum)
                if cur_key == "translate":
                    tr_est = max(0.0, float(stages.get("translate") or 0.0))
                    if "分组" in label:
                        frac_rem = 0.90
                    elif "术语" in label:
                        frac_rem = 0.75
                    elif "断句" in label:
                        frac_rem = 0.80
                    elif "翻译" in label:
                        frac_rem = 0.50
                    else:
                        frac_rem = 0.15
                    return max(0.0, tr_est * frac_rem + future_sum)
                cur_est = max(0.0, float(stages.get(cur_key) or 0.0))
                if cur_key == "asr":
                    cur_est += max(0.0, float(stages.get("demucs") or 0.0))
                if cur_est > 0:
                    if step_elapsed <= cur_est:
                        cur_rem = cur_est - step_elapsed
                    else:
                        over = step_elapsed - cur_est
                        cur_rem = min(max(over * 0.5, cur_est * 0.15), max(cur_est, 180.0))
                    return max(0.0, cur_rem + future_sum)

        # 分支 3：无 stages / 无 subprogress_meta 的兼容回退
        if (is_last_step and step_elapsed > 0
                and 0.02 <= step_progress <= 1.0):
            if step_progress >= 0.999:
                return 0.0
            return step_elapsed * (1.0 - step_progress) / step_progress
        rate = 0.0
        if progress >= 0.02 and live > 0:
            rate = live * (1.0 - progress) / progress
        if estimate <= 0:
            # 没有预估时只能按实际速率推；限幅避免第一步就爆炸。
            return min(rate, max(live * 2.0, 600.0)) if rate > 0 else 0.0
        rate_cap = max(estimate * 1.5, 600.0)
        rate = min(rate, rate_cap)
        if live >= estimate:
            if rate > 0:
                return rate
            # 进度还没起步但已经超时：按超过程度/原预估的 25% 给一个下限。
            overrun = live - estimate
            return min(max(overrun, estimate * 0.25), max(estimate, 300.0))
        progress_plan = (estimate * (1.0 - progress)
                         if progress >= 0.02 else max(0.0, estimate - live))
        return max(progress_plan, rate)

    @staticmethod
    def _format_clock(timestamp: float, now: float | None = None) -> str:
        if timestamp <= 0:
            return "—"
        moment = time.localtime(timestamp)
        today = time.localtime(now if now is not None else time.time())
        if (moment.tm_year, moment.tm_yday) != (today.tm_year, today.tm_yday):
            return time.strftime("%m-%d %H:%M", moment)
        return time.strftime("%H:%M:%S", moment)

    def _update_queue_totals(self) -> None:
        """列表下方固定汇总：视频总数 + 视频总时长。

        总时长只累加已经探测到 `duration` 的项（ffprobe 或归档 task.json）；
        没探测到的不按 0 计入，而是在后面标出数量，避免总时长看着偏短。
        `estimate_ready=False` 表示还在后台探测，否则就是没读到（坏文件/无时长信息）。
        """
        from app import task_queue as queue_mod

        total_duration = 0.0
        known = 0
        pending = 0
        counts: dict[str, int] = {}
        for item in self.items:
            counts[item.status] = counts.get(item.status, 0) + 1
            duration = float(item.duration or 0)
            if duration > 0:
                total_duration += duration
                known += 1
            elif not item.estimate_ready:
                pending += 1
        unknown = len(self.items) - known
        text = (f"视频总数 {len(self.items)} 个    "
                f"视频总时长 {format_duration(total_duration)}")
        if unknown:
            if pending == unknown:
                text += f"（{unknown} 项时长待探测）"
            elif pending:
                text += f"（{unknown} 项时长未计入，其中 {pending} 项待探测）"
            else:
                text += f"（{unknown} 项时长未知，未计入）"
        self.queue_totals.setText(text)
        state_text = " · ".join(
            f"{label} {counts[status]}"
            for status, label in queue_mod.STATUS_LABELS.items() if counts.get(status))
        tips = [
            f"队列共 {len(self.items)} 个视频",
            "视频总时长 = 各视频源时长（ffprobe / 归档 task.json）之和，不是处理耗时",
            f"状态分布：{state_text}",
        ]
        if unknown:
            tips.append(f"{unknown} 项没读到时长，暂未计入总时长")
        self.queue_totals.setToolTip("\n".join(tips))
        self.queue_totals.setVisible(True)

    def _invalidate_profile_cache(self) -> None:
        self._cached_profile = None
        self._cached_profile_at = 0.0

    def _get_cached_profile(self) -> dict:
        now = time.monotonic()
        if self._cached_profile is not None and (now - self._cached_profile_at) < 2.0:
            return self._cached_profile
        from app import duration_estimate

        profile = duration_estimate.current_profile()
        self._cached_profile = profile
        self._cached_profile_at = now
        return profile

    def _schedule_summary_update(self) -> None:
        self._summary_dirty = True
        timer = getattr(self, "_summary_coalesce_timer", None)
        if timer is not None:
            if not timer.isActive():
                timer.start()
        else:
            self.update_queue_summary()

    def _on_summary_tick(self) -> None:
        worker = self.worker
        running = bool(worker is not None and worker.isRunning())
        if not running and not self._summary_dirty:
            self._refresh_colab_status_bar()
            return
        self.update_queue_summary()

    def update_queue_summary(self) -> None:
        from app import task_queue as queue_mod

        coalesce = getattr(self, "_summary_coalesce_timer", None)
        if coalesce is not None and coalesce.isActive():
            coalesce.stop()
        self._summary_dirty = False
        self._refresh_colab_status_bar()
        if not self.items:
            self.queue_totals.setVisible(False)
            self.queue_summary.setVisible(False)
            return
        self._update_queue_totals()
        now = time.time()
        live = self._live_elapsed()

        # 先找到当前项及其实际进度；后面按它校正剩余时间。
        current_item = None
        current_progress = 0.0
        if self._run_path:
            run_index = self._row_for_path(self._run_path)
            if 0 <= run_index < len(self.items):
                candidate = self.items[run_index]
                if candidate.status in (queue_mod.RUNNING, queue_mod.PAUSED):
                    current_item = candidate
                    if run_index < self.table.rowCount():
                        current_progress = max(0.0, min(1.0, self._row_progress(run_index) / 100.0))
        current_estimate = float(current_item.estimate or 0) if current_item else 0.0
        current_stages = dict(getattr(current_item, "estimate_stages", None) or {}) if current_item else {}
        is_last_step = (self._step_index >= 0 and self._total_steps > 0
                        and self._step_index == self._total_steps - 1)
        current_remaining = (self._current_remaining(
            current_estimate, live, current_progress,
            step_elapsed=self._step_elapsed,
            step_progress=self._subprogress,
            is_last_step=is_last_step,
            step_label=self._step_label,
            stages=current_stages,
            subprogress_meta=self._subprogress_meta) if current_item else 0.0)

        # 双向稳态速度校正：只用已进入稳态的数据校正后续项的稳态部分（不把冷启动放大）。
        pace_factor = 1.0
        meta = self._subprogress_meta or {}
        in_steady_dub = (meta.get("phase") == "synthesizing" and int(meta.get("pending_done") or 0) >= 6)
        in_steady_general = (current_progress >= 0.25 and meta.get("phase") != "booting")
        if current_item is not None and current_estimate > 0 and (in_steady_dub or in_steady_general):
            projected = live + current_remaining
            raw_pace = projected / current_estimate
            if abs(raw_pace - 1.0) >= 0.10:
                pace_factor = min(2.2, max(0.45, raw_pace))

        # 队列级 Colab 热复用判定：若 Colab 已开启但当前池中无足够热实例，
        # 仅第一个未完成任务计入冷启动，后续排队任务自动按热复用计算。
        from app import duration_estimate

        try:
            cur_profile = self._get_cached_profile()
            warm_slots = duration_estimate.live_colab_warm_slots(cur_profile)
        except Exception:
            cur_profile = {}
            warm_slots = 0
        colab_active = bool(cur_profile.get("dubbing")) and str(
            cur_profile.get("dubbing_execution_mode") or "local"
        ).lower() in ("hybrid", "colab_only")
        colab_needed = int(cur_profile.get("colab_instance_count") or 1)
        cold_slot_consumed = (not colab_active) or (warm_slots >= colab_needed) or (current_item is not None)

        progress_values = []
        total_amount = 0.0
        total_seconds = 0.0
        estimated_total = 0.0
        remaining = 0.0
        unknown = 0
        for index, item in enumerate(self.items):
            total_amount += float(item.amount or 0)
            total_seconds += float(item.seconds or 0)
            is_current = (current_item is not None and item.path == current_item.path
                          and item.status in (queue_mod.RUNNING, queue_mod.PAUSED))
            if item.status in (queue_mod.DONE, queue_mod.SKIPPED, queue_mod.FAILED):
                # 已完成/已跳过/失败的任务没有“未来耗时”，预计总耗时用实际值。
                estimated_total += float(item.seconds or 0)
            elif is_current:
                estimated_total += live + current_remaining
                remaining += current_remaining
                if current_estimate <= 0:
                    unknown += 1
            else:
                estimate = float(item.estimate or 0)
                if estimate <= 0:
                    unknown += 1
                else:
                    stages = getattr(item, "estimate_stages", None)
                    if isinstance(stages, dict) and stages and colab_active:
                        if not cold_slot_consumed:
                            base_est = float(stages.get("seconds_cold") or estimate)
                            cold_slot_consumed = True
                        else:
                            base_est = float(stages.get("seconds_warm") or estimate)
                    else:
                        base_est = estimate
                    adjusted = base_est * pace_factor
                    estimated_total += adjusted
                    remaining += adjusted
            if item.status in (queue_mod.DONE, queue_mod.SKIPPED):
                progress_values.append(100.0)
            elif item.status in (queue_mod.RUNNING, queue_mod.PAUSED) \
                    and index < self.table.rowCount():
                progress_values.append(float(self._row_progress(index)))
            else:
                progress_values.append(0.0)
        total_seconds += live
        average = sum(progress_values) / len(progress_values) if progress_values else 0.0
        all_finished = all(
            item.status in (queue_mod.DONE, queue_mod.SKIPPED, queue_mod.FAILED)
            for item in self.items)
        worker = self.worker
        paused = (bool(worker is not None and worker.isRunning()
                       and getattr(worker, "paused", False))
                  or any(item.status == queue_mod.PAUSED for item in self.items))
        actual_text = ""
        if all_finished:
            # 结束后不再用 “—” 覆盖最后一次预测；实际完成时间用于回看偏差。
            if self._actual_finished_at <= 0:
                self._actual_finished_at = now
            if self._predicted_finish_at > 0:
                eta_text = self._format_clock(self._predicted_finish_at, now)
            elif unknown:
                eta_text = "待估算"
            else:
                eta_text = "—"
            actual_text = self._format_clock(self._actual_finished_at, now)
            if self._predicted_finish_at > 0:
                pred_day = time.localtime(self._predicted_finish_at)[:3]
                actual_day = time.localtime(self._actual_finished_at)[:3]
                if pred_day != actual_day:
                    # 跨天时两边都带日期，避免“预计 23:58 / 完成 00:00”看着像倒退
                    eta_text = time.strftime(
                        "%m-%d %H:%M", time.localtime(self._predicted_finish_at))
                    actual_text = time.strftime(
                        "%m-%d %H:%M", time.localtime(self._actual_finished_at))
                diff = self._actual_finished_at - self._predicted_finish_at
                if abs(diff) < 1.0:
                    gap = "准时"
                else:
                    gap = f"{'晚' if diff > 0 else '早'} {format_duration(abs(diff))}"
                actual_text += f"（{gap}）"
        else:
            self._actual_finished_at = 0.0
            if paused:
                eta_text = "已暂停"
            elif remaining > 0:
                eta_at = now + remaining
                self._predicted_finish_at = eta_at
                eta_text = ("≥" if unknown else "") + self._format_clock(eta_at, now)
            elif unknown:
                eta_text = "待估算"
            else:
                eta_text = "—"
        prefix = "≥" if unknown else ""
        if estimated_total <= 0 and unknown:
            total_text = "待估算"
        else:
            total_text = prefix + format_duration(estimated_total)
        summary_text = (
            f"总进度 {average:.0f}%    总花费 {total_amount:.3f} 元    "
            f"总耗时 {format_duration(total_seconds)}    "
            f"预计总耗时 {total_text}    "
            f"预计完成 {eta_text}")
        if all_finished and actual_text:
            summary_text += f"    完成时间 {actual_text}"
        self.queue_summary.setText(summary_text)
        tips = [
            "预计总耗时 = 已完成/失败任务的实际耗时 + 未完成任务的预计耗时",
            f"预计剩余 {format_duration(remaining)}",
            "预计完成时间 = 当前时刻 + 预计剩余（队列暂停时显示“已暂停”）",
        ]
        if all_finished:
            tips.append("队列已结束：预计完成保留最后一次预测，完成时间是实际结束时间")
            if self._predicted_finish_at > 0:
                diff = self._actual_finished_at - self._predicted_finish_at
                if abs(diff) < 1.0:
                    tips.append("实际与预计基本一致")
                else:
                    tips.append(f"实际比预计{'晚' if diff > 0 else '早'} "
                                f"{format_duration(abs(diff))}")
        if current_item is not None:
            tips.append(
                f"当前任务进度 {current_progress * 100:.0f}%，已用 {format_duration(live)}，"
                f"预计剩余 {format_duration(current_remaining)}")
            if meta.get("phase") == "synthesizing" and float(meta.get("recent_chars_per_sec") or 0) > 0:
                tips.append(
                    f"配音实时吞吐 {float(meta['recent_chars_per_sec']):.2f} 字/秒，"
                    f"剩余 {int(meta.get('remaining_chars') or 0):,} 字"
                    f"（活跃算力 {int(meta.get('active_workers') or 0)}/{int(meta.get('expected_workers') or 1)}）"
                )
            elif (is_last_step and self._subprogress >= 0
                    and self._step_elapsed > 0):
                tips.append(
                    f"最后一步细进度 {self._subprogress * 100:.0f}%，"
                    f"步骤已用 {format_duration(self._step_elapsed)}")
        if abs(pace_factor - 1.0) >= 0.05:
            tips.append(f"后续任务按当前稳态速度系数 ×{pace_factor:.2f} 校正")
        if colab_active:
            tips.append(
                f"Colab 并行已启用（{cur_profile.get('dubbing_execution_mode')}，"
                f"{colab_needed}×{cur_profile.get('colab_accelerator', 'L4')}，"
                f"当前热实例 {warm_slots} 个；排队后续任务按热复用计算）"
            )
        if paused:
            tips.append("队列已暂停；恢复后按剩余工作量继续")
        if unknown:
            tips.append(f"{unknown} 项还没有预计耗时，合计/完成时间只是下限")
        self.queue_summary.setToolTip("\n".join(tips))
        self.queue_summary.setVisible(True)

    def on_all_done(self) -> None:
        # 注意：这里不要再 clicked.connect(...)——信号在 __init__ 已接好，
        # 每跑完一批再连一次会让按钮点一下执行多次。
        self._end_run()
        self._normalize_queue_statuses()
        from app import task_queue as queue_mod
        all_finished = all(
            item.status in (queue_mod.DONE, queue_mod.SKIPPED, queue_mod.FAILED)
            for item in self.items)
        if all_finished:
            if self._actual_finished_at <= 0:
                self._actual_finished_at = time.time()
        else:
            self._actual_finished_at = 0.0
        self.persist_queue()
        self.btn_start.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.btn_pause.setText("暂停")
        asr_only_count = sum(1 for item in self.items if item.status == queue_mod.ASR_ONLY)
        balance_count = sum(1 for item in self.items if item.status == queue_mod.WAITING_BALANCE)
        was_redub = self.worker is not None and not self.worker.is_batch
        if asr_only_count or balance_count:
            summary_parts = []
            if asr_only_count:
                summary_parts.append(f"{asr_only_count} 个仅完成 ASR 缓存")
            if balance_count:
                summary_parts.append(f"{balance_count} 个因余额不足暂停")
            msg = f"队列已停下（{'，'.join(summary_parts)}）；充值或更换 API Key 后点「开始」继续翻译"
            self.statusBar().showMessage(msg)
            self.append_log(f"💡 {msg}")
        elif was_redub:
            self.statusBar().showMessage("重新配音处理完毕")
            self.append_log("✅ 重新配音处理完毕")
        else:
            done_count = sum(1 for item in self.items if item.status == queue_mod.DONE)
            skipped_count = sum(1 for item in self.items if item.status == queue_mod.SKIPPED)
            failed_count = sum(1 for item in self.items if item.status == queue_mod.FAILED)
            unfinished_count = sum(
                1 for item in self.items
                if item.status in (queue_mod.STOPPED, queue_mod.PENDING, queue_mod.PAUSED)
            )
            if not self.items:
                self.statusBar().showMessage("队列处理完毕")
            elif all_finished and failed_count == 0:
                self.statusBar().showMessage("任务队列全部完成")
                if skipped_count > 0:
                    self.append_log(
                        f"✅ 任务队列全部完成（共 {len(self.items)} 个：已完成 {done_count}，已跳过 {skipped_count}）"
                    )
                else:
                    self.append_log(f"✅ 任务队列全部完成（共 {done_count} 个）")
            elif all_finished:
                parts = []
                if done_count:
                    parts.append(f"已完成 {done_count}")
                if skipped_count:
                    parts.append(f"已跳过 {skipped_count}")
                if failed_count:
                    parts.append(f"失败 {failed_count}")
                msg = f"队列处理完毕（{'，'.join(parts)}）"
                self.statusBar().showMessage(msg)
                self.append_log(f"📋 {msg}")
            else:
                parts = []
                if done_count:
                    parts.append(f"已完成 {done_count}")
                if skipped_count:
                    parts.append(f"已跳过 {skipped_count}")
                if failed_count:
                    parts.append(f"失败 {failed_count}")
                if unfinished_count:
                    parts.append(f"未完成 {unfinished_count}")
                msg = f"队列已停下（{'，'.join(parts)}）" if parts else "队列处理完毕"
                self.statusBar().showMessage(msg)
                if parts:
                    self.append_log(f"⏹ {msg}")
        # 停止后仍有未处理项：用刚归档的新样本刷新它们的预计耗时。
        # 全部完成时不要 bump，否则会把 _on_item_final 刚排的真实字数估算作废。
        from app import task_queue as queue_mod

        if any(item.status not in (queue_mod.DONE, queue_mod.SKIPPED)
               for item in self.items):
            self._reestimate_pending()
        self.update_queue_summary()
        self._mark_pools_idle()

    def _mark_pools_idle(self) -> None:
        """队列停下/余额暂停时把 Colab 与本地配音池标为空闲，避免白占算力。"""
        colab_was_busy = bool(getattr(self, "_colab_pool_busy", False))
        local_was_busy = bool(getattr(self, "_local_pool_busy", False))
        self._colab_pool_busy = False
        self._local_pool_busy = False
        try:
            colab_mod = sys.modules.get("core.dubbing.colab_pool")
            if colab_mod is not None and colab_mod.has_colab_pool():
                pool = colab_mod.get_colab_pool()
                if colab_was_busy or (pool.has_active_slots() and pool.idle_remaining_seconds() <= 0):
                    pool.mark_idle(
                        log=self.log_message.emit,
                        async_release=True,
                    )
                if not pool.has_active_slots():
                    unmanaged = pool.unmanaged_remote_assignments()
                    if unmanaged:
                        self.append_log(
                            f"💡 提示：当前账号下仍有 {len(unmanaged)} 个未由本次任务接管的远端 Colab 实例在运行，"
                            "可在「Colab 算力」页查看或清理。"
                        )
        except Exception:  # noqa: BLE001
            pass
        try:
            local_mod = sys.modules.get("core.dubbing.local_pool")
            if local_mod is not None and local_mod.has_local_pool():
                pool = local_mod.get_local_pool()
                if local_was_busy or (pool.warm_count() > 0 and pool.idle_remaining_seconds() <= 0):
                    pool.mark_idle(
                        log=self.log_message.emit,
                        async_release=True,
                    )
        except Exception:  # noqa: BLE001
            pass

    def _close_balance_dialog(self) -> None:
        dialog = getattr(self, "_balance_dialog", None)
        self._balance_dialog = None
        if dialog is not None:
            try:
                dialog.close()
                dialog.deleteLater()
            except RuntimeError:
                pass

    def _continue_asr_only_from_alert(self) -> None:
        """用户点击「继续仅做 ASR」：把剩余任务切换到仅执行本地 ASR。"""
        from app import task_queue as queue_mod

        self._close_balance_dialog()
        worker = self.worker
        if worker is None or not worker.isRunning():
            return
        self.table.setUpdatesEnabled(False)
        try:
            for row, item in enumerate(self.items):
                if item.status == queue_mod.PAUSED:
                    self._set_item_status(row, queue_mod.PENDING)
        finally:
            self.table.setUpdatesEnabled(True)
        if self._run_paused_since:
            self._run_paused_total += time.time() - self._run_paused_since
            self._run_paused_since = 0.0
        self.btn_pause.setText("暂停")
        worker.continue_asr_only()
        self.append_log("⏭️ 已切换为「仅做 ASR」模式：跳过翻译与配音，为剩余视频完成本地 ASR 缓存")
        self.statusBar().showMessage("已切换为仅执行 ASR（跳过翻译与配音）")
        self.update_queue_summary()
        self._persist_queue_async()

    def _show_balance_alert(self, index: int, detail: str, mode: str) -> None:
        from app import task_queue as queue_mod
        from app.settings import SettingsDialog

        self._close_balance_dialog()
        video_name = (
            Path(self.items[index].path).name
            if 0 <= index < len(self.items) else "当前任务"
        )
        remaining = sum(
            1 for item in self.items
            if item.status in (queue_mod.PENDING, queue_mod.PAUSED)
        )
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle("LLM 账户余额不足")
        dialog.setModal(False)
        if mode == "asr_only":
            dialog.setText(
                f"处理「{video_name}」时检测到 LLM 账户余额不足，已按设置自动切换为「仅完成 ASR」模式。"
            )
            dialog.setInformativeText(
                f"原因：{detail}\n\n"
                "剩余任务将继续完成本地 ASR 并写入缓存，跳过翻译与配音（不标记失败）。\n"
                "充值或更换 API Key 后，点「开始」即可命中 ASR 缓存继续翻译。"
            )
            dialog.addButton("知道了", QMessageBox.ButtonRole.AcceptRole)
            btn_settings = dialog.addButton("打开设置…", QMessageBox.ButtonRole.ActionRole)
            btn_settings.clicked.connect(
                lambda: self.open_settings(initial_page=SettingsDialog.PAGE_LLM)
            )
        else:
            dialog.setText(
                f"处理「{video_name}」时检测到 LLM 账户余额不足，已自动暂停全部任务。"
            )
            dialog.setInformativeText(
                f"原因：{detail}\n\n"
                "未花钱继续调用不会白白报错，已完成步骤已写入本地缓存。\n"
                "• 充值或更换 API Key 后，点「继续」即可从中断处恢复翻译；\n"
                "• 也可选择只继续跑完本地 ASR（跳过翻译与配音），等充值后再翻译。"
            )
            dialog.addButton("保持暂停（充值后点继续）", QMessageBox.ButtonRole.AcceptRole)
            asr_label = (
                "继续仅做 ASR（跳过翻译与配音）"
                if remaining > 0
                else "标记仅完成 ASR 并结束"
            )
            btn_asr_only = dialog.addButton(asr_label, QMessageBox.ButtonRole.ActionRole)
            btn_settings = dialog.addButton(
                "打开设置（更换 API Key）…", QMessageBox.ButtonRole.ActionRole
            )
            btn_asr_only.clicked.connect(self._continue_asr_only_from_alert)
            btn_settings.clicked.connect(
                lambda: self.open_settings(initial_page=SettingsDialog.PAGE_LLM)
            )
        dialog.finished.connect(
            lambda _res, d=dialog: setattr(self, "_balance_dialog", None)
            if getattr(self, "_balance_dialog", None) is d else None
        )
        self._balance_dialog = dialog
        dialog.show()

    def on_balance_insufficient(self, index: int, detail: str, mode: str) -> None:
        """收到 Worker 的余额不足通知：释放算力、更新暂停态、写日志、闪烁任务栏并弹窗提醒。"""
        self._mark_pools_idle()
        video_name = (
            Path(self.items[index].path).name
            if 0 <= index < len(self.items) else "当前任务"
        )
        if mode == "asr_only":
            self.append_log(
                f"⚠️ 检测到 LLM 账户余额不足（{video_name}：{detail}），"
                "已自动切换为「仅做 ASR」，跳过剩余翻译与配音。"
            )
            self.statusBar().showMessage(
                "LLM 余额不足：已自动切换为仅完成 ASR（跳过翻译与配音）"
            )
        else:
            self.append_log(
                f"⚠️ 检测到 LLM 账户余额不足（{video_name}：{detail}），"
                "已暂停全部任务（未标记失败）。充值后点「继续」，或选择仅做 ASR。"
            )
            if self._run_path and not self._run_paused_since:
                self._run_paused_since = time.time()
            self._set_queue_paused(True)
            self.btn_pause.setText("继续")
            self.statusBar().showMessage(
                "LLM 账户余额不足：已暂停全部任务（充值后点「继续」，或点弹窗「继续仅做 ASR」）"
            )
            self.update_queue_summary()
        try:
            QApplication.alert(self)
        except Exception:  # noqa: BLE001
            pass
        self._show_balance_alert(index, detail, mode)

    def toggle_pause(self) -> None:
        """暂停/继续整批任务：暂停期间不会再开始下一项。"""
        worker = self.worker
        if worker is None or not worker.isRunning():
            return
        paused = worker.pause_or_resume()
        if paused:
            if self._run_path and not self._run_paused_since:
                self._run_paused_since = time.time()
        else:
            self._close_balance_dialog()
            if self._run_paused_since:
                self._run_paused_total += time.time() - self._run_paused_since
                self._run_paused_since = 0.0
            if not getattr(worker, "asr_only_mode", False):
                self._mark_colab_busy_if_enabled()
        if worker.is_batch:
            self._set_queue_paused(paused)
        self.btn_pause.setText("继续" if paused else "暂停")
        if paused:
            self.statusBar().showMessage(
                "已暂停全部任务（当前步骤结束后停下）；点「继续」从中断处接着处理")
        else:
            self.statusBar().showMessage("已继续")
        self.update_queue_summary()

    def stop_queue(self) -> None:
        """停止整批任务：当前项硬停，其余项标成「已停止」，等「开始」续跑。"""
        from app import task_queue as queue_mod

        worker = self.worker
        if worker is None or not worker.isRunning():
            return
        self._close_balance_dialog()
        worker.stop()
        if worker.is_batch:
            self.table.setUpdatesEnabled(False)
            try:
                for row, item in enumerate(self.items):
                    if item.status in (queue_mod.PENDING, queue_mod.PAUSED):
                        self._set_item_status(row, queue_mod.STOPPED)
            finally:
                self.table.setUpdatesEnabled(True)
            self.update_queue_summary()
            self._persist_queue_async()
        # 当前项还在收尾：等 on_all_done 再放开「开始」，避免和旧线程抢 output/
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.statusBar().showMessage(
            "正在停止全部任务…当前任务结束后点「开始」，会从中断的那一项继续")

    def open_results(self) -> None:
        from app import engine

        directory = engine.results_root()
        directory.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(directory))  # noqa: S606 - 打开资源管理器
        else:
            import subprocess

            subprocess.Popen(["xdg-open", str(directory)])

    def on_source_language_changed(self, index: int) -> None:
        code = self.source_language.itemData(index)
        if not code:
            return
        from core.config_utils import update_key

        update_key("whisper.language", code, add_missing=True)
        self._invalidate_profile_cache()
        self.append_log(f"源语言已设为：{self.source_language.itemText(index)}（{code}）")
        self._reestimate_pending()

    def open_models(self) -> None:
        from app.models_dialog import ModelsDialog

        dialog = ModelsDialog(self)
        self._models_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._models_dialog = None

    def check_models_on_start(self) -> None:
        """首次启动（或模型被删）时引导下载，避免用户点开始后才发现没模型。"""
        try:
            from core import asr_models

            backend = str(asr_models._config("asr.backend", "auto")).lower()
            language = str(asr_models._config("whisper.language", "")).lower()
            active = str(asr_models._config("asr.qwen_model", "1.7b"))
            missing = []
            if backend in ("auto", "qwen") and not asr_models.ready_for(active):
                missing.append("Qwen3-ASR")
            if backend == "whisper" or (backend == "auto" and language[:2] in ("ja", "ko")):
                if not asr_models.whisper_ready(language):
                    missing.append("Whisper")
                elif not asr_models.align_ready(language):
                    missing.append("Whisper 对齐模型")
            if not missing:
                return
        except Exception:
            return
        from app.models_dialog import ModelsDialog

        self.append_log(f"检测到本地 ASR 模型缺失（{'、'.join(missing)}），已打开模型下载向导。")
        ModelsDialog(self, startup=True).exec()

    def open_colab(self) -> None:
        from app.colab_settings import ColabManagerDialog

        dialog = ColabManagerDialog(self)
        if dialog.exec():
            self._invalidate_profile_cache()
            self.append_log("Colab 算力设置已保存（config.yaml）。")
            self._refresh_colab_status_bar()
            self._reestimate_pending()

    def _mark_colab_busy_if_enabled(self) -> None:
        mode = str(load_key_or("dubbing.execution_mode", "local") or "local").lower()
        dubbing_on = bool(load_key_or("dubbing.enabled", False))
        try:
            if (not getattr(self, "_colab_pool_busy", False)
                    and dubbing_on and mode in ("hybrid", "colab_only")):
                from core.dubbing.colab_pool import get_colab_pool

                get_colab_pool().mark_busy()
                self._colab_pool_busy = True
        except Exception:  # noqa: BLE001
            pass
        try:
            if (not getattr(self, "_local_pool_busy", False)
                    and dubbing_on and mode in ("local", "hybrid")):
                from core.dubbing.local_pool import get_local_pool

                get_local_pool().mark_busy()
                self._local_pool_busy = True
        except Exception:  # noqa: BLE001
            pass

    def _refresh_colab_status_bar(self) -> None:
        try:
            colab_mod = sys.modules.get("core.dubbing.colab_pool")
            if colab_mod is not None and colab_mod.has_colab_pool():
                pool = colab_mod.get_colab_pool()
                snaps = pool.snapshot()
            else:
                pool = None
                snaps = []
            active = [s for s in snaps if s.get("status") not in ("released", "error")]
            if not active:
                mode = str(load_key_or("dubbing.execution_mode", "local") or "local").lower()
                if bool(load_key_or("dubbing.enabled", False)) and mode in ("hybrid", "colab_only"):
                    label = "仅 Colab" if mode == "colab_only" else "混合负载均衡"
                    self.colab_status_label.setText(f"Colab: 待机（{label}）")
                else:
                    self.colab_status_label.setText("")
                return
            assert pool is not None
            gpus = "+".join(str(s.get("accelerator") or "GPU") for s in active)
            idle_rem = pool.idle_remaining_seconds()
            if idle_rem > 0:
                mins, secs = divmod(int(idle_rem), 60)
                self.colab_status_label.setText(
                    f"Colab: {len(active)}×{gpus} 就绪（空闲释放 {mins:02d}:{secs:02d}）"
                )
            else:
                busy = sum(1 for s in active if s.get("status") in ("starting", "busy"))
                state_txt = "运行中" if busy else "就绪"
                self.colab_status_label.setText(f"Colab: {len(active)}×{gpus} {state_txt}")
        except Exception:  # noqa: BLE001
            pass

    def open_settings(self, _checked: bool = False, *, initial_page: int = 0) -> None:
        from app.settings import SettingsDialog

        dialog = SettingsDialog(self, initial_page=initial_page)
        if dialog.exec():
            self._invalidate_profile_cache()
            current_language = str(load_key_or("whisper.language", "auto") or "auto")
            idx = self.source_language.findData(current_language)
            if idx >= 0 and idx != self.source_language.currentIndex():
                self.source_language.blockSignals(True)
                self.source_language.setCurrentIndex(idx)
                self.source_language.blockSignals(False)
            self.append_log("设置已保存（config.yaml）。")
            # 配音/仅转录/压制等设置会改变估算，后台刷新所有未完成项
            self._reestimate_pending()

    def _finish_async_close(self) -> None:
        if self._close_ready:
            return
        watchdog = getattr(self, "_shutdown_watchdog", None)
        if watchdog is not None:
            watchdog.stop()
            self._shutdown_watchdog = None
        self._close_ready = True
        self.close()

    def closeEvent(self, event):  # noqa: N802
        self._close_balance_dialog()
        if getattr(self, "_close_ready", False):
            _detach_running_thread(getattr(self, "worker", None))
            _detach_running_thread(getattr(self, "duration_worker", None))
            _detach_running_thread(getattr(self, "_shutdown_worker", None))
            self._flush_stream_bridge()
            self.persist_queue()
            persist_worker = getattr(self, "_persist_worker", None)
            if persist_worker is not None:
                persist_worker.stop(timeout=1.0)
            super().closeEvent(event)
            return
        dialog = getattr(self, "_models_dialog", None)
        if dialog is not None and getattr(dialog, "_download_active", lambda: False)():
            self.append_log("模型下载进行中：请先取消下载并关闭模型窗口，再退出主程序。")
            event.ignore()
            return
        if getattr(self, "_closing", False):
            event.ignore()
            self.statusBar().showMessage("正在停止后台任务并释放算力资源，请稍候…")
            return

        timer = getattr(self, "summary_timer", None)
        if timer is not None:
            timer.stop()
        coalesce_timer = getattr(self, "_summary_coalesce_timer", None)
        if coalesce_timer is not None:
            coalesce_timer.stop()
        log_flush_timer = getattr(self, "_log_flush_timer", None)
        if log_flush_timer is not None:
            log_flush_timer.stop()
        self._flush_stream_bridge()
        persist_timer = getattr(self, "_persist_timer", None)
        if persist_timer is not None:
            persist_timer.stop()
        self.persist_queue()

        duration_worker = getattr(self, "duration_worker", None)
        if duration_worker is not None:
            duration_worker.request_stop()

        worker_running = bool(self.worker is not None and self.worker.isRunning())
        if worker_running:
            self.worker.stop()

        colab_mod = sys.modules.get("core.dubbing.colab_pool")
        colab_busy = bool(
            colab_mod is not None
            and colab_mod.has_colab_pool()
            and colab_mod.get_colab_pool().has_active_slots()
        )
        local_mod = sys.modules.get("core.dubbing.local_pool")
        local_busy = bool(
            local_mod is not None
            and local_mod.has_local_pool()
            and local_mod.get_local_pool().has_providers()
        )

        if not worker_running and not colab_busy and not local_busy:
            if duration_worker is not None and duration_worker.isRunning():
                duration_worker.wait(150)
            if duration_worker is None or not duration_worker.isRunning():
                persist_worker = getattr(self, "_persist_worker", None)
                if persist_worker is not None:
                    persist_worker.stop(timeout=1.0)
                self._close_ready = True
                super().closeEvent(event)
                return

        event.ignore()
        self._closing = True
        self.setWindowTitle(f"VideoLingo {__version__}（正在关闭…）")
        self.statusBar().showMessage("正在停止任务并释放算力资源，清理完成后将自动关闭…")
        if self.centralWidget() is not None:
            self.centralWidget().setEnabled(False)

        shutdown_worker = _ShutdownWorker(
            self.worker if worker_running else None,
            duration_worker,
            self.log_message.emit,
        )
        self._shutdown_worker = shutdown_worker
        shutdown_worker.done.connect(self._finish_async_close)
        watchdog = QTimer(self)
        watchdog.setSingleShot(True)
        watchdog.setInterval(10000)
        watchdog.timeout.connect(self._finish_async_close)
        self._shutdown_watchdog = watchdog
        watchdog.start()
        shutdown_worker.start()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="VideoLingo 原生窗口")
    parser.add_argument("paths", nargs="*", help="启动时预加入的视频/目录")
    args = parser.parse_args(argv)

    # GUI 用 pythonw 启动时没有控制台；给所有子进程（含 whisperx/pydub 内部
    # 自己调的 ffmpeg）装一个「不弹控制台窗口」的进程级默认值。
    try:
        from core.subprocess_utils import install_no_console_default

        install_no_console_default()
    except Exception:  # noqa: BLE001 - 隐藏窗口失败不应阻止启动
        pass

    app = QApplication(sys.argv[:1])

    # 单实例：两个窗口同时写 output/ 与 config.yaml 会互相踩
    lock = QLockFile(str(Path(QDir.tempPath()) / "videolingo_instance.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.warning(None, "VideoLingo 已在运行",
                            "已经有一个 VideoLingo 窗口在运行。\n"
                            "请切换到那个窗口；如果它已崩溃，重启电脑或删除临时目录里的 "
                            "videolingo_instance.lock 后重试。")
        return 1

    window = MainWindow()
    window._instance_lock = lock  # 保持引用，窗口关闭/进程退出时自动释放
    bridge = StreamBridge()
    window.attach_stream_bridge(bridge)
    sys.stdout = bridge
    sys.stderr = bridge
    if args.paths:
        window.add_paths(args.paths)
    window.show()
    QTimer.singleShot(400, window.check_models_on_start)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
