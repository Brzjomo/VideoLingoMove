"""设置对话框：Windows 原生风格左侧导航 + 右侧内容页（16:9 横屏布局）。

原则：只写"用户会改"的键，其余留在 config.yaml；写回走 `update_key(add_missing=True)`，
旧配置文件也能迁移，注释由 ruamel 保留。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QScrollArea, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from app.colab_settings import ColabSettingsPanel
from app.dubbing_settings import DubbingSettingsPanel
from core import config_utils as _config_utils
from core.config_utils import load_key_or, update_key

_DETACHED_STORAGE_WORKERS: set["_StorageStatsWorker"] = set()


class _StorageStatsWorker(QThread):
    """后台统计转录缓存与结果目录大小，避免打开设置弹窗时在 UI 线程扫盘。"""

    ready = Signal(str, str)

    def run(self) -> None:  # noqa: D401 - QThread 入口
        from app import cleanup

        try:
            c_info = cleanup.cache_info()
            cache_txt = f"{c_info['entries']} 个视频缓存，{c_info['bytes'] / 1e9:.2f} GB"
        except Exception as error:  # noqa: BLE001
            cache_txt = f"统计失败：{error}"
        try:
            r_info = cleanup.results_info()
            results_txt = f"{r_info['folders']} 个结果，{r_info['bytes'] / 1e9:.2f} GB"
        except Exception as error:  # noqa: BLE001
            results_txt = f"统计失败：{error}"
        self.ready.emit(cache_txt, results_txt)

LANGUAGES = [("自动检测", "auto"), ("简体中文", "zh"), ("English", "en"), ("日本語", "ja"),
             ("한국어", "ko"), ("Español", "es"), ("Русский", "ru"), ("Français", "fr"),
             ("Deutsch", "de"), ("Português", "pt"), ("Italiano", "it")]

_NAV_QSS = """
QListWidget {
    background: palette(window);
    border: none;
    border-right: 1px solid palette(midlight);
    outline: none;
    padding: 8px 6px;
}
QListWidget::item {
    padding: 9px 12px;
    margin: 2px 0px;
    border-radius: 6px;
}
QListWidget::item:selected {
    background: palette(highlight);
    color: palette(highlighted-text);
    font-weight: 600;
}
"""


class SettingsDialog(QDialog):
    PAGE_GENERAL = 0
    PAGE_LLM = 1
    PAGE_ASR = 2
    PAGE_DUBBING = 3
    PAGE_COLAB = 4
    PAGE_MAINTENANCE = 5

    def __init__(self, parent=None, *, initial_page: int = 0):
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.resize(960, 540)
        self.setMinimumSize(860, 480)
        self._closing = False
        self._asr_status_loaded = False
        self._storage_stats_loaded = False
        self._storage_stats_worker: _StorageStatsWorker | None = None
        self._pending_batch_updates: dict | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.nav = QListWidget()
        self.nav.setFixedWidth(168)
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav.setStyleSheet(_NAV_QSS)
        for title in (
            "常规与字幕",
            "大模型与计费",
            "语音识别（ASR）",
            "配音（TTS）",
            "Colab 算力（TTS）",
            "输出与维护",
        ):
            self.nav.addItem(QListWidgetItem(title))

        self.pages = QStackedWidget()
        self.pages.addWidget(self._wrap_page(
            "常规与字幕", "配置源语言、目标语言以及字幕压制与导出行为",
            self._build_general_page(),
        ))
        self.pages.addWidget(self._wrap_page(
            "大模型（LLM）与计费", "配置翻译与断句使用的大模型 API、翻译策略及 Token 单价",
            self._build_llm_page(),
        ))
        self.pages.addWidget(self._wrap_page(
            "语音识别（ASR）", "选择本地语音识别引擎、离线模型路径与 Qwen GPU 加速选项",
            self._build_asr_page(),
        ))
        self.pages.addWidget(self._wrap_page(
            "配音（TTS）", "配置 Ming-3.0-tts 本地配音、音色、响度与音轨写入",
            self._build_dubbing_page(),
        ))
        self.pages.addWidget(self._wrap_page(
            "Colab 算力（TTS）", "配置 Google Colab 账号余额、GPU 规格、Ming 3.0 权重与自动释放",
            self._build_colab_page(),
        ))
        self.pages.addWidget(self._wrap_page(
            "输出与维护", "管理结果目录、本地缓存与运行环境诊断",
            self._build_maintenance_page(),
        ))

        # 双向同步「常规与字幕」与「配音（TTS）」两处的配音总开关
        self.dubbing.toggled.connect(self.dubbing_panel.enabled.setChecked)
        self.dubbing_panel.enabled.toggled.connect(self.dubbing.setChecked)
        # 双向同步「配音（TTS）」与「Colab 算力（TTS）」两处的算力模式
        self._syncing_exec_mode = False
        self.dubbing_panel.execution_mode.currentIndexChanged.connect(
            lambda _idx: self._sync_exec_mode(self.dubbing_panel.execution_mode, self.colab_panel.execution_mode)
        )
        self.colab_panel.execution_mode.currentIndexChanged.connect(
            lambda _idx: self._sync_exec_mode(self.colab_panel.execution_mode, self.dubbing_panel.execution_mode)
        )
        # 在设置窗内点「配置 Colab 算力 →」直接切到 Colab 算力页，避免弹窗套弹窗
        try:
            self.dubbing_panel.btn_colab_config.clicked.disconnect()
        except Exception:
            pass
        self.dubbing_panel.btn_colab_config.clicked.connect(
            lambda: self.nav.setCurrentRow(self.PAGE_COLAB)
        )

        self.nav.currentRowChanged.connect(self._on_nav_changed)
        target_page = max(0, min(self.nav.count() - 1, int(initial_page)))
        self.nav.setCurrentRow(target_page)

        body.addWidget(self.nav)
        body.addWidget(self.pages, 1)
        root.addLayout(body, 1)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFrameShadow(QFrame.Shadow.Sunken)
        root.addWidget(divider)

        footer = QHBoxLayout()
        footer.setContentsMargins(16, 10, 16, 12)
        footer.addStretch(1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        footer.addWidget(buttons)
        root.addLayout(footer)

    # ------------------------------------------------------------ 页面容器 ----

    @staticmethod
    def _wrap_page(title: str, subtitle: str, content: QWidget) -> QScrollArea:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)

        header = QLabel(title)
        header.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(header)
        if subtitle:
            desc = QLabel(subtitle)
            desc.setStyleSheet("color: gray; margin-bottom: 4px;")
            desc.setWordWrap(True)
            layout.addWidget(desc)

        layout.addWidget(content)
        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(container)
        return scroll

    # ------------------------------------------------------------ 各分页 ----

    def _build_general_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        lang_box = QGroupBox("语言")
        lang_form = QFormLayout(lang_box)
        lang_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.target_language = QLineEdit(str(load_key_or("target_language", "简体中文")))
        self.source_language = QComboBox()
        for label, code in LANGUAGES:
            self.source_language.addItem(label, code)
        current_source = str(load_key_or("whisper.language", "auto") or "auto")
        self.source_language.setCurrentIndex(max(0, self.source_language.findData(current_source)))
        self.source_language.setToolTip("auto 时 Qwen 会先探测语言再决定 ASR 后端")

        lang_row = QHBoxLayout()
        lang_row.addWidget(self.target_language, 1)
        lang_row.addSpacing(16)
        lang_row.addWidget(QLabel("源语言"))
        lang_row.addWidget(self.source_language, 1)
        lang_form.addRow("目标语言", lang_row)

        self.source_hint = QLabel("源语言也可在主窗口工具栏快速切换；自动检测时由 ASR 探测")
        self.source_hint.setStyleSheet("color: gray")
        lang_form.addRow("", self.source_hint)
        layout.addWidget(lang_box)

        sub_box = QGroupBox("字幕与任务行为")
        sub_layout = QVBoxLayout(sub_box)
        sub_layout.setSpacing(10)

        toggles = QGridLayout()
        toggles.setHorizontalSpacing(24)
        toggles.setVerticalSpacing(10)

        self.transcription_only = QCheckBox("仅转录（不翻译，只出原文字幕）")
        self.transcription_only.setChecked(bool(load_key_or("transcription_only", False)))

        self.burn = QCheckBox("压制字幕（关闭只产出字幕文件）")
        burn_value = load_key_or("output.burn_subtitles")
        if burn_value is None:
            burn_value = str(load_key_or("resolution", "1920x1080")) != "0x0"
        self.burn.setChecked(bool(burn_value))

        self.skip_with_subtitle = QCheckBox("视频旁已有同名 .srt 时跳过（不加入队列）")
        self.skip_with_subtitle.setChecked(
            bool(load_key_or("subtitle.skip_if_source_has_subtitle", False)))
        self.skip_with_subtitle.setToolTip(
            "拖入文件/文件夹时，如果同目录下已存在 <视频名>.srt，就不把该视频加入队列；"
            "适合批量处理时跳过已经配好字幕的视频。对已在队列里的任务不生效。")

        self.copy_subtitle = QCheckBox("把字幕复制到视频原目录（同名 .srt）")
        self.copy_subtitle.setChecked(bool(load_key_or("subtitle.copy_to_source_dir", False)))
        self.copy_subtitle.setToolTip("处理完成后，视频旁边会多一个同名 .srt，播放器可直接加载")

        toggles.addWidget(self.transcription_only, 0, 0)
        toggles.addWidget(self.burn, 0, 1)
        toggles.addWidget(self.copy_subtitle, 1, 0)
        toggles.addWidget(self.skip_with_subtitle, 1, 1)
        sub_layout.addLayout(toggles)

        copy_row = QHBoxLayout()
        copy_row.addWidget(QLabel("复制哪份字幕"))
        self.copy_which = QComboBox()
        self.copy_which.addItem("译文在上（翻译-原文）", "trans_src")
        self.copy_which.addItem("原文在上（原文-翻译）", "src_trans")
        self.copy_which.addItem("只有译文（纯译文字幕）", "trans")
        current_which = str(load_key_or("subtitle.copy_to_source_which", "trans_src") or "trans_src")
        self.copy_which.setCurrentIndex(max(0, self.copy_which.findData(current_which)))
        self.copy_which.setEnabled(self.copy_subtitle.isChecked())
        self.copy_subtitle.toggled.connect(self.copy_which.setEnabled)
        copy_row.addWidget(self.copy_which, 1)
        copy_row.addStretch(1)
        sub_layout.addLayout(copy_row)

        dubbing_row = QHBoxLayout()
        self.dubbing = QCheckBox("生成配音（副音轨，保留原音）")
        self.dubbing.setChecked(bool(load_key_or("dubbing.enabled", False)))
        self.dubbing.setToolTip(
            "用 Ming-3.0-tts 生成译文配音，默认作为第 2 条音轨写入成片；"
            "可在左侧「配音（TTS）」页配置音色、响度与音轨")
        dubbing_jump = QPushButton("前往配音设置 →")
        dubbing_jump.clicked.connect(lambda: self.nav.setCurrentRow(self.PAGE_DUBBING))
        dubbing_row.addWidget(self.dubbing, 1)
        dubbing_row.addWidget(dubbing_jump)
        sub_layout.addLayout(dubbing_row)

        layout.addWidget(sub_box)
        return page

    def _build_llm_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        top_row = QHBoxLayout()
        top_row.setSpacing(12)

        # ---- 左：API 接口配置 ----
        api_box = QGroupBox("API 接口配置")
        api_form = QFormLayout(api_box)
        api_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.api_base_url = QLineEdit(str(load_key_or("api.base_url", "")))
        self.api_base_url.setPlaceholderText("例如 https://api.deepseek.com")
        api_form.addRow("Base URL", self.api_base_url)

        key_row = QHBoxLayout()
        self.api_key = QLineEdit(str(load_key_or("api.key", "")))
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_toggle = QPushButton("显示")
        self._key_toggle.setCheckable(True)
        self._key_toggle.setFixedWidth(54)
        self._key_toggle.toggled.connect(self._toggle_api_key_visibility)
        key_row.addWidget(self.api_key, 1)
        key_row.addWidget(self._key_toggle)
        api_form.addRow("API Key", key_row)

        self.api_model = QLineEdit(str(load_key_or("api.model", "")))
        self.api_model.setPlaceholderText("例如 deepseek-chat")
        api_form.addRow("模型", self.api_model)

        self.api_max_tokens = QSpinBox()
        self.api_max_tokens.setRange(256, 32768)
        self.api_max_tokens.setValue(int(load_key_or("api.max_tokens", 8192) or 8192))
        self.api_max_tokens.setToolTip("单次回答的最大输出 token；长翻译可适当提高")

        self.api_workers = QSpinBox()
        self.api_workers.setRange(1, 2500)
        self.api_workers.setValue(int(load_key_or("api.max_workers", 8) or 8))
        self.api_workers.setToolTip("同时发出的 LLM 请求数；默认 8 足够单视频")

        limits_row = QHBoxLayout()
        limits_row.addWidget(self.api_max_tokens, 1)
        limits_row.addSpacing(10)
        limits_row.addWidget(QLabel("并发"))
        limits_row.addWidget(self.api_workers, 1)
        api_form.addRow("最大 Token", limits_row)
        top_row.addWidget(api_box, 3)

        # ---- 右：LLM 翻译策略 ----
        strategy_box = QGroupBox("LLM 翻译策略")
        strategy_layout = QVBoxLayout(strategy_box)
        strategy_layout.setSpacing(6)

        self.llm_split = QCheckBox("LLM 断句优化")
        self.llm_split.setChecked(bool(load_key_or("llm_sentence_split", True)))
        self.llm_split.setToolTip("关闭后 step3/step5 都不再调用 LLM，断行会略生硬，但断句费用为 0")
        split_hint = QLabel("关闭后断句零 LLM 消耗，但断行略生硬")
        split_hint.setStyleSheet("color: gray; margin-left: 20px;")
        split_hint.setWordWrap(True)

        self.polish = QCheckBox("字幕润色")
        self.polish.setChecked(bool(load_key_or("subtitle.polish_translation", False)))
        polish_hint = QLabel("逐行润色译文，表达更自然，额外消耗 token")
        polish_hint.setStyleSheet("color: gray; margin-left: 20px;")
        polish_hint.setWordWrap(True)

        self.utterance_mode = QCheckBox("整段翻译")
        self.utterance_mode.setChecked(bool(load_key_or("translation.utterance_mode", False)))
        self.utterance_mode.setToolTip("关闭时走逐句流程；开启后不再先按原文切句，按 ASR 分段保留上下文整体翻译")
        utterance_hint = QLabel("按 ASR 分段保留上下文整体翻译，再按译文切字幕")
        utterance_hint.setStyleSheet("color: gray; margin-left: 20px;")
        utterance_hint.setWordWrap(True)

        for widget in (
            self.llm_split, split_hint,
            self.polish, polish_hint,
            self.utterance_mode, utterance_hint,
        ):
            strategy_layout.addWidget(widget)

        balance_label = QLabel("余额不足时")
        self.balance_action = QComboBox()
        self.balance_action.addItem("提醒并暂停全部任务", "pause")
        self.balance_action.addItem("跳过翻译，继续完成 ASR", "asr_only")
        cur_balance_action = str(
            load_key_or("api.on_insufficient_balance", "pause") or "pause"
        ).strip().lower()
        idx = self.balance_action.findData(cur_balance_action)
        self.balance_action.setCurrentIndex(idx if idx >= 0 else 0)
        self.balance_action.setToolTip(
            "遇到 402/余额不足时：默认提醒并暂停队列；"
            "也可选择跳过 LLM 与配音，继续把剩余视频的本地 ASR 缓存跑完"
        )
        balance_hint = QLabel("仅做 ASR 会写入本地缓存，充值后点「开始」可直接续跑翻译")
        balance_hint.setStyleSheet("color: gray;")
        balance_hint.setWordWrap(True)
        strategy_layout.addSpacing(4)
        strategy_layout.addWidget(balance_label)
        strategy_layout.addWidget(self.balance_action)
        strategy_layout.addWidget(balance_hint)

        strategy_layout.addStretch(1)
        top_row.addWidget(strategy_box, 2)
        layout.addLayout(top_row)

        # ---- 下：Token 价格表 ----
        price_box = QGroupBox("Token 价格（元 / 百万 tokens，可自行修改）")
        price_layout = QVBoxLayout(price_box)
        price_layout.setSpacing(10)

        from core import pricing as _pricing

        self.price_table = _pricing.load_pricing()
        self._active_price_model: str = ""
        self._dirty_price_models: set[str] = set()

        model_bar = QHBoxLayout()
        model_bar.addWidget(QLabel("计费模型"))
        self.price_model = QComboBox()
        for name in self.price_table["models"]:
            self.price_model.addItem(name, name)
        model_bar.addWidget(self.price_model, 1)
        self.price_reset = QPushButton("恢复默认值")
        self.price_reset.clicked.connect(self._reset_prices)
        model_bar.addWidget(self.price_reset)
        price_layout.addLayout(model_bar)

        self.price_hit_peak = QDoubleSpinBox()
        self.price_hit_off = QDoubleSpinBox()
        self.price_miss_peak = QDoubleSpinBox()
        self.price_miss_off = QDoubleSpinBox()
        self.price_out_peak = QDoubleSpinBox()
        self.price_out_off = QDoubleSpinBox()
        for box in (
            self.price_hit_peak, self.price_hit_off,
            self.price_miss_peak, self.price_miss_off,
            self.price_out_peak, self.price_out_off,
        ):
            box.setDecimals(3)
            box.setRange(0, 10000)
            box.setSingleStep(0.1)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("缓存命中（高峰 / 空闲）"), 0, 0)
        grid.addWidget(self.price_hit_peak, 0, 1)
        grid.addWidget(self.price_hit_off, 0, 2)
        grid.addWidget(QLabel("缓存未命中（高峰 / 空闲）"), 1, 0)
        grid.addWidget(self.price_miss_peak, 1, 1)
        grid.addWidget(self.price_miss_off, 1, 2)
        grid.addWidget(QLabel("输出（高峰 / 空闲）"), 2, 0)
        grid.addWidget(self.price_out_peak, 2, 1)
        grid.addWidget(self.price_out_off, 2, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        price_layout.addLayout(grid)

        time_row = QHBoxLayout()
        time_row.addWidget(QLabel("高峰时段"))
        self.price_windows = QLineEdit(", ".join(self.price_table["windows"]["peak"]))
        self.price_windows.setToolTip("北京时间高峰时段，逗号分隔，例如 09:00-12:00, 14:00-18:00")
        time_row.addWidget(self.price_windows, 2)
        time_row.addSpacing(12)
        time_row.addWidget(QLabel("时区"))
        self.price_timezone = QLineEdit(str(self.price_table.get("timezone", "Asia/Shanghai")))
        time_row.addWidget(self.price_timezone, 1)
        price_layout.addLayout(time_row)

        layout.addWidget(price_box)

        self.price_model.currentIndexChanged.connect(self._on_price_model_changed)
        self._load_prices()
        return page

    def _build_asr_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        asr_box = QGroupBox("本地语音识别引擎")
        asr_form = QFormLayout(asr_box)
        asr_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.backend = QComboBox()
        self.backend.addItem("自动（按识别语言）", "auto")
        self.backend.addItem("Qwen3-ASR（本地）", "qwen")
        self.backend.addItem("Whisper（本地）", "whisper")
        current = str(load_key_or("asr.backend", "auto"))
        index = max(0, self.backend.findData(current if current in ("auto", "qwen", "whisper") else "auto"))
        self.backend.setCurrentIndex(index)
        self.backend.currentIndexChanged.connect(self._sync_asr_controls)
        asr_form.addRow("后端", self.backend)

        self.qwen_size = QComboBox()
        self.qwen_size.addItem("1.7B（更准，约 5GB 显存）", "1.7b")
        self.qwen_size.addItem("0.6B（省显存，约 2.5GB）", "0.6b")
        size = str(load_key_or("asr.qwen_model", "1.7b"))
        self.qwen_size.setCurrentIndex(max(0, self.qwen_size.findData(size)))
        asr_form.addRow("Qwen 档位", self.qwen_size)

        model_row = QHBoxLayout()
        self.model_status = QLabel("切换到此页后自动检查…")
        model_button = QPushButton("本地模型管理…")
        model_button.clicked.connect(self._open_model_manager)
        model_row.addWidget(self.model_status, 1)
        model_row.addWidget(model_button)
        asr_form.addRow("模型状态", model_row)

        offline_row = QHBoxLayout()
        self.offline_dir = QLineEdit(str(load_key_or("asr.offline_dir", "")))
        self.offline_dir.setPlaceholderText("留空 = 用项目内 _model_cache/qwen3_asr")
        offline_browse = QPushButton("选择…")
        offline_browse.clicked.connect(self._choose_offline_dir)
        offline_row.addWidget(self.offline_dir, 1)
        offline_row.addWidget(offline_browse)
        asr_form.addRow("离线模型目录", offline_row)

        layout.addWidget(asr_box)

        perf_box = QGroupBox("Qwen GPU 加速（CUDA）")
        perf_form = QFormLayout(perf_box)
        perf_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.qwen_batch_size = QComboBox()
        self.qwen_batch_size.addItem("自动（按空闲显存择优）", "auto")
        self.qwen_batch_size.addItem("1（串行，最省显存）", 1)
        for n in (2, 4, 8, 12):
            self.qwen_batch_size.addItem(str(n), n)
        self.qwen_batch_size.addItem("16（高吞吐）", 16)
        self.qwen_batch_size.addItem("24（大显存）", 24)
        bs_val = self._parse_qwen_batch_size(load_key_or("asr.qwen_batch_size", "auto"))
        bs_idx = self.qwen_batch_size.findData(bs_val)
        if bs_idx < 0 and isinstance(bs_val, int):
            self.qwen_batch_size.addItem(f"{bs_val}（自定义）", bs_val)
            bs_idx = self.qwen_batch_size.count() - 1
        self.qwen_batch_size.setCurrentIndex(max(0, bs_idx))
        self.qwen_batch_size.currentIndexChanged.connect(self._sync_asr_controls)

        self.qwen_cuda_graph = QCheckBox("CUDA Graph 加速")
        raw_cg = load_key_or("asr.qwen_cuda_graph", True)
        if isinstance(raw_cg, str):
            cg_enabled = raw_cg.strip().lower() not in ("0", "false", "no", "off")
        else:
            cg_enabled = True if raw_cg is None else bool(raw_cg)
        self.qwen_cuda_graph.setChecked(cg_enabled)
        self.qwen_cuda_graph.setToolTip(
            "开启后使用 StaticCache + CUDA Graph + TF32 加速 Qwen3-ASR 解码（捕获失败自动回退常规解码）"
        )

        perf_row = QHBoxLayout()
        perf_row.addWidget(self.qwen_batch_size, 2)
        perf_row.addSpacing(8)
        perf_row.addWidget(self.qwen_cuda_graph)
        perf_form.addRow("批处理并发", perf_row)

        self.qwen_window_seconds = QComboBox()
        self.qwen_window_seconds.addItem("45 秒（推荐，并行度高且断句完整）", 45)
        self.qwen_window_seconds.addItem("30 秒（更快，适合短视频）", 30)
        self.qwen_window_seconds.addItem("60 秒（更长上下文）", 60)
        self.qwen_window_seconds.addItem("90 秒", 90)
        self.qwen_window_seconds.addItem("180 秒（旧行为，不拆分）", 180)
        win_val = self._parse_qwen_window_seconds(load_key_or("asr.qwen_window_seconds", 45))
        win_idx = self.qwen_window_seconds.findData(win_val)
        if win_idx < 0:
            self.qwen_window_seconds.addItem(f"{win_val} 秒（自定义）", win_val)
            win_idx = self.qwen_window_seconds.count() - 1
        self.qwen_window_seconds.setCurrentIndex(max(0, win_idx))
        self.qwen_window_seconds.setToolTip(
            "CUDA 下将 180 秒逻辑段拆成较短子窗口并行识别与对齐，完成后仍按 180 秒逻辑段合并，不影响下游翻译与字幕切分"
        )
        perf_form.addRow("切分子窗口", self.qwen_window_seconds)

        self.qwen_perf_hint = QLabel()
        self.qwen_perf_hint.setStyleSheet("color: gray")
        self.qwen_perf_hint.setWordWrap(True)
        perf_form.addRow("", self.qwen_perf_hint)

        layout.addWidget(perf_box)
        self._sync_asr_controls()
        return page

    @staticmethod
    def _parse_qwen_batch_size(raw):
        if raw is None or isinstance(raw, bool):
            return "auto"
        text = str(raw).strip().lower()
        if not text or text in ("auto", "none", "null"):
            return "auto"
        try:
            val = int(float(text))
        except (TypeError, ValueError):
            return "auto"
        return max(1, min(32, val)) if val > 0 else "auto"

    @staticmethod
    def _parse_qwen_window_seconds(raw) -> int:
        try:
            val = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return 45
        return max(15, min(180, val))

    def _sync_asr_controls(self) -> None:
        qwen_active = str(self.backend.currentData() or "auto") != "whisper"
        self.qwen_batch_size.setEnabled(qwen_active)
        self.qwen_cuda_graph.setEnabled(qwen_active)
        self.qwen_window_seconds.setEnabled(qwen_active)
        if not qwen_active:
            self.qwen_perf_hint.setText("当前后端为 Whisper，以上 Qwen GPU 加速选项不生效。")
            return
        bs_data = self.qwen_batch_size.currentData()
        if bs_data == "auto":
            self.qwen_perf_hint.setText(
                "自动按当前空闲显存决定批大小（最高 16 并发，显存不足自动降批重试），仅在 CUDA 下生效；退出 ASR 后自动释放显存。"
            )
        else:
            count = int(bs_data or 1)
            self.qwen_perf_hint.setText(
                f"固定使用 batch={count} 并行推理（显存不足仍会自动减半重试），仅在 CUDA 下生效；设为 1 可最小化显存占用。"
            )

    def _build_dubbing_page(self) -> QWidget:
        self.dubbing_panel = DubbingSettingsPanel(self)
        return self.dubbing_panel

    def _build_colab_page(self) -> QWidget:
        self.colab_panel = ColabSettingsPanel(self, embedded=True)
        return self.colab_panel

    def _on_nav_changed(self, row: int) -> None:
        self.pages.setCurrentIndex(row)
        if row == self.PAGE_ASR and not self._asr_status_loaded:
            self._asr_status_loaded = True
            self.model_status.setText(self._model_summary())
        if row == self.PAGE_DUBBING:
            self.dubbing_panel.ensure_presets_loaded()
        if row == self.PAGE_COLAB:
            self.colab_panel.refresh_on_show()
        else:
            self.colab_panel.pause_polling()
        if row == self.PAGE_MAINTENANCE and not self._storage_stats_loaded:
            self._refresh_storage_stats_async()

    def _sync_exec_mode(self, source: QComboBox, target: QComboBox) -> None:
        if self._syncing_exec_mode:
            return
        self._syncing_exec_mode = True
        try:
            val = source.currentData()
            idx = target.findData(val)
            if idx >= 0 and idx != target.currentIndex():
                target.setCurrentIndex(idx)
        finally:
            self._syncing_exec_mode = False

    def _build_maintenance_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        result_box = QGroupBox("输出目录")
        result_form = QFormLayout(result_box)
        result_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.results_dir = QLineEdit(str(load_key_or("output.results_dir", "./results")))
        browse = QPushButton("选择…")
        browse.clicked.connect(self._choose_results_dir)
        row = QHBoxLayout()
        row.addWidget(self.results_dir, 1)
        row.addWidget(browse)
        result_form.addRow("结果目录", row)
        layout.addWidget(result_box)

        clean_box = QGroupBox("存储清理")
        clean_form = QFormLayout(clean_box)
        self.cache_label = QLabel("切换到此页后自动统计…")
        cache_button = QPushButton("清理转录缓存")
        cache_button.clicked.connect(self._clear_cache)
        cache_row = QHBoxLayout()
        cache_row.addWidget(self.cache_label, 1)
        cache_row.addWidget(cache_button)
        clean_form.addRow("转录缓存", cache_row)

        self.results_label = QLabel("切换到此页后自动统计…")
        results_button = QPushButton("清空结果目录…")
        results_button.clicked.connect(self._clear_results)
        results_row = QHBoxLayout()
        results_row.addWidget(self.results_label, 1)
        results_row.addWidget(results_button)
        clean_form.addRow("结果目录", results_row)
        layout.addWidget(clean_box)

        diag_box = QGroupBox("环境诊断")
        diag_layout = QVBoxLayout(diag_box)
        tools_row = QHBoxLayout()
        check_button = QPushButton("体检环境")
        check_button.clicked.connect(lambda: self._launch_tool(["--check"]))
        repair_button = QPushButton("修复环境…")
        repair_button.clicked.connect(self._repair)
        tools_row.addWidget(check_button)
        tools_row.addWidget(repair_button)
        tools_row.addStretch(1)
        diag_layout.addLayout(tools_row)
        diag_hint = QLabel("在独立终端窗口运行依赖检查与自动修复，不阻塞当前界面")
        diag_hint.setStyleSheet("color: gray")
        diag_layout.addWidget(diag_hint)
        layout.addWidget(diag_box)

        return page

    # ------------------------------------------------------------ 辅助 ----

    def _toggle_api_key_visibility(self, visible: bool) -> None:
        self.api_key.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        self._key_toggle.setText("隐藏" if visible else "显示")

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

    def _stash_active_prices(self) -> None:
        """切换模型或保存前，把当前输入框单价暂存到内存 price_table，防止切模型丢失修改。"""
        model = self._active_price_model
        if not model:
            return
        entry = self.price_table["models"].setdefault(model, {})
        updated = {
            "input_cache_hit": {
                "peak": float(self.price_hit_peak.value()),
                "off_peak": float(self.price_hit_off.value()),
            },
            "input_cache_miss": {
                "peak": float(self.price_miss_peak.value()),
                "off_peak": float(self.price_miss_off.value()),
            },
            "output": {
                "peak": float(self.price_out_peak.value()),
                "off_peak": float(self.price_out_off.value()),
            },
        }
        if entry != updated:
            self.price_table["models"][model] = updated
            self._dirty_price_models.add(model)

    def _on_price_model_changed(self) -> None:
        self._stash_active_prices()
        self._load_prices()

    def _load_prices(self) -> None:
        model = self._current_price_model()
        self._active_price_model = model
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
        self._dirty_price_models.add(model)
        self._load_prices()

    def _refresh_storage_stats_async(self) -> None:
        if self._closing:
            return
        worker = self._storage_stats_worker
        if worker is not None:
            try:
                if worker.isRunning():
                    return
            except RuntimeError:
                pass
        self._storage_stats_loaded = True
        self.cache_label.setText("正在统计…")
        self.results_label.setText("正在统计…")
        worker = _StorageStatsWorker(self)
        self._storage_stats_worker = worker

        def on_ready(cache_txt: str, results_txt: str) -> None:
            if not self._closing:
                self.cache_label.setText(cache_txt)
                self.results_label.setText(results_txt)

        def cleanup_worker() -> None:
            if self._storage_stats_worker is worker:
                self._storage_stats_worker = None

        worker.ready.connect(on_ready)
        worker.finished.connect(cleanup_worker)
        worker.start()

    def _stop_background_tasks(self) -> None:
        self._closing = True
        self.colab_panel.stop_polling()
        worker = self._storage_stats_worker
        self._storage_stats_worker = None
        if worker is not None:
            try:
                if worker.isRunning():
                    try:
                        worker.ready.disconnect()
                    except (RuntimeError, TypeError):
                        pass
                    worker.setParent(None)
                    _DETACHED_STORAGE_WORKERS.add(worker)
                    worker.finished.connect(lambda w=worker: _DETACHED_STORAGE_WORKERS.discard(w))
            except RuntimeError:
                pass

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

        self._stash_active_prices()
        windows = [part.strip() for part in self.price_windows.text().split(",") if part.strip()]
        for window in windows:
            try:
                _pricing.parse_window(window)
            except ValueError as error:
                self.nav.setCurrentRow(self.PAGE_LLM)
                QMessageBox.warning(self, "高峰时段格式不对", f"{window}：{error}")
                return False
        if not windows:
            self.nav.setCurrentRow(self.PAGE_LLM)
            QMessageBox.warning(self, "高峰时段为空", "至少填一个时段，例如 09:00-12:00")
            return False

        models_to_save = set(self._dirty_price_models)
        current = self._current_price_model()
        if current:
            models_to_save.add(current)

        values: dict = {
            "pricing.windows.peak": windows,
            "pricing.timezone": self.price_timezone.text().strip() or "Asia/Shanghai",
        }
        for model in models_to_save:
            entry = self.price_table["models"].get(model)
            if not entry:
                continue
            values.update({
                f"pricing.models.{model}.input_cache_hit.peak": entry["input_cache_hit"]["peak"],
                f"pricing.models.{model}.input_cache_hit.off_peak": entry["input_cache_hit"]["off_peak"],
                f"pricing.models.{model}.input_cache_miss.peak": entry["input_cache_miss"]["peak"],
                f"pricing.models.{model}.input_cache_miss.off_peak": entry["input_cache_miss"]["off_peak"],
                f"pricing.models.{model}.output.peak": entry["output"]["peak"],
                f"pricing.models.{model}.output.off_peak": entry["output"]["off_peak"],
            })
        if self._pending_batch_updates is not None:
            self._pending_batch_updates.update(values)
        elif update_key is _config_utils.update_key:
            _config_utils.update_keys(values, add_missing=True)
        else:
            for key, value in values.items():
                update_key(key, value, add_missing=True)
        return True

    def _save(self) -> None:
        if not self.dubbing_panel.validate(self, only_when_enabled=True):
            self.nav.setCurrentRow(self.PAGE_DUBBING)
            return
        batch: dict = {}
        self._pending_batch_updates = batch
        try:
            if not self._save_prices():
                return
        finally:
            self._pending_batch_updates = None

        updates = dict(batch)
        updates.update({
            "asr.backend": self.backend.currentData(),
            "asr.qwen_model": self.qwen_size.currentData(),
            "asr.offline_dir": self.offline_dir.text().strip(),
            "asr.qwen_batch_size": self.qwen_batch_size.currentData(),
            "asr.qwen_cuda_graph": self.qwen_cuda_graph.isChecked(),
            "asr.qwen_window_seconds": int(self.qwen_window_seconds.currentData() or 45),
            "target_language": self.target_language.text().strip() or "简体中文",
            "whisper.language": self.source_language.currentData(),
            "transcription_only": self.transcription_only.isChecked(),
            "llm_sentence_split": self.llm_split.isChecked(),
            "subtitle.polish_translation": self.polish.isChecked(),
            "output.burn_subtitles": self.burn.isChecked(),
            "translation.utterance_mode": self.utterance_mode.isChecked(),
            "subtitle.copy_to_source_dir": self.copy_subtitle.isChecked(),
            "subtitle.copy_to_source_which": self.copy_which.currentData() or "trans_src",
            "subtitle.skip_if_source_has_subtitle": self.skip_with_subtitle.isChecked(),
            "api.base_url": self.api_base_url.text().strip(),
            "api.key": self.api_key.text().strip(),
            "api.model": self.api_model.text().strip(),
            "api.max_tokens": int(self.api_max_tokens.value()),
            "api.max_workers": int(self.api_workers.value()),
            "api.on_insufficient_balance": self.balance_action.currentData() or "pause",
            "output.results_dir": self.results_dir.text().strip() or "./results",
        })
        updates.update(self.dubbing_panel.collect_updates())
        updates.update(self.colab_panel.collect_updates())

        failures = []
        if update_key is _config_utils.update_key:
            try:
                _config_utils.update_keys(updates, add_missing=True)
            except Exception as error:  # noqa: BLE001
                failures.append(f"配置保存失败：{error}")
        else:
            for key, value in updates.items():
                try:
                    update_key(key, value, add_missing=True)
                except Exception as error:  # noqa: BLE001
                    failures.append(f"{key}: {error}")
        if failures:
            QMessageBox.warning(self, "部分设置未保存", "\n".join(failures))
        else:
            self._stop_background_tasks()
            self.accept()

    def reject(self) -> None:
        self._stop_background_tasks()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_background_tasks()
        super().closeEvent(event)
