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
import os
import sys
import time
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
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QMainWindow,
    QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)


class StreamBridge(QObject):
    """把任意线程的 stdout/stderr 转成 Qt 信号。"""

    text = Signal(str)

    def write(self, chunk):  # noqa: D401 - file-like 协议
        if chunk:
            self.text.emit(str(chunk))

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
        self._hint = QLabel("把视频、多个视频或整个文件夹拖到这里\n（支持 mp4/mkv/mov/avi… 以及音频）", self)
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
    log = Signal(str)
    updated = Signal(int, dict)
    done = Signal()

    def __init__(self, items, parent=None):
        super().__init__(parent)
        self.items = list(items)
        self._runner = None

    def run(self):  # noqa: D401 - QThread 入口
        from app import engine, task_queue as queue_mod

        for index, path in self.items:
            self.updated.emit(index, {"status": queue_mod.RUNNING})

            def progress(fraction, label, _index=index):
                self.updated.emit(_index, {"progress": fraction, "label": label})

            try:
                result = engine.run_task(
                    path, progress=progress, log=self.log.emit, on_runner=self._keep_runner
                )
                status = queue_mod.DONE if result.ok else (
                    queue_mod.STOPPED if result.error == "已停止" else queue_mod.FAILED)
                self.updated.emit(index, {
                    "status": status,
                    "elapsed": result.seconds,
                    "amount": result.amount,
                    "result_dir": result.result_dir,
                    "error": result.error,
                    "progress": 1.0 if result.ok else 0.0,
                })
            except Exception as error:  # noqa: BLE001 - 单个任务失败不能拖垮队列
                self.log.emit(f"任务异常：{type(error).__name__}: {error}")
                self.updated.emit(index, {"status": queue_mod.FAILED, "error": str(error)})
        self.done.emit()

    def _keep_runner(self, runner) -> None:
        self._runner = runner

    def pause_or_resume(self) -> bool:
        runner = self._runner
        if runner is None:
            return False
        if runner.state == "paused":
            runner.resume()
            return False
        if runner.state == "running":
            runner.pause()
            return True
        return False

    def stop(self) -> None:
        if self._runner is not None:
            self._runner.stop()


