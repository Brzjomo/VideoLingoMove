"""设置对话框：改 config.yaml 的高频项（ASR、语言、断句/润色、烧录、价格、API）。

原则：只写"用户会改"的键，其余留在 config.yaml；写回走 `update_key(add_missing=True)`，
旧配置文件也能迁移，注释由 ruamel 保留。
"""

from __future__ import annotations

import json

import subprocess
import sys
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QDoubleSpinBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
    QVBoxLayout,
)

from core.config_utils import load_key_or, update_key

LANGUAGES = [("自动检测", "auto"), ("简体中文", "zh"), ("English", "en"), ("日本語", "ja"),
             ("한국어", "ko"), ("Español", "es"), ("Русский", "ru"), ("Français", "fr"),
             ("Deutsch", "de"), ("Português", "pt"), ("Italiano", "it")]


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

        self.source_language = QComboBox()
        for label, code in LANGUAGES:
            self.source_language.addItem(label, code)
        current_source = str(load_key_or("whisper.language", "auto") or "auto")
        self.source_language.setCurrentIndex(max(0, self.source_language.findData(current_source)))
        self.source_language.setToolTip("auto 时 Qwen 会先探测语言再决定 ASR 后端")
        lang_form.addRow("源语言", self.source_language)
        self.source_hint = QLabel("源语言在侧边栏/运行前设置，自动识别时由 ASR 探测")
        self.source_hint.setStyleSheet("color: gray")
        lang_form.addRow("", self.source_hint)

        self.transcription_only = QCheckBox("仅转录（不翻译，只出原文字幕）")
        self.transcription_only.setChecked(bool(load_key_or("transcription_only", False)))
        lang_form.addRow("", self.transcription_only)

        self.llm_split = QCheckBox("LLM 断句优化（关闭后零 LLM，断行略生硬）")
        self.llm_split.setChecked(bool(load_key_or("llm_sentence_split", True)))
        self.llm_split.setToolTip("关闭后 step3/step5 都不再调用 LLM，断行会略生硬，但断句费用为 0")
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

        self.copy_subtitle = QCheckBox("把字幕复制到视频原目录（同名 .srt）")
        self.copy_subtitle.setChecked(bool(load_key_or("subtitle.copy_to_source_dir", False)))
        self.copy_subtitle.setToolTip("处理完成后，视频旁边会多一个同名 .srt，播放器可直接加载")
        lang_form.addRow("", self.copy_subtitle)
        self.copy_which = QComboBox()
        self.copy_which.addItem("译文在上（翻译-原文）", "trans_src")
        self.copy_which.addItem("原文在上（原文-翻译）", "src_trans")
        self.copy_which.addItem("只有译文（纯译文字幕）", "trans")
        current_which = str(load_key_or("subtitle.copy_to_source_which", "trans_src") or "trans_src")
        self.copy_which.setCurrentIndex(max(0, self.copy_which.findData(current_which)))
        self.copy_which.setEnabled(self.copy_subtitle.isChecked())
        self.copy_subtitle.toggled.connect(self.copy_which.setEnabled)
        lang_form.addRow("复制哪份字幕", self.copy_which)

        self.skip_with_subtitle = QCheckBox("视频旁已有同名 .srt 时跳过（不加入队列）")
        self.skip_with_subtitle.setChecked(
            bool(load_key_or("subtitle.skip_if_source_has_subtitle", False)))
        self.skip_with_subtitle.setToolTip(
            "拖入文件/文件夹时，如果同目录下已存在 <视频名>.srt，就不把该视频加入队列；"
            "适合批量处理时跳过已经配好字幕的视频。对已在队列里的任务不生效。")
        lang_form.addRow("", self.skip_with_subtitle)
        self.utterance_mode = QCheckBox("整段翻译（按 ASR 分段整体翻译，再按译文切字幕）")
        self.utterance_mode.setChecked(bool(load_key_or("translation.utterance_mode", False)))
        self.utterance_mode.setToolTip("关闭时走逐句流程；开启后不再先按原文切句，按 ASR 分段保留上下文整体翻译")
        lang_form.addRow("", self.utterance_mode)
        dubbing_row = QHBoxLayout()
        self.dubbing = QCheckBox("生成配音（副音轨，保留原音）")
        self.dubbing.setChecked(bool(load_key_or("dubbing.enabled", False)))
        self.dubbing.setToolTip(
            "用 Ming-3.0-tts 生成译文配音，默认作为第 2 条音轨写入成片（原视频已有音轨时"
            "自动后移，不覆盖原音）；可在「配音设置」里改成替换指定音轨")
        dubbing_button = QPushButton("配音设置…")
        dubbing_button.clicked.connect(self._open_dubbing_settings)
        dubbing_row.addWidget(self.dubbing, 1)
        dubbing_row.addWidget(dubbing_button)
        lang_form.addRow("", dubbing_row)
        layout.addWidget(lang_box)

        api_row = QHBoxLayout()
        self.api_label = QLabel(self._api_summary())
        api_button = QPushButton("模型 API 设置…")
        api_button.clicked.connect(self._open_api_settings)
        api_row.addWidget(self.api_label, 1)
        api_row.addWidget(api_button)
        layout.addLayout(api_row)

        price_box = QGroupBox("价格（元 / 百万 tokens，可自行修改）")
        price_form = QFormLayout(price_box)
        from core import pricing as _pricing

        self.price_table = _pricing.load_pricing()
        self.price_model = QComboBox()
        for name in self.price_table["models"]:
            self.price_model.addItem(name, name)
        price_form.addRow("模型", self.price_model)

        self.price_hit_peak = QDoubleSpinBox(); self.price_hit_off = QDoubleSpinBox()
        self.price_miss_peak = QDoubleSpinBox(); self.price_miss_off = QDoubleSpinBox()
        self.price_out_peak = QDoubleSpinBox(); self.price_out_off = QDoubleSpinBox()
        for box in (self.price_hit_peak, self.price_hit_off, self.price_miss_peak,
                    self.price_miss_off, self.price_out_peak, self.price_out_off):
            box.setDecimals(3)
            box.setRange(0, 10000)
            box.setSingleStep(0.1)
        hit_row = QHBoxLayout(); hit_row.addWidget(QLabel("高峰")); hit_row.addWidget(self.price_hit_peak)
        hit_row.addWidget(QLabel("空闲")); hit_row.addWidget(self.price_hit_off)
        price_form.addRow("缓存命中", hit_row)
        miss_row = QHBoxLayout(); miss_row.addWidget(QLabel("高峰")); miss_row.addWidget(self.price_miss_peak)
        miss_row.addWidget(QLabel("空闲")); miss_row.addWidget(self.price_miss_off)
        price_form.addRow("缓存未命中", miss_row)
        out_row = QHBoxLayout(); out_row.addWidget(QLabel("高峰")); out_row.addWidget(self.price_out_peak)
        out_row.addWidget(QLabel("空闲")); out_row.addWidget(self.price_out_off)
        price_form.addRow("输出", out_row)

        self.price_windows = QLineEdit(", ".join(self.price_table["windows"]["peak"]))
        self.price_windows.setToolTip("北京时间高峰时段，逗号分隔，例如 09:00-12:00, 14:00-18:00")
        price_form.addRow("高峰时段", self.price_windows)
        self.price_timezone = QLineEdit(str(self.price_table.get("timezone", "Asia/Shanghai")))
        price_form.addRow("时区", self.price_timezone)

        price_buttons = QHBoxLayout()
        self.price_reset = QPushButton("恢复默认值")
        self.price_reset.clicked.connect(self._reset_prices)
        price_buttons.addWidget(self.price_reset)
        price_buttons.addStretch(1)
        price_form.addRow("", price_buttons)
        layout.addWidget(price_box)

        self.price_model.currentIndexChanged.connect(self._load_prices)
        self._load_prices()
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

        clean_box = QGroupBox("清理")
        clean_form = QFormLayout(clean_box)
        self.cache_label = QLabel(self._cache_text())
        cache_button = QPushButton("清理转录缓存")
        cache_button.clicked.connect(self._clear_cache)
        cache_row = QHBoxLayout(); cache_row.addWidget(self.cache_label, 1); cache_row.addWidget(cache_button)
        clean_form.addRow("转录缓存", cache_row)
        self.results_label = QLabel(self._results_text())
        results_button = QPushButton("清空结果目录…")
        results_button.clicked.connect(self._clear_results)
        results_row = QHBoxLayout(); results_row.addWidget(self.results_label, 1); results_row.addWidget(results_button)
        clean_form.addRow("结果目录", results_row)
        layout.addWidget(clean_box)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # ------------------------------------------------------------ 辅助 ----

    def _api_summary(self) -> str:
        model = str(load_key_or("api.model", "") or "未配置")
        return f"模型：{model}"

    def _open_api_settings(self) -> None:
        from app.api_settings import APISettingsDialog

        APISettingsDialog(self).exec()

    def _open_dubbing_settings(self) -> None:
        from app.dubbing_settings import DubbingSettingsDialog

        DubbingSettingsDialog(self).exec()
        self.dubbing.setChecked(bool(load_key_or("dubbing.enabled", False)))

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

    def _current_price_model(self) -> str:
        return self.price_model.currentData() or self.price_model.currentText()

    def _load_prices(self) -> None:
        model = self._current_price_model()
        entry = self.price_table["models"].get(model)
        if not entry:
            return
        for box, kind, tier in (
            (self.price_hit_peak, "input_cache_hit", "peak"),
            (self.price_hit_off, "input_cache_hit", "off_peak"),
            (self.price_miss_peak, "input_cache_miss", "peak"),
            (self.price_miss_off, "input_cache_miss", "off_peak"),
            (self.price_out_peak, "output", "peak"),
            (self.price_out_off, "output", "off_peak"),
        ):
            box.setValue(float(entry.get(kind, {}).get(tier, 0)))

    def _reset_prices(self) -> None:
        from core import pricing as _pricing

        model = self._current_price_model()
        entry = _pricing.DEFAULT_PRICING["models"].get(model)
        if not entry:
            QMessageBox.information(self, "没有默认值", f"{model} 不在内置价目表里，请手动填写。")
            return
        self.price_table["models"][model] = json.loads(json.dumps(entry))
        self._load_prices()

    def _cache_text(self) -> str:
        from app import cleanup

        info = cleanup.cache_info()
        return f"{info['entries']} 个视频缓存，{info['bytes'] / 1e9:.2f} GB"

    def _results_text(self) -> str:
        from app import cleanup

        info = cleanup.results_info()
        return f"{info['folders']} 个结果，{info['bytes'] / 1e9:.2f} GB"

    def _clear_cache(self) -> None:
        from app import cleanup

        answer = QMessageBox.question(
            self, "清理转录缓存",
            "删除 .cache/asr 下的转录缓存？下次需要重新识别。\n"
            "不会影响时长估算历史（.state/estimate_history.json）。")
        if answer == QMessageBox.StandardButton.Yes:
            cleanup.clear_cache()
            self.cache_label.setText(self._cache_text())

    def _clear_results(self) -> None:
        from app import cleanup

        answer = QMessageBox.question(
            self, "清空结果目录",
            "删除 results 下的所有成片、字幕与台账？此操作不可恢复。\n"
            "不会影响时长估算历史（.state/estimate_history.json）。")
        if answer == QMessageBox.StandardButton.Yes:
            removed = cleanup.clear_results()
            self.results_label.setText(self._results_text())
            QMessageBox.information(self, "已清空", f"删除了 {removed} 个结果目录。")
    def _save_prices(self) -> bool:
        from core import pricing as _pricing

        windows = [part.strip() for part in self.price_windows.text().split(",") if part.strip()]
        for window in windows:
            try:
                _pricing.parse_window(window)
            except ValueError as error:
                QMessageBox.warning(self, "高峰时段格式不对", f"{window}：{error}")
                return False
        if not windows:
            QMessageBox.warning(self, "高峰时段为空", "至少填一个时段，例如 09:00-12:00")
            return False
        model = self._current_price_model()
        values = {
            f"pricing.models.{model}.input_cache_hit.peak": self.price_hit_peak.value(),
            f"pricing.models.{model}.input_cache_hit.off_peak": self.price_hit_off.value(),
            f"pricing.models.{model}.input_cache_miss.peak": self.price_miss_peak.value(),
            f"pricing.models.{model}.input_cache_miss.off_peak": self.price_miss_off.value(),
            f"pricing.models.{model}.output.peak": self.price_out_peak.value(),
            f"pricing.models.{model}.output.off_peak": self.price_out_off.value(),
            "pricing.windows.peak": windows,
            "pricing.timezone": self.price_timezone.text().strip() or "Asia/Shanghai",
        }
        for key, value in values.items():
            update_key(key, value, add_missing=True)
        return True
    def _save(self) -> None:
        updates = {
            "asr.backend": self.backend.currentData(),
            "asr.qwen_model": self.qwen_size.currentData(),
            "asr.offline_dir": self.offline_dir.text().strip(),
            "target_language": self.target_language.text().strip() or "简体中文",
            "whisper.language": self.source_language.currentData(),
            "transcription_only": self.transcription_only.isChecked(),
            "llm_sentence_split": self.llm_split.isChecked(),
            "subtitle.polish_translation": self.polish.isChecked(),
            "output.burn_subtitles": self.burn.isChecked(),
            "translation.utterance_mode": self.utterance_mode.isChecked(),
            "dubbing.enabled": self.dubbing.isChecked(),
            "subtitle.copy_to_source_dir": self.copy_subtitle.isChecked(),
            "subtitle.copy_to_source_which": self.copy_which.currentData() or "trans_src",
            "subtitle.skip_if_source_has_subtitle": self.skip_with_subtitle.isChecked(),
            "output.results_dir": self.results_dir.text().strip() or "./results",
        }
        if not self._save_prices():
            return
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
