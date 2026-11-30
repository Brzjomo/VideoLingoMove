"""模型管理对话框：看状态、下载缺失模型、首次启动引导。

下载走 `core.asr_models`（魔搭优先、断点续传、分片校验），在 QThread 里跑，
进度通过 `download(log=...)` 的日志回调显示；不阻塞 UI。
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core import asr_models
from core.config_utils import update_key


class DownloadWorker(QThread):
    log = Signal(str)
    one_done = Signal(str, bool, str)
    all_done = Signal(bool)

    def __init__(self, keys, source="auto", parent=None):
        super().__init__(parent)
        self.keys = list(keys)
        self.source = source

    def run(self):  # noqa: D401 - QThread 入口
        ok_all = True
        for key in self.keys:
            try:
                asr_models.download(key, source=self.source, log=self.log.emit)
                self.one_done.emit(key, True, "")
            except Exception as error:  # noqa: BLE001 - 失败要显示在窗口里
                ok_all = False
                self.one_done.emit(key, False, f"{type(error).__name__}: {error}")
        self.all_done.emit(ok_all)


class ModelsDialog(QDialog):
    """`startup=True` 时带引导文案，说明首次使用为什么要下 8.4GB。"""

    def __init__(self, parent=None, startup: bool = False):
        super().__init__(parent)
        self.setWindowTitle("模型管理")
        self.resize(760, 520)
        self.worker: DownloadWorker | None = None
        self._startup = startup

        layout = QVBoxLayout(self)
        if startup:
            hint = QLabel(
                "首次使用需要先下载本地 ASR 模型（约 8.4 GB，只需一次）：\n"
                "魔搭（ModelScope）优先，下载中断可续传；也可以稍后在「模型…」里再下。"
            )
        else:
            hint = QLabel("模型存放在项目内的 asr.model_dir，可在设置里改成离线目录。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["模型", "状态", "占用", "路径"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)  # 不确定进度：下载日志按 512MB 报一次
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setVisible(False)
        layout.addWidget(self.log_view, 1)

        buttons = QHBoxLayout()
        self.btn_missing = QPushButton("下载缺失项")
        self.btn_all = QPushButton("下载全部")
        self.btn_refresh = QPushButton("刷新")
        buttons.addWidget(self.btn_missing)
        buttons.addWidget(self.btn_all)
        buttons.addWidget(self.btn_refresh)
        buttons.addStretch(1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)
        self.buttons.accepted.connect(self.accept)
        buttons.addWidget(self.buttons)
        layout.addLayout(buttons)

        self.btn_missing.clicked.connect(self.download_missing)
        self.btn_all.clicked.connect(self.download_all)
        self.btn_refresh.clicked.connect(self.refresh)
        self.refresh()

    # ------------------------------------------------------------ 展示 ----

    def refresh(self) -> None:
        state = asr_models.status()
        self.table.setRowCount(len(state))
        for row, (key, item) in enumerate(state.items()):
            self.table.setItem(row, 0, QTableWidgetItem(item["label"]))
            state_text = {"ok": "已就绪", "partial": "未下完", "missing": "未下载"}[item["state"]]
            self.table.setItem(row, 1, QTableWidgetItem(state_text))
            self.table.setItem(row, 2, QTableWidgetItem(f"{item['bytes'] / 1e9:.2f} GB"))
            self.table.setItem(row, 3, QTableWidgetItem(item["path"] or "-"))
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

        active = str(asr_models._config("asr.qwen_model", "1.7b"))
        ready = asr_models.ready_for(active)
        missing = [key for key, item in state.items() if item["state"] != "ok"]
        self.btn_missing.setEnabled(bool(missing) and self.worker is None)
        self.btn_all.setEnabled(bool(missing) and self.worker is None)
        self.btn_refresh.setEnabled(self.worker is None)
        self.btn_missing.setText(
            f"下载缺失项（{len(missing)}）" if missing else "模型已齐全"
        )
        self.setWindowTitle(f"模型管理 — 档位 {active}｜{'可用' if ready else '缺模型'}")

    # ------------------------------------------------------------ 下载 ----

    def _default_keys(self) -> list:
        active = str(asr_models._config("asr.qwen_model", "1.7b"))
        keys = []
        state = asr_models.status()
        if state.get(active, {}).get("state") != "ok":
            keys.append(active)
        if state["aligner"]["state"] != "ok":
            keys.append("aligner")
        return keys

    def download_missing(self) -> None:
        keys = self._default_keys()
        if keys:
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
        self.worker = DownloadWorker(keys, parent=self)
        self.worker.log.connect(self._append_log)
        self.worker.one_done.connect(self._one_done)
        self.worker.all_done.connect(self._all_done)
        self.worker.start()
        self.btn_missing.setEnabled(False)
        self.btn_all.setEnabled(False)
        self.btn_refresh.setEnabled(False)

    def _append_log(self, text: str) -> None:
        for line in str(text).replace("\r", "\n").splitlines():
            if line.strip():
                self.log_view.appendPlainText(line.rstrip())

    def _one_done(self, key: str, ok: bool, error: str) -> None:
        label = asr_models.MODELS[key].label if key in asr_models.MODELS else key
        self._append_log(("✅ " if ok else "❌ ") + label + ("" if ok else f"：{error}"))
        self.refresh()

    def _all_done(self, ok: bool) -> None:
        self.worker = None
        self.progress.setVisible(False)
        self.refresh()
        if ok:
            # 下载完把默认档位写一遍，避免用户选了 0.6b 却只下了 1.7b 的情况
            active = str(asr_models._config("asr.qwen_model", "1.7b"))
            if asr_models.ready_for(active):
                update_key("asr.backend", "qwen", add_missing=True)
                self._append_log("✅ 模型已就绪，ASR 后端已切到 Qwen（可在设置里改回自动）。")
            else:
                self._append_log("⚠️ 当前档位的模型仍不完整，请检查上面的错误。")

    def closeEvent(self, event):  # noqa: N802
        if self.worker is not None and self.worker.isRunning():
            self._append_log("下载进行中，请等待完成后再关闭（中断下次会续传）。")
            event.ignore()
            return
        super().closeEvent(event)