def format_duration(seconds) -> str:
    """秒数 → HH:MM:SS（小时不封顶）。"""
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    hours, rest = divmod(max(0, total), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"VideoLingo {__version__}")
        self.resize(1040, 760)
        self.items: list = []  # list[queue.QueueItem]
        self.worker: QueueWorker | None = None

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
        self.btn_models = QPushButton("模型…")
        self.btn_settings = QPushButton("设置…")
        for button in (self.btn_files, self.btn_dir, self.btn_start, self.btn_pause,
                       self.btn_stop, self.btn_open, self.btn_models, self.btn_settings):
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

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["文件", "状态", "进度", "耗时", "费用"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3, 4):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(lambda row, column: self.open_row_result(row))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_row_menu)

        queue_bar = QHBoxLayout()
        self.btn_remove = QPushButton("删除选中")
        self.btn_clear = QPushButton("清空已完成")
        self.btn_retry = QPushButton("重试失败")
        self.btn_up = QPushButton("上移")
        self.btn_down = QPushButton("下移")
        for button in (self.btn_remove, self.btn_clear, self.btn_retry, self.btn_up, self.btn_down):
            queue_bar.addWidget(button)
        queue_bar.addStretch(1)
        layout.addLayout(queue_bar)
        layout.addWidget(self.table, 3)
        self.queue_summary = QLabel("")
        self.queue_summary.setStyleSheet("color: #666; padding: 2px 4px;")
        self.queue_summary.setVisible(False)
        layout.addWidget(self.queue_summary)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        layout.addWidget(self.log_view, 2)

        self.status = self.statusBar()
        self.setCentralWidget(central)

        self.btn_files.clicked.connect(self.pick_files)
        self.btn_dir.clicked.connect(self.pick_dir)
        self.btn_start.clicked.connect(self.start_queue)
        self.btn_pause.clicked.connect(self.toggle_pause)
        self.btn_stop.clicked.connect(self.stop_queue)
        self.btn_open.clicked.connect(self.open_results)
        self.source_language.currentIndexChanged.connect(self.on_source_language_changed)
        self.btn_models.clicked.connect(self.open_models)
        self.btn_settings.clicked.connect(self.open_settings)
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_clear.clicked.connect(self.clear_finished)
        self.btn_retry.clicked.connect(self.retry_failed)
        self.btn_up.clicked.connect(lambda: self.move_selected(-1))
        self.btn_down.clicked.connect(lambda: self.move_selected(1))
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.restore_queue()

    # ------------------------------------------------------------ 日志 ----

    def append_log(self, text: str) -> None:
        for line in str(text).replace("\r", "\n").splitlines():
            if line.strip():
                self.log_view.appendPlainText(line.rstrip())

    # ------------------------------------------------------------ 入队 ----

    def pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频/音频", str(Path.home()),
            "媒体文件 (*.mp4 *.mkv *.mov *.avi *.flv *.wmv *.webm *.wav *.mp3 *.flac *.m4a);;所有文件 (*.*)",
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

        found = expand_paths(paths)
        if not found:
            QMessageBox.information(self, "没有可处理的文件", "拖入的内容里没有受支持的视频/音频格式。")
            return
        existing = {str(Path(item.path)) for item in self.items}
        added = 0
        for path in found:
            if str(path) in existing:
                continue
            self.items.append(queue_mod.QueueItem(path=str(path)))
            existing.add(str(path))
            added += 1
        self.rebuild_table()
        self.persist_queue()
        self.statusBar().showMessage(f"已加入 {added} 个任务，共 {len(self.items)} 个")

    # ------------------------------------------------------------ 队列表格 ----

    def restore_queue(self) -> None:
        from app import task_queue as queue_mod

        try:
            restored = queue_mod.load_queue()
        except Exception:
            restored = []
        if restored:
            self.items = restored
            self.rebuild_table()
            self.append_log(f"已恢复上次队列：{len(restored)} 个任务（不会自动开始）")

    def persist_queue(self) -> None:
        from app import task_queue as queue_mod

        try:
            queue_mod.save_queue(self.items)
        except Exception as error:  # noqa: BLE001 - 持久化失败不能影响处理
            self.append_log(f"⚠️ 队列保存失败：{type(error).__name__}: {error}")

    def _append_row(self, item) -> None:
        from app import task_queue as queue_mod

        row = self.table.rowCount()
        self.table.insertRow(row)
        name = Path(item.path).name or item.path
        name_item = QTableWidgetItem(name)
        name_item.setToolTip(item.path)
        self.table.setItem(row, 0, name_item)
        status_item = QTableWidgetItem(queue_mod.STATUS_LABELS.get(item.status, item.status))
        if item.error:
            status_item.setToolTip(item.error)
        self.table.setItem(row, 1, status_item)
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setValue(100 if item.status == queue_mod.DONE else 0)
        self.table.setCellWidget(row, 2, bar)
        self.table.setItem(row, 3, QTableWidgetItem(
            format_duration(item.seconds) if item.seconds else "-"))
        self.table.setItem(row, 4, QTableWidgetItem(
            f"{item.amount:.3f} 元" if item.amount else "-"))
        if item.result_dir:
            status_item.setToolTip(f"{item.error}\n{item.result_dir}".strip())
        self.update_queue_summary()

    def rebuild_table(self) -> None:
        self.table.setRowCount(0)
        for item in self.items:
            self._append_row(item)

    def _selected_row(self) -> int:
        return self.table.currentRow()

    def remove_selected(self) -> None:
        row = self._selected_row()
        if row < 0:
            return
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "正在处理", "先停止当前任务再修改队列。")
            return
        del self.items[row]
        self.rebuild_table()
        self.persist_queue()

    def clear_finished(self) -> None:
        from app import task_queue as queue_mod

        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "正在处理", "先停止当前任务再修改队列。")
            return
        before = len(self.items)
        self.items = [item for item in self.items if item.status != queue_mod.DONE]
        self.rebuild_table()
        self.persist_queue()
        self.statusBar().showMessage(f"已清空 {before - len(self.items)} 个已完成任务")

    def retry_failed(self) -> None:
        from app import task_queue as queue_mod

        retried = 0
        for item in self.items:
            if item.status in (queue_mod.FAILED, queue_mod.STOPPED):
                item.status = queue_mod.PENDING
                item.error = ""
                retried += 1
        if retried:
            self.rebuild_table()
            self.persist_queue()
            self.statusBar().showMessage(f"已把 {retried} 个任务重新排队")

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
        self.table.selectRow(row)
        menu = QMenu(self)
        open_dir = QAction("打开结果文件夹", self)
        open_dir.triggered.connect(lambda: self.open_row_result(row))
        open_video = QAction("打开成片", self)
        open_video.triggered.connect(lambda: self.open_row_file(row, "video"))
        open_srt = QAction("打开字幕", self)
        open_srt.triggered.connect(lambda: self.open_row_file(row, "srt"))
        remove = QAction("删除", self)
        remove.triggered.connect(self.remove_selected)
        retry = QAction("重试", self)
        retry.triggered.connect(self.retry_failed)
        up = QAction("上移", self)
        up.triggered.connect(lambda: self.move_selected(-1))
        down = QAction("下移", self)
        down.triggered.connect(lambda: self.move_selected(1))
        for action in (open_dir, open_video, open_srt, remove, retry, up, down):
            menu.addAction(action)
        menu.exec(self.table.viewport().mapToGlobal(position))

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
                for path in (base / "details" / "output_sub.mp4", base / "output_sub.mp4"):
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
        else:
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
        runnable = [(index, item.path) for index, item in enumerate(self.items)
                    if item.status == queue_mod.PENDING]
        if not runnable:
            QMessageBox.information(self, "没有待处理任务", "队列里只有已完成/失败任务；可先「重试失败」或拖入新文件。")
            return
        self.log_view.clear()
        self.worker = QueueWorker(runnable, self)
        self.worker.log.connect(self.append_log)
        self.worker.updated.connect(self.on_task_update)
        self.worker.done.connect(self.on_all_done)
        self.worker.start()
        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_stop.setEnabled(True)
        self.btn_pause.setText("暂停")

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
            self.table.item(row, 1).setText(queue_mod.STATUS_LABELS[status])
            final = status in (queue_mod.DONE, queue_mod.FAILED, queue_mod.STOPPED)
        if "progress" in data:
            bar = self.table.cellWidget(row, 2)
            if isinstance(bar, QProgressBar):
                bar.setValue(int(float(data["progress"]) * 100))
        if "label" in data:
            self.table.item(row, 1).setText(str(data["label"]))
        if "elapsed" in data:
            item.seconds = float(data["elapsed"])
            self.table.item(row, 3).setText(format_duration(item.seconds))
        if "amount" in data:
            item.amount = float(data["amount"])
            self.table.item(row, 4).setText(f"{item.amount:.3f} 元")
        if "result_dir" in data:
            item.result_dir = str(data["result_dir"] or "")
        if "error" in data:
            item.error = str(data["error"] or "")
        if item.error:
            self.table.item(row, 1).setToolTip(item.error)
        if item.result_dir:
            self.table.item(row, 1).setToolTip(f"{item.error}\n{item.result_dir}".strip())
        self.update_queue_summary()
        if final:
            self.persist_queue()

    def update_queue_summary(self) -> None:
        from app import task_queue as queue_mod

        if len(self.items) < 2:
            self.queue_summary.setVisible(False)
            return
        progress_values = []
        total_amount = 0.0
        total_seconds = 0.0
        for index, item in enumerate(self.items):
            total_amount += float(item.amount or 0)
            total_seconds += float(item.seconds or 0)
            if item.status == queue_mod.DONE:
                progress_values.append(100.0)
            elif item.status == queue_mod.RUNNING and index < self.table.rowCount():
                bar = self.table.cellWidget(index, 2)
                progress_values.append(float(bar.value()) if isinstance(bar, QProgressBar) else 0.0)
            else:
                progress_values.append(0.0)
        average = sum(progress_values) / len(progress_values) if progress_values else 0.0
        self.queue_summary.setText(
            f"总进度 {average:.0f}%    总花费 {total_amount:.3f} 元    "
            f"总耗时 {format_duration(total_seconds)}")
        self.queue_summary.setVisible(True)

    def on_all_done(self) -> None:
        self.persist_queue()
        self.btn_start.setEnabled(True)
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_clear.clicked.connect(self.clear_finished)
        self.btn_retry.clicked.connect(self.retry_failed)
        self.btn_up.clicked.connect(lambda: self.move_selected(-1))
        self.btn_down.clicked.connect(lambda: self.move_selected(1))
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.restore_queue()
        self.btn_pause.setText("暂停")
        self.statusBar().showMessage("队列处理完毕")

    def toggle_pause(self) -> None:
        if self.worker is None:
            return
        paused = self.worker.pause_or_resume()
        self.btn_pause.setText("继续" if paused else "暂停")
        self.statusBar().showMessage("已暂停（当前步骤结束后完全停下）" if paused else "已继续")

    def stop_queue(self) -> None:
        if self.worker is not None:
            self.worker.stop()
            self.statusBar().showMessage("已请求停止")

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
        self.append_log(f"源语言已设为：{self.source_language.itemText(index)}（{code}）")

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

    def open_settings(self) -> None:
        from app.settings import SettingsDialog

        dialog = SettingsDialog(self)
        if dialog.exec():
            self.append_log("设置已保存（config.yaml）。")

    def closeEvent(self, event):  # noqa: N802
        dialog = getattr(self, "_models_dialog", None)
        if dialog is not None and getattr(dialog, "_download_active", lambda: False)():
            self.append_log("模型下载进行中：请先取消下载并关闭模型窗口，再退出主程序。")
            event.ignore()
            return
        if self.worker is not None and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(5000)
        self.persist_queue()
        super().closeEvent(event)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="VideoLingo 原生窗口")
    parser.add_argument("paths", nargs="*", help="启动时预加入的视频/目录")
    args = parser.parse_args(argv)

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
    bridge.text.connect(window.append_log)
    sys.stdout = bridge
    sys.stderr = bridge
    if args.paths:
        window.add_paths(args.paths)
    window.show()
    QTimer.singleShot(400, window.check_models_on_start)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
