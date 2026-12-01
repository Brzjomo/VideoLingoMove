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

# 把项目内 ffmpeg / 缓存目录接进本进程（与 launch.py 一致，幂等）
try:
    import runtime_libraries

    runtime_libraries.setup()
except Exception:
    pass

from PySide6.QtCore import QDir, QLockFile, QObject, Qt, QThread, QTimer, Signal  # noqa: E402

from core.config_utils import load_key_or  # noqa: E402

from app import __version__  # noqa: E402
from PySide6.QtGui import QColor, QPainter, QPen  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QMainWindow,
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
        from app import engine

        for index, path in enumerate(self.items):
            self.updated.emit(index, {"status": "运行中"})

            def progress(fraction, label, _index=index):
                self.updated.emit(_index, {"progress": fraction, "label": label})

            try:
                result = engine.run_task(
                    path, progress=progress, log=self.log.emit, on_runner=self._keep_runner
                )
                self.updated.emit(index, {
                    "status": "完成" if result.ok else "失败",
                    "elapsed": result.seconds,
                    "amount": result.amount,
                    "result_dir": result.result_dir,
                    "error": result.error,
                    "progress": 1.0 if result.ok else 0.0,
                })
            except Exception as error:  # noqa: BLE001 - 单个任务失败不能拖垮队列
                self.log.emit(f"任务异常：{type(error).__name__}: {error}")
                self.updated.emit(index, {"status": "失败", "error": str(error)})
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


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"VideoLingo {__version__}")
        self.resize(1040, 760)
        self.tasks: list[Path] = []
        self.worker: QueueWorker | None = None
        self._rows: dict[int, dict] = {}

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
        layout.addWidget(self.table, 3)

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
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)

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
        from app.ingest import expand_paths

        found = expand_paths(paths)
        if not found:
            QMessageBox.information(self, "没有可处理的文件", "拖入的内容里没有受支持的视频/音频格式。")
            return
        added = 0
        for path in found:
            if path in self.tasks:
                continue
            self.tasks.append(path)
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(str(path)))
            self.table.setItem(row, 1, QTableWidgetItem("排队中"))
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(0)
            self.table.setCellWidget(row, 2, bar)
            self.table.setItem(row, 3, QTableWidgetItem("-"))
            self.table.setItem(row, 4, QTableWidgetItem("-"))
            added += 1
        self.statusBar().showMessage(f"已加入 {added} 个任务，共 {len(self.tasks)} 个")

    # ------------------------------------------------------------ 运行 ----

    def start_queue(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            return
        if not self.tasks:
            QMessageBox.information(self, "队列为空", "先把视频或文件夹拖进来。")
            return
        self.log_view.clear()
        self.worker = QueueWorker(self.tasks, self)
        self.worker.log.connect(self.append_log)
        self.worker.updated.connect(self.on_task_update)
        self.worker.done.connect(self.on_all_done)
        self.worker.start()
        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_stop.setEnabled(True)
        self.btn_pause.setText("暂停")

    def on_task_update(self, index: int, data: dict) -> None:
        if index < 0 or index >= self.table.rowCount():
            return
        row = index
        if "status" in data:
            self.table.item(row, 1).setText(str(data["status"]))
        if "progress" in data:
            bar = self.table.cellWidget(row, 2)
            if isinstance(bar, QProgressBar):
                bar.setValue(int(float(data["progress"]) * 100))
        if "label" in data:
            self.table.item(row, 1).setText(data["label"])
        if "elapsed" in data:
            self.table.item(row, 3).setText(f"{data['elapsed']:.0f}s")
        if "amount" in data:
            self.table.item(row, 4).setText(f"{data['amount']:.3f} 元")
        if data.get("error"):
            self.table.item(row, 1).setToolTip(str(data["error"]))
        if data.get("result_dir"):
            self.table.item(row, 1).setToolTip(str(data["result_dir"]))

    def on_all_done(self) -> None:
        self.btn_start.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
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

        ModelsDialog(self).exec()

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
        if self.worker is not None and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(5000)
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
