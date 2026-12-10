"""独立配音设置窗口。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSpinBox, QVBoxLayout,
)

from core.config_utils import load_key_or, update_key
from core.dubbing.reference import list_voice_presets, ming_runtime_problem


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

        self.loudness_mode = QComboBox()
        self.loudness_mode.addItem("标准化到标准响度（推荐，不参考原音轨）", "standard")
        self.loudness_mode.addItem("对齐原音轨响度（旧行为）", "source")
        self.loudness_mode.addItem("不处理（TTS 原始电平）", "off")
        current_loudness = self._current_loudness_mode()
        self.loudness_mode.setCurrentIndex(
            max(0, self.loudness_mode.findData(current_loudness)))
        self.loudness_mode.currentIndexChanged.connect(self._sync_loudness_controls)
        form.addRow("响度", self.loudness_mode)

        self.loudness_target = QDoubleSpinBox()
        self.loudness_target.setRange(-30.0, -14.0)
        self.loudness_target.setSingleStep(0.5)
        self.loudness_target.setDecimals(1)
        self.loudness_target.setSuffix(" LUFS")
        self.loudness_target.setValue(self._current_loudness_target())
        self.loudness_target.setToolTip("目标 integrated loudness；数值越大越响")
        form.addRow("目标响度", self.loudness_target)

        self.loudness_hint = QLabel()
        self.loudness_hint.setStyleSheet("color: gray")
        self.loudness_hint.setWordWrap(True)
        form.addRow("", self.loudness_hint)

        self.track_mode = QComboBox()
        self.track_mode.addItem("自动：从第 2 轨起找空位，不覆盖已有音轨", "auto")
        self.track_mode.addItem("替换指定音轨（丢弃该轨内容）", "replace")
        current_track_mode = str(load_key_or("dubbing.track_mode", "auto") or "auto")
        if current_track_mode in ("replace", "overwrite"):
            current_track_mode = "replace"
        self.track_mode.setCurrentIndex(
            max(0, self.track_mode.findData(current_track_mode)))
        self.track_mode.currentIndexChanged.connect(self._sync_track_controls)
        form.addRow("音轨位置", self.track_mode)

        self.replace_track = QSpinBox()
        self.replace_track.setRange(1, 20)
        try:
            replace_default = int(float(load_key_or("dubbing.replace_track", 2) or 2))
        except (TypeError, ValueError):
            replace_default = 2
        self.replace_track.setValue(replace_default)
        self.replace_track.setToolTip("替换模式：配音占据第几音轨（从 1 开始）")
        self.replace_track.valueChanged.connect(self._sync_track_controls)
        form.addRow("替换第几音轨", self.replace_track)

        self.track_hint = QLabel()
        self.track_hint.setStyleSheet("color: gray")
        self.track_hint.setWordWrap(True)
        form.addRow("", self.track_hint)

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
        self._sync_track_controls()
        self._sync_loudness_controls()

    def _reload_presets(self) -> None:
        current = str(load_key_or("dubbing.voice_preset", "") or "")
        self.preset.clear()
        self.preset.addItem("— 选择 —", "")
        presets = list_voice_presets(self.repo.text().strip())
        for item in presets:
            self.preset.addItem(item["name"], item["id"])
        if not presets:
            # Ming 目录（常在外置盘上）不可用时，音色列表会整个为空；直接说明原因，
            # 否则用户只会看到「没有音色」，误以为音色被删了。
            problem = ming_runtime_problem(self.repo.text().strip())
            if problem:
                self.preset.addItem("（Ming 目录不可用，请检查磁盘是否断开）",
                                    "__ming_unavailable__")
                item = self.preset.model().item(self.preset.count() - 1)
                if item is not None:
                    item.setEnabled(False)
                self.preset.setToolTip(problem)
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

    def _sync_track_controls(self) -> None:
        replace = self.track_mode.currentData() == "replace"
        self.replace_track.setEnabled(replace)
        if replace:
            slot = int(self.replace_track.value())
            if slot == 1:
                self.track_hint.setText(
                    "第 1 轨通常是原声：替换后原声会被丢弃，且不可恢复。")
            else:
                self.track_hint.setText(
                    f"配音会占据第 {slot} 轨并丢弃该轨原有内容；其余音轨保留。")
        else:
            self.track_hint.setText(
                "原视频只有 1 条音轨时配音放第 2 轨；已有 N 条音轨时继续追加到"
                "第 N+1 轨，原有音轨全部保留。")

    def _sync_loudness_controls(self) -> None:
        mode = str(self.loudness_mode.currentData() or "standard")
        self.loudness_target.setEnabled(mode == "standard")
        if mode == "standard":
            self.loudness_hint.setText(
                "所有句子（含单字/双字短句）都归一到同一响度。-16 LUFS 接近手机、"
                "电脑、电视默认音量下的听感；-20~-14 都可，数值越大越响。")
        elif mode == "source":
            self.loudness_hint.setText(
                "旧行为：整轨响度对齐原音轨，切换音轨时音量差最小；原音很轻时配音也会偏轻。")
        else:
            self.loudness_hint.setText(
                "不做响度处理：保留 TTS 原始电平，句间音量差和短句偏响都会留下。")

    @staticmethod
    def _current_loudness_mode() -> str:
        """读当前响度模式；旧配置只有 normalize_loudness 时按它映射。"""
        mode = str(load_key_or("dubbing.loudness_mode", "") or "").strip().lower()
        aliases = {
            "standard": "standard", "auto": "standard", "normalize": "standard",
            "source": "source", "match_source": "source", "match-source": "source",
            "original": "source", "off": "off", "none": "off", "disabled": "off",
        }
        if mode in aliases:
            return aliases[mode]
        legacy = load_key_or("dubbing.normalize_loudness", None)
        if legacy is None:
            return "standard"
        return "standard" if bool(legacy) else "off"

    @staticmethod
    def _current_loudness_target() -> float:
        try:
            value = float(load_key_or("dubbing.loudness_target", -16.0))
        except (TypeError, ValueError):
            return -16.0
        return max(-30.0, min(-14.0, value))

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
            "dubbing.loudness_mode": self.loudness_mode.currentData(),
            "dubbing.loudness_target": float(self.loudness_target.value()),
            "dubbing.track_mode": self.track_mode.currentData(),
            "dubbing.replace_track": int(self.replace_track.value()),
            "dubbing.overwrite_source": self.overwrite.isChecked(),
        }
        try:
            for key, value in values.items():
                update_key(key, value, add_missing=True)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(error).__name__}: {error}")
            return
        self.accept()
