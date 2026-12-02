"""独立配音设置窗口。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QVBoxLayout,
)

from core.config_utils import load_key_or, update_key
from core.dubbing.reference import list_voice_presets


class DubbingSettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("配音设置")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.enabled = QCheckBox("生成配音（副音轨）")
        self.enabled.setChecked(bool(load_key_or("dubbing.enabled", False)))
        form.addRow("", self.enabled)

        self.backend = QComboBox()
        self.backend.addItem("Ming-3.0-tts（本地）", "ming")
        form.addRow("配音后端", self.backend)

        self.repo = QLineEdit(str(load_key_or("dubbing.ming_repo", r"M:\Ming-3.0-tts")))
        repo_row = QHBoxLayout()
        repo_row.addWidget(self.repo, 1)
        repo_browse = QPushButton("选择…")
        repo_browse.clicked.connect(self._browse_repo)
        repo_row.addWidget(repo_browse)
        form.addRow("Ming 目录", repo_row)

        self.python = QLineEdit(str(load_key_or(
            "dubbing.ming_python", r"M:\Ming-3.0-tts\venv_tiny\Scripts\python.exe")))
        py_row = QHBoxLayout()
        py_row.addWidget(self.python, 1)
        py_browse = QPushButton("选择…")
        py_browse.clicked.connect(self._browse_python)
        py_row.addWidget(py_browse)
        form.addRow("Ming Python", py_row)

        self.model = QLineEdit(str(load_key_or(
            "dubbing.model", r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b")))
        model_row = QHBoxLayout()
        model_row.addWidget(self.model, 1)
        model_browse = QPushButton("选择…")
        model_browse.clicked.connect(self._browse_model)
        model_row.addWidget(model_browse)
        form.addRow("模型目录", model_row)

        self.device = QComboBox()
        self.device.setEditable(True)
        for item in ("cuda:0", "cuda:1", "cpu"):
            self.device.addItem(item)
        self.device.setCurrentText(str(load_key_or("dubbing.device", "cuda:0")))
        form.addRow("设备", self.device)

        self.voice_mode = QComboBox()
        self.voice_mode.addItem("自动从视频截取音色", "auto")
        self.voice_mode.addItem("使用 Ming 现有音色", "preset")
        current_mode = str(load_key_or("dubbing.voice_mode", "auto") or "auto")
        self.voice_mode.setCurrentIndex(max(0, self.voice_mode.findData(current_mode)))
        self.voice_mode.currentIndexChanged.connect(self._sync_voice_controls)
        form.addRow("音色来源", self.voice_mode)

        self.preset = QComboBox()
        self.preset_refresh = QPushButton("刷新")
        self.preset_refresh.clicked.connect(self._reload_presets)
        preset_row = QHBoxLayout()
        preset_row.addWidget(self.preset, 1)
        preset_row.addWidget(self.preset_refresh)
        form.addRow("现有音色", preset_row)
        self.preset_hint = QLabel("会读取 Ming 内置音色和 Studio 上传音色（studio/data/uploads），新增后刷新即可")
        self.preset_hint.setStyleSheet("color: gray")
        form.addRow("", self.preset_hint)

        self.max_speedup = QDoubleSpinBox()
        self.max_speedup.setRange(1.0, 2.0)
        self.max_speedup.setSingleStep(0.05)
        self.max_speedup.setValue(float(load_key_or("dubbing.max_speedup", 1.15) or 1.15))
        self.max_speedup.setToolTip("配音比字幕长时最多加速到多少；过大会影响听感")
        form.addRow("最大加速", self.max_speedup)

        self.merge_gap = QDoubleSpinBox()
        self.merge_gap.setRange(0.0, 2.0)
        self.merge_gap.setSingleStep(0.05)
        self.merge_gap.setValue(float(load_key_or("dubbing.merge_max_gap", 0.35) or 0.35))
        form.addRow("短句合并间隔", self.merge_gap)

        self.overwrite = QCheckBox("直接写回原视频（覆盖原文件，不备份）")
        self.overwrite.setChecked(bool(load_key_or("dubbing.overwrite_source", False)))
        self.overwrite.setToolTip("关闭时新建 <视频名>_dub.mp4；开启时把配音写入原视频路径")
        form.addRow("", self.overwrite)
        warning = QLabel("⚠ 开启“直接写回”会覆盖原视频，操作不可恢复")
        warning.setStyleSheet("color: #c0392b")
        form.addRow("", warning)

        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._reload_presets()
        self._sync_voice_controls()

    def _reload_presets(self) -> None:
        current = str(load_key_or("dubbing.voice_preset", "") or "")
        self.preset.clear()
        self.preset.addItem("— 选择 —", "")
        for item in list_voice_presets(self.repo.text().strip()):
            self.preset.addItem(item["name"], item["id"])
        index = self.preset.findData(current)
        if index < 0 and current:
            for i in range(self.preset.count()):
                if self.preset.itemText(i) == current:
                    index = i
                    break
        self.preset.setCurrentIndex(max(0, index))
        self.preset.setEnabled(self.voice_mode.currentData() == "preset")

    def _sync_voice_controls(self) -> None:
        enabled = self.voice_mode.currentData() == "preset"
        self.preset.setEnabled(enabled)
        self.preset_refresh.setEnabled(enabled)

    def _browse_repo(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择 Ming-3.0-tts 目录", self.repo.text() or ".")
        if path:
            self.repo.setText(path)
            self._reload_presets()

    def _browse_python(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Ming Python", self.python.text() or ".", "Python (python.exe python*)")
        if path:
            self.python.setText(path)

    def _browse_model(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择模型目录", self.model.text() or ".")
        if path:
            self.model.setText(path)

    def _save(self) -> None:
        if self.voice_mode.currentData() == "preset" and not self.preset.currentData():
            QMessageBox.warning(self, "未选择音色", "请选择一个现有音色，或改回自动截取。")
            return
        if self.overwrite.isChecked():
            answer = QMessageBox.warning(
                self, "确认覆盖原视频",
                "开启后会把配音直接写入原视频路径，原文件会被覆盖且不备份。\n继续保存吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        values = {
            "dubbing.enabled": self.enabled.isChecked(),
            "dubbing.provider": self.backend.currentData(),
            "dubbing.ming_repo": self.repo.text().strip(),
            "dubbing.ming_python": self.python.text().strip(),
            "dubbing.model": self.model.text().strip(),
            "dubbing.device": self.device.currentText().strip() or "cuda:0",
            "dubbing.voice_mode": self.voice_mode.currentData(),
            "dubbing.voice_preset": self.preset.currentData() or "",
            "dubbing.max_speedup": float(self.max_speedup.value()),
            "dubbing.merge_max_gap": float(self.merge_gap.value()),
            "dubbing.overwrite_source": self.overwrite.isChecked(),
        }
        try:
            for key, value in values.items():
                update_key(key, value, add_missing=True)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(error).__name__}: {error}")
            return
        self.accept()
