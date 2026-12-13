"""模型管理对话框：看状态、下载缺失模型、首次启动引导。

下载走 `core.asr_models`（魔搭优先、断点续传、分片校验），在 QThread 里跑，
进度通过 `download(progress=...)` 每秒回调显示（字节/速度/ETA），不阻塞 UI。
"""

from __future__ import annotations

import os
import sys

import threading

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core import asr_models
from core.config_utils import update_key


def _human_bytes(value: float) -> str:
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _human_eta(seconds: float) -> str:
    seconds = max(float(seconds or 0), 0)
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"

class DownloadWorker(QThread):
    log = Signal(str)
    one_done = Signal(str, bool, str)
    all_done = Signal(bool)
    progress = Signal(float, float, str, float)

    def __init__(self, keys, source="auto", parent=None):
        super().__init__(parent)
        self.keys = list(keys)
        self.source = source
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self):  # noqa: D401 - QThread 入口
        ok_all = True
        for key in self.keys:
            if self._cancel.is_set():
                self.log.emit("下载已取消；已下载部分会保留，下次续传。")
                ok_all = False
                break
            try:
                asr_models.download(
                    key, source=self.source, log=self.log.emit,
                    cancel=self._cancel.is_set,
                    progress=lambda done, total, name, speed: self.progress.emit(
                        float(done), float(total), str(name), float(speed)))
                self.one_done.emit(key, True, "")
            except asr_models.DownloadCancelled:
                ok_all = False
                self.one_done.emit(key, False, "已取消")
                break
            except Exception as error:  # noqa: BLE001 - 失败要显示在窗口里
                ok_all = False
                self.one_done.emit(key, False, f"{type(error).__name__}: {error}")
        self.all_done.emit(ok_all)


