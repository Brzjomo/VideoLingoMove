"""设置对话框：改 config.yaml 的高频项（ASR、语言、断句/润色、烧录、价格、API）。

原则：只写"用户会改"的键，其余留在 config.yaml；写回走 `update_key(add_missing=True)`，
旧配置文件也能迁移，注释由 ruamel 保留。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
    QVBoxLayout,
)

from core.config_utils import load_key_or, update_key


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)

        asr_box = QGroupBox("语音识别（ASR）")
        asr_form = QFormLayout(asr_box)
        self.backend = QComboBox()
        self.backend.addItem("自动（按识别语言）", "auto")
        self.backend.addItem("Qwen3-ASR（本地）", "qwen")
        self.backend.addItem("Whisper（本地）", "whisper")
        current = str(load_key_or("asr.backend", "auto"))
        index = max(0, self.backend.findData(current if current in ("auto", "qwen", "whisper") else "auto"))
        self.backend.setCurrentIndex(index)
        asr_form.addRow("后端", self.backend)

        self.qwen_size = QComboBox()
        self.qwen_size.addItem("1.7B（更准，约 5GB 显存）", "1.7b")
        self.qwen_size.addItem("0.6B（省显存，约 2.5GB）", "0.6b")
        size = str(load_key_or("asr.qwen_model", "1.7b"))
        self.qwen_size.setCurrentIndex(max(0, self.qwen_size.findData(size)))
        asr_form.addRow("Qwen 档位", self.qwen_size)

        model_row = QHBoxLayout()
        self.model_status = QLabel(self._model_summary())
        model_button = QPushButton("模型管理…")
        model_button.clicked.connect(self._open_model_manager)
        model_row.addWidget(self.model_status, 1)
        model_row.addWidget(model_button)
        asr_form.addRow("模型", model_row)

        offline_row = QHBoxLayout()
        self.offline_dir = QLineEdit(str(load_key_or("asr.offline_dir", "")))
        self.offline_dir.setPlaceholderText("留空 = 用项目内 _model_cache/qwen3_asr")
        offline_browse = QPushButton("选择…")
        offline_browse.clicked.connect(self._choose_offline_dir)
        offline_row.addWidget(self.offline_dir, 1)
        offline_row.addWidget(offline_browse)
        asr_form.addRow("离线模型目录", offline_row)

        tools_row = QHBoxLayout()
        check_button = QPushButton("体检环境")
        check_button.clicked.connect(lambda: self._launch_tool(["--check"]))
        repair_button = QPushButton("修复环境…")
        repair_button.clicked.connect(self._repair)
        tools_row.addWidget(check_button)
        tools_row.addWidget(repair_button)
        tools_row.addStretch(1)
        asr_form.addRow("诊断", tools_row)
        layout.addWidget(asr_box)

        lang_box = QGroupBox("语言与字幕")
        lang_form = QFormLayout(lang_box)
        self.target_language = QLineEdit(str(load_key_or("target_language", "简体中文")))
        lang_form.addRow("目标语言", self.target_language)
        self.source_hint = QLabel("源语言在侧边栏/运行前设置，自动识别时由 ASR 探测")
        self.source_hint.setStyleSheet("color: gray")
        lang_form.addRow("", self.source_hint)

        self.transcription_only = QCheckBox("仅转录（不翻译，只出原文字幕）")
        self.transcription_only.setChecked(bool(load_key_or("transcription_only", False)))
        lang_form.addRow("", self.transcription_only)

        self.llm_split = QCheckBox("LLM 断句优化（关闭后零 LLM，断行略生硬）")
        self.llm_split.setChecked(bool(load_key_or("llm_sentence_split", True)))
        lang_form.addRow("", self.llm_split)

        self.polish = QCheckBox("字幕润色（逐行润色译文，额外消耗 token）")
        self.polish.setChecked(bool(load_key_or("subtitle.polish_translation", False)))
        lang_form.addRow("", self.polish)

        self.burn = QCheckBox("压制字幕（关闭只产出字幕文件）")
        burn_value = load_key_or("output.burn_subtitles")
        if burn_value is None:
            burn_value = str(load_key_or("resolution", "1920x1080")) != "0x0"
        self.burn.setChecked(bool(burn_value))
        lang_form.addRow("", self.burn)
        layout.addWidget(lang_box)

        api_box = QGroupBox("模型 API（翻译）")
        api_form = QFormLayout(api_box)
        self.api_base = QLineEdit(str(load_key_or("api.base_url", "")))
        self.api_key = QLineEdit(str(load_key_or("api.key", "")))
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_model = QLineEdit(str(load_key_or("api.model", "")))
        self.api_workers = QSpinBox()
        self.api_workers.setRange(1, 16)
        self.api_workers.setValue(int(load_key_or("api.max_workers", 8) or 8))
        self.api_workers.setToolTip("同时发出的 LLM 请求数；太高容易触发限流（默认 8）")
        api_form.addRow("Base URL", self.api_base)
        api_form.addRow("API Key", self.api_key)
        api_form.addRow("模型", self.api_model)
        api_form.addRow("翻译并发", self.api_workers)
        layout.addWidget(api_box)

        result_box = QGroupBox("输出")
        result_form = QFormLayout(result_box)
        self.results_dir = QLineEdit(str(load_key_or("output.results_dir", "./results")))
        browse = QPushButton("选择…")
        browse.clicked.connect(self._choose_results_dir)
        row = QHBoxLayout()
        row.addWidget(self.results_dir, 1)
        row.addWidget(browse)
        result_form.addRow("结果目录", row)
        layout.addWidget(result_box)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # ------------------------------------------------------------ 辅助 ----

    def _model_summary(self) -> str:
        try:
            from core import asr_models

            state = asr_models.status()
            parts = []
            for key in ("1.7b", "0.6b", "aligner"):
                mark = {"ok": "✓", "partial": "◐", "missing": "✗"}[state[key]["state"]]
                parts.append(f"{key}{mark}")
            return "  ".join(parts)
        except Exception as error:  # noqa: BLE001
            return f"状态未知：{error}"

    def _open_model_manager(self) -> None:
        from app.models_dialog import ModelsDialog

        ModelsDialog(self).exec()
        self.model_status.setText(self._model_summary())

    def _choose_results_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择结果目录", self.results_dir.text() or ".")
        if path:
            self.results_dir.setText(path)

    def _choose_offline_dir(self) -> None:
        start = self.offline_dir.text() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "选择离线模型目录", start)
        if path:
            self.offline_dir.setText(path)

    def _launch_tool(self, arguments) -> None:
        """在独立控制台里跑 installer.py（体检/修复），不阻塞设置窗口。"""
        command = [sys.executable, str(Path(__file__).resolve().parent.parent / "installer.py"), *arguments]
        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        subprocess.Popen(command, cwd=str(Path(__file__).resolve().parent.parent),
                         creationflags=creationflags)

    def _repair(self) -> None:
        answer = QMessageBox.question(
            self, "修复环境",
            "将重新检查并安装缺失依赖（可能几分钟，需要网络）。\n继续吗？",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._launch_tool(["--force", "--no-launch", "--no-shortcut"])

    def _save(self) -> None:
        updates = {
            "asr.backend": self.backend.currentData(),
            "asr.qwen_model": self.qwen_size.currentData(),
            "asr.offline_dir": self.offline_dir.text().strip(),
            "target_language": self.target_language.text().strip() or "简体中文",
            "transcription_only": self.transcription_only.isChecked(),
            "llm_sentence_split": self.llm_split.isChecked(),
            "subtitle.polish_translation": self.polish.isChecked(),
            "output.burn_subtitles": self.burn.isChecked(),
            "api.base_url": self.api_base.text().strip(),
            "api.key": self.api_key.text().strip(),
            "api.model": self.api_model.text().strip(),
            "api.max_workers": int(self.api_workers.value()),
            "output.results_dir": self.results_dir.text().strip() or "./results",
        }
        failures = []
        for key, value in updates.items():
            try:
                update_key(key, value, add_missing=True)
            except Exception as error:  # noqa: BLE001
                failures.append(f"{key}: {error}")
        if failures:
            QMessageBox.warning(self, "部分设置未保存", "\n".join(failures))
        else:
            self.accept()