class ModelsDialog(QDialog):
    """`startup=True` 时带引导文案，说明首次使用为什么要下 8.4GB。"""

    def __init__(self, parent=None, startup: bool = False):
        super().__init__(parent)
        self.setWindowTitle("本地模型管理")
        self.resize(760, 520)
        self.worker: DownloadWorker | None = None
        self._startup = startup

        layout = QVBoxLayout(self)
        if startup:
            hint = QLabel(
                "首次使用需要先下载本地 ASR 模型（约 8.4 GB，只需一次）：\n"
                "魔搭（ModelScope）优先，下载中断可续传；也可以稍后在「本地模型管理…」里再下。"
            )
        else:
            hint = QLabel("模型存放在项目内的 asr.model_dir，可在设置里改成离线目录。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.include_whisper = QCheckBox(
            "同时准备日/韩 Whisper（large-v3 + 两个对齐模型，约 5.5GB）")
        self.include_whisper.setChecked(True)  # 默认把日/韩 Whisper 也算作“缺失项”，避免按钮无反应
        self.include_whisper.setToolTip("auto 路由下日语/韩语走 Whisper；不装的话首次跑日/韩会在后台从 HF 下载")
        layout.addWidget(self.include_whisper)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["模型", "状态", "占用", "路径"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        self.download_label = QLabel("")
        self.download_label.setWordWrap(True)
        self.download_label.setVisible(False)
        layout.addWidget(self.download_label)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setVisible(False)
        layout.addWidget(self.log_view, 1)

        buttons = QHBoxLayout()
        self.btn_missing = QPushButton("下载缺失项")
        self.btn_all = QPushButton("下载全部")
        self.btn_refresh = QPushButton("刷新")
        self.btn_delete = QPushButton("删除选中")
        self.btn_open = QPushButton("打开目录")
        self.btn_cancel_download = QPushButton("取消下载")
        self.btn_cancel_download.setEnabled(False)
        for button in (self.btn_missing, self.btn_all, self.btn_refresh,
                       self.btn_delete, self.btn_open, self.btn_cancel_download):
            buttons.addWidget(button)
        buttons.addStretch(1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)
        self.buttons.accepted.connect(self.accept)
        buttons.addWidget(self.buttons)
        layout.addLayout(buttons)

        self.btn_missing.clicked.connect(self.download_missing)
        self.btn_all.clicked.connect(self.download_all)
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_delete.clicked.connect(self.delete_selected)
        self.btn_cancel_download.clicked.connect(self.cancel_download)
        self.btn_open.clicked.connect(self.open_selected_dir)
        self.refresh()

    # ------------------------------------------------------------ 展示 ----

    def refresh(self) -> None:
        state = asr_models.status()
        self.table.setRowCount(len(state))
        for row, (key, item) in enumerate(state.items()):
            label_item = QTableWidgetItem(item["label"])
            label_item.setData(Qt.ItemDataRole.UserRole, key)
            label_item.setToolTip(item.get("repo", ""))
            self.table.setItem(row, 0, label_item)
            state_text = {"ok": "已就绪", "partial": "未下完", "missing": "未下载"}[item["state"]]
            self.table.setItem(row, 1, QTableWidgetItem(state_text))
            self.table.setItem(row, 2, QTableWidgetItem(f"{item['bytes'] / 1e9:.2f} GB"))
            self.table.setItem(row, 3, QTableWidgetItem(item["path"] or "-"))
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

        active = str(asr_models._config("asr.qwen_model", "1.7b"))
        ready = asr_models.ready_for(active)
        missing = [key for key, item in state.items() if item["state"] != "ok"]
        action_keys = self._default_keys()
        self.btn_missing.setEnabled(bool(action_keys) and self.worker is None)
        self.btn_all.setEnabled(bool(missing) and self.worker is None)
        self.btn_refresh.setEnabled(self.worker is None)
        self.btn_missing.setText(
            f"下载缺失项（{len(action_keys)}）" if action_keys else "当前配置已齐全"
        )
        self.setWindowTitle(f"模型管理 — 档位 {active}｜{'可用' if ready else '缺模型'}")
        if self.table.rowCount() and self.table.currentRow() < 0:
            self.table.selectRow(0)

    # ------------------------------------------------------------ 下载 ----

    def _default_keys(self) -> list:
        active = str(asr_models._config("asr.qwen_model", "1.7b"))
        keys = []
        state = asr_models.status()
        if state.get(active, {}).get("state") != "ok":
            keys.append(active)
        if state["aligner"]["state"] != "ok":
            keys.append("aligner")
        if self.include_whisper.isChecked():
            for key in ("whisper-large-v3", "align-ja", "align-ko"):
                if state.get(key, {}).get("state") != "ok":
                    keys.append(key)
        return keys

    def _selected_key(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def delete_selected(self) -> None:
        key = self._selected_key()
        if not key:
            self._append_log("请先在表格里选一个模型，再点「删除选中」。")
            return
        if self.worker is not None:
            self._append_log("下载进行中，结束或取消后再删除模型。")
            return
        answer = QMessageBox.question(self, "删除模型", f"确定删除 {key}？下次使用时需要重新下载。")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = asr_models.remove(key)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "删除失败", str(error))
            return
        self._append_log(("✅ 已删除 " if removed else "ℹ️ 未找到 ") + key)
        self.refresh()

    def open_selected_dir(self) -> None:
        key = self._selected_key()
        if not key:
            keys = getattr(self, "_download_keys", [])
            key = keys[0] if keys else None
        if not key:
            # 至少给一个明确的落点，绝不静默返回
            path = asr_models.model_root()
            self._append_log(f"未选中模型，打开模型根目录：{path}")
            self._open_path(path)
            return
        spec = asr_models.MODELS[key]
        path = asr_models.model_path(spec) or asr_models.download_target(spec)
        self._append_log(f"打开模型目录：{path}")
        self._open_path(path)

    def _open_path(self, path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(path))  # noqa: S606
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(path)])
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "打开失败", f"{path}\n{error}")

    def download_missing(self) -> None:
        keys = self._default_keys()
        if not keys:
            self._append_log("当前配置所需模型已齐全；可选模型请用「下载全部」。")
            return
        self.start_download(keys)

    def download_all(self) -> None:
        state = asr_models.status()
        keys = [key for key, item in state.items() if item["state"] != "ok"]
        if keys:
            self.start_download(keys)

    def start_download(self, keys) -> None:
        if self.worker is not None:
            return
        self.log_view.clear()
        self.log_view.setVisible(True)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.download_label.setText("准备下载…")
        self.download_label.setVisible(True)
        self._download_keys = list(keys)
        self.worker = DownloadWorker(keys, parent=self)
        self.worker.log.connect(self._append_log)
        self.worker.one_done.connect(self._one_done)
        self.worker.all_done.connect(self._all_done)
        self.worker.finished.connect(self._worker_finished)
        self.worker.progress.connect(self._on_download_progress)
        self.worker.start()
        self.btn_missing.setEnabled(False)
        self.btn_all.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        self.btn_cancel_download.setEnabled(True)

    def _append_log(self, text: str) -> None:
        for line in str(text).replace("\r", "\n").splitlines():
            if line.strip():
                self.log_view.appendPlainText(line.rstrip())


    def _on_download_progress(self, done: float, total: float, current: str,
                              speed: float) -> None:
        done, total, speed = int(done), int(total), float(speed)
        if total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(min(1000, int(done / total * 1000)))
            text = f"{_human_bytes(done)} / {_human_bytes(total)}（{done / total * 100:.1f}%）"
            if speed > 0:
                text += f" · {_human_bytes(speed)}/s · 剩 {_human_eta((total - done) / speed)}"
        else:
            self.progress.setRange(0, 0)
            text = f"已下载 {_human_bytes(done)}"
            if speed > 0:
                text += f" · {_human_bytes(speed)}/s"
        if current:
            text += f" · {os.path.basename(current)}"
        self.download_label.setText(text)
    def _one_done(self, key: str, ok: bool, error: str) -> None:
        label = asr_models.MODELS[key].label if key in asr_models.MODELS else key
        self._append_log(("✅ " if ok else "❌ ") + label + ("" if ok else f"：{error}"))
        self.refresh()

    def cancel_download(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self._append_log("正在取消下载…（当前文件结束后停止，已下载部分保留）")
            self.btn_cancel_download.setEnabled(False)

    def _worker_finished(self) -> None:
        """QThread 真正结束后再释放，避免 Destroyed while thread is still running。"""
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.deleteLater()
        self.refresh()

    def _all_done(self, ok: bool) -> None:
        self.progress.setVisible(False)
        self.download_label.setVisible(False)
        self.btn_cancel_download.setEnabled(False)
        self.refresh()
        if ok:
            # 下载完把默认档位写一遍，避免用户选了 0.6b 却只下了 1.7b 的情况
            active = str(asr_models._config("asr.qwen_model", "1.7b"))
            if asr_models.ready_for(active):
                update_key("asr.backend", "qwen", add_missing=True)
                self._append_log("✅ 模型已就绪，ASR 后端已切到 Qwen（可在设置里改回自动）。")
            else:
                self._append_log("⚠️ 当前档位的模型仍不完整，请检查上面的错误。")

    def _download_active(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def _refuse_close(self) -> None:
        self._append_log("下载进行中：请先点「取消下载」，等当前文件结束后再关闭窗口。")
        QMessageBox.information(
            self, "正在下载",
            "下载线程还在运行，直接关闭会导致程序崩溃。\n"
            "请先点「取消下载」，等当前文件结束后再关闭。")

    def reject(self):  # noqa: N802 - Qt 命名
        # 「关闭」按钮与 Esc 都走 reject()，不一定触发 closeEvent
        if self._download_active():
            self._refuse_close()
            return
        super().reject()

    def closeEvent(self, event):  # noqa: N802
        if self._download_active():
            self._append_log("下载进行中，请先取消下载再关闭。")
            event.ignore()
            return
        super().closeEvent(event)
