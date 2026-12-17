"""配音设置面板与独立弹窗（可在 SettingsDialog 内嵌，也可单独弹出）。"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from core import config_utils as _config_utils
from core.config_utils import load_key_or, update_key
from core.dubbing.local_pool import parse_local_workers
from core.dubbing.reference import (
    list_voice_presets as _orig_list_voice_presets,
    ming_runtime_problem,
)

list_voice_presets = _orig_list_voice_presets


class DubbingSettingsPanel(QWidget):
    """可复用的配音设置表单面板，供设置窗口「配音（TTS）」页与独立弹窗共用。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._initial_overwrite = bool(load_key_or("dubbing.overwrite_source", False))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # ---- 1. 基础与运行环境 ----
        base_box = QGroupBox("基础与运行环境")
        base_form = QFormLayout(base_box)
        base_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.enabled = QCheckBox("生成配音（副音轨，保留原音）")
        self.enabled.setChecked(bool(load_key_or("dubbing.enabled", False)))
        self.enabled.setToolTip(
            "用 Ming-3.0-tts 生成译文配音，默认作为第 2 条音轨写入成片（原视频已有音轨时"
            "自动后移，不覆盖原音）；可在下方改成替换指定音轨")
        base_form.addRow("", self.enabled)

        self.backend = QComboBox()
        self.backend.addItem("Ming-3.0-tts（本地）", "ming")
        self.device = QComboBox()
        self.device.setEditable(True)
        for item in ("cuda:0", "cuda:1", "cpu"):
            self.device.addItem(item)
        self.device.setCurrentText(str(load_key_or("dubbing.device", "cuda:0")))
        backend_row = QHBoxLayout()
        backend_row.addWidget(self.backend, 2)
        backend_row.addSpacing(12)
        backend_row.addWidget(QLabel("设备"))
        backend_row.addWidget(self.device, 1)
        base_form.addRow("配音后端", backend_row)

        self.execution_mode = QComboBox()
        self.execution_mode.addItem("仅本地", "local")
        self.execution_mode.addItem("本地 + Colab 负载均衡", "hybrid")
        self.execution_mode.addItem("仅 Colab（本地可干别的）", "colab_only")
        cur_exec_mode = str(load_key_or("dubbing.execution_mode", "local") or "local").lower()
        self.execution_mode.setCurrentIndex(max(0, self.execution_mode.findData(cur_exec_mode)))
        self.execution_mode.currentIndexChanged.connect(self._reload_presets)
        self.execution_mode.currentIndexChanged.connect(self._sync_local_worker_controls)
        self.btn_colab_config = QPushButton("配置 Colab 算力 →")
        self.btn_colab_config.clicked.connect(self._open_colab_settings)
        exec_row = QHBoxLayout()
        exec_row.addWidget(self.execution_mode, 1)
        exec_row.addWidget(self.btn_colab_config)
        base_form.addRow("算力模式", exec_row)

        self.local_workers = QComboBox()
        self.local_workers.addItem("自动（按显存/算力择优）", "auto")
        self.local_workers.addItem("1（单进程，省显存）", 1)
        self.local_workers.addItem("2（双并发）", 2)
        self.local_workers.addItem("3（三并发）", 3)
        self.local_workers.addItem("4（四并发）", 4)
        self.local_workers.addItem("5（五并发）", 5)
        self.local_workers.addItem("6（六并发）", 6)
        lw_mode, lw_count = parse_local_workers(load_key_or("dubbing.local_workers", "auto"))
        lw_data = "auto" if lw_mode == "auto" else lw_count
        self.local_workers.setCurrentIndex(max(0, self.local_workers.findData(lw_data)))
        self.local_workers.currentIndexChanged.connect(self._sync_local_worker_controls)

        self.local_dynamic_scale = QCheckBox("动态扩缩容")
        self.local_dynamic_scale.setChecked(bool(load_key_or("dubbing.local_dynamic_scale", True)))
        self.local_dynamic_scale.setToolTip(
            "自动模式下根据实时显存、GPU 功耗/温度与剩余任务量动态增减本地并发 worker"
        )

        self.cuda_graph = QCheckBox("CUDA Graph 加速")
        self.cuda_graph.setChecked(bool(load_key_or("dubbing.cuda_graph", True)))
        self.cuda_graph.setToolTip(
            "开启后对 Ming-3.0-tts-0.5b 的 DiT 采样与音频投影启用 CUDA Graph + TF32 加速（失败自动回退）"
        )

        local_perf_row = QHBoxLayout()
        local_perf_row.addWidget(self.local_workers, 2)
        local_perf_row.addSpacing(8)
        local_perf_row.addWidget(self.local_dynamic_scale)
        local_perf_row.addSpacing(8)
        local_perf_row.addWidget(self.cuda_graph)
        base_form.addRow("本地并发", local_perf_row)

        self.low_vram_reserve = QCheckBox(
            "极低显存预留（仅留约 0.25 GB，不跑其他 GPU 程序时可多开 worker）"
        )
        self.low_vram_reserve.setChecked(bool(load_key_or("dubbing.low_vram_reserve", False)))
        self.low_vram_reserve.setToolTip(
            "默认会预留 1.5–2.0 GB 显存给系统桌面和其他 GPU 程序；\n"
            "开启后仅保留约 0.25 GB 显存作为底线，并将自动缩容阈值同步放宽至 0.25 GB / 0.125 GB，"
            "可在不运行其他高显存应用时尽量多开本地并发 worker（如发生显存不足仍会自动降并发重试）。"
        )
        self.low_vram_reserve.toggled.connect(self._sync_local_worker_controls)
        base_form.addRow("", self.low_vram_reserve)

        self.local_workers_hint = QLabel()
        self.local_workers_hint.setStyleSheet("color: gray")
        self.local_workers_hint.setWordWrap(True)
        base_form.addRow("", self.local_workers_hint)

        self.repo = QLineEdit(str(load_key_or("dubbing.ming_repo", r"M:\Ming-3.0-tts")))
        repo_row = QHBoxLayout()
        repo_row.addWidget(self.repo, 1)
        repo_browse = QPushButton("选择…")
        repo_browse.clicked.connect(self._browse_repo)
        repo_row.addWidget(repo_browse)
        base_form.addRow("Ming 目录", repo_row)

        self.python = QLineEdit(str(load_key_or(
            "dubbing.ming_python", r"M:\Ming-3.0-tts\venv_tiny\Scripts\python.exe")))
        py_row = QHBoxLayout()
        py_row.addWidget(self.python, 1)
        py_browse = QPushButton("选择…")
        py_browse.clicked.connect(self._browse_python)
        py_row.addWidget(py_browse)
        base_form.addRow("Ming Python", py_row)

        self.model = QLineEdit(str(load_key_or(
            "dubbing.model", r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b")))
        model_row = QHBoxLayout()
        model_row.addWidget(self.model, 1)
        model_browse = QPushButton("选择…")
        model_browse.clicked.connect(self._browse_model)
        model_row.addWidget(model_browse)
        base_form.addRow("模型目录", model_row)
        root.addWidget(base_box)

        # ---- 2. 音色、语速与响度 ----
        voice_box = QGroupBox("音色、语速与响度")
        voice_form = QFormLayout(voice_box)
        voice_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.voice_mode = QComboBox()
        self.voice_mode.addItem("自动从视频截取音色", "auto")
        self.voice_mode.addItem("使用 Ming 现有音色", "preset")
        current_mode = str(load_key_or("dubbing.voice_mode", "auto") or "auto")
        self.voice_mode.setCurrentIndex(max(0, self.voice_mode.findData(current_mode)))
        self.voice_mode.currentIndexChanged.connect(self._sync_voice_controls)
        voice_form.addRow("音色来源", self.voice_mode)

        self.preset = QComboBox()
        self.preset_refresh = QPushButton("刷新")
        self.preset_refresh.clicked.connect(self._reload_presets)
        preset_row = QHBoxLayout()
        preset_row.addWidget(self.preset, 1)
        preset_row.addWidget(self.preset_refresh)
        voice_form.addRow("现有音色", preset_row)
        self.preset_hint = QLabel("会读取 Ming 内置音色和 Studio 上传音色（studio/data/uploads），新增后刷新即可")
        self.preset_hint.setStyleSheet("color: gray")
        self.preset_hint.setWordWrap(True)
        voice_form.addRow("", self.preset_hint)

        self.max_speedup = QDoubleSpinBox()
        self.max_speedup.setRange(1.0, 2.0)
        self.max_speedup.setSingleStep(0.05)
        self.max_speedup.setValue(float(load_key_or("dubbing.max_speedup", 1.15) or 1.15))
        self.max_speedup.setToolTip("配音比字幕长时最多加速到多少；过大会影响听感")

        self.merge_gap = QDoubleSpinBox()
        self.merge_gap.setRange(0.0, 2.0)
        self.merge_gap.setSingleStep(0.05)
        self.merge_gap.setValue(float(load_key_or("dubbing.merge_max_gap", 0.35) or 0.35))

        speed_row = QHBoxLayout()
        speed_row.addWidget(self.max_speedup, 1)
        speed_row.addSpacing(12)
        speed_row.addWidget(QLabel("短句合并间隔(秒)"))
        speed_row.addWidget(self.merge_gap, 1)
        voice_form.addRow("最大加速", speed_row)

        self.loudness_mode = QComboBox()
        self.loudness_mode.addItem("标准化到标准响度（推荐，不参考原音轨）", "standard")
        self.loudness_mode.addItem("对齐原音轨响度（旧行为）", "source")
        self.loudness_mode.addItem("不处理（TTS 原始电平）", "off")
        current_loudness = self._current_loudness_mode()
        self.loudness_mode.setCurrentIndex(
            max(0, self.loudness_mode.findData(current_loudness)))
        self.loudness_mode.currentIndexChanged.connect(self._sync_loudness_controls)

        self.loudness_target = QDoubleSpinBox()
        self.loudness_target.setRange(-30.0, -14.0)
        self.loudness_target.setSingleStep(0.5)
        self.loudness_target.setDecimals(1)
        self.loudness_target.setSuffix(" LUFS")
        self.loudness_target.setValue(self._current_loudness_target())
        self.loudness_target.setToolTip("目标 integrated loudness；数值越大越响")

        loudness_row = QHBoxLayout()
        loudness_row.addWidget(self.loudness_mode, 2)
        loudness_row.addSpacing(12)
        loudness_row.addWidget(QLabel("目标响度"))
        loudness_row.addWidget(self.loudness_target, 1)
        voice_form.addRow("响度", loudness_row)

        self.loudness_hint = QLabel()
        self.loudness_hint.setStyleSheet("color: gray")
        self.loudness_hint.setWordWrap(True)
        voice_form.addRow("", self.loudness_hint)
        root.addWidget(voice_box)

        # ---- 3. 音轨与写入方式 ----
        track_box = QGroupBox("音轨与写入方式")
        track_form = QFormLayout(track_box)
        track_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.track_mode = QComboBox()
        self.track_mode.addItem("自动：从第 2 轨起找空位，不覆盖已有音轨", "auto")
        self.track_mode.addItem("替换指定音轨（丢弃该轨内容）", "replace")
        current_track_mode = str(load_key_or("dubbing.track_mode", "auto") or "auto")
        if current_track_mode in ("replace", "overwrite"):
            current_track_mode = "replace"
        self.track_mode.setCurrentIndex(
            max(0, self.track_mode.findData(current_track_mode)))
        self.track_mode.currentIndexChanged.connect(self._sync_track_controls)

        self.replace_track = QSpinBox()
        self.replace_track.setRange(1, 20)
        try:
            replace_default = int(float(load_key_or("dubbing.replace_track", 2) or 2))
        except (TypeError, ValueError):
            replace_default = 2
        self.replace_track.setValue(replace_default)
        self.replace_track.setToolTip("替换模式：配音占据第几音轨（从 1 开始）")
        self.replace_track.valueChanged.connect(self._sync_track_controls)

        track_row = QHBoxLayout()
        track_row.addWidget(self.track_mode, 2)
        track_row.addSpacing(12)
        track_row.addWidget(QLabel("替换第几音轨"))
        track_row.addWidget(self.replace_track, 1)
        track_form.addRow("音轨位置", track_row)

        self.track_hint = QLabel()
        self.track_hint.setStyleSheet("color: gray")
        self.track_hint.setWordWrap(True)
        track_form.addRow("", self.track_hint)

        self.overwrite = QCheckBox("直接写回原视频（覆盖原文件，不备份）")
        self.overwrite.setChecked(self._initial_overwrite)
        self.overwrite.setToolTip("关闭时新建 <视频名>_dub.mp4；开启时把配音写入原视频路径")
        track_form.addRow("", self.overwrite)
        warning = QLabel("⚠ 开启“直接写回”会覆盖原视频，操作不可恢复")
        warning.setStyleSheet("color: #c0392b")
        track_form.addRow("", warning)
        root.addWidget(track_box)

        self._presets_loaded = False
        self._saved_preset = str(load_key_or("dubbing.voice_preset", "") or "")
        if current_mode == "preset" or list_voice_presets is not _orig_list_voice_presets:
            self._reload_presets()
        else:
            self.preset.clear()
            self.preset.addItem("— 选择 —", "")
            if self._saved_preset:
                self.preset.addItem(self._saved_preset, self._saved_preset)
                self.preset.setCurrentIndex(1)
            self.preset.setEnabled(False)
        self._sync_voice_controls()
        self._sync_track_controls()
        self._sync_loudness_controls()
        self._sync_local_worker_controls()

    def _open_colab_settings(self) -> None:
        from app.colab_settings import ColabManagerDialog

        dialog = ColabManagerDialog(self)
        if dialog.exec():
            new_mode = str(dialog.execution_mode.currentData() or "local")
            idx = self.execution_mode.findData(new_mode)
            if idx >= 0:
                self.execution_mode.setCurrentIndex(idx)

    def ensure_presets_loaded(self) -> None:
        if not getattr(self, "_presets_loaded", False):
            self._reload_presets()

    def _reload_presets(self) -> None:
        current = (
            self.preset.currentData()
            if getattr(self, "_presets_loaded", False)
            else (getattr(self, "_saved_preset", "") or str(load_key_or("dubbing.voice_preset", "") or ""))
        )
        current = str(current or "")
        self.preset.clear()
        self.preset.addItem("— 选择 —", "")
        colab_only = str(self.execution_mode.currentData() or "local") == "colab_only"
        presets = list_voice_presets(
            self.repo.text().strip(),
            include_builtin_fallback=colab_only,
        )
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
        self._presets_loaded = True
        self.preset.setEnabled(self.voice_mode.currentData() == "preset")

    def _sync_local_worker_controls(self) -> None:
        exec_mode = str(self.execution_mode.currentData() or "local")
        local_active = exec_mode != "colab_only"
        is_auto = self.local_workers.currentData() == "auto"
        low_reserve = self.low_vram_reserve.isChecked()
        self.local_workers.setEnabled(local_active)
        self.cuda_graph.setEnabled(local_active)
        self.local_dynamic_scale.setEnabled(local_active and is_auto)
        self.low_vram_reserve.setEnabled(local_active)
        if not local_active:
            self.local_workers_hint.setText("当前为「仅 Colab」模式，本地 GPU 不参与配音合成。")
        elif is_auto:
            reserve_desc = "当前为极低预留模式（仅预留约 0.25 GB）" if low_reserve else "默认预留 1.5–2.0 GB 给桌面与其它程序"
            self.local_workers_hint.setText(
                "启动时按空闲显存、内存与待配音句数自动决定并发数；开启「动态扩缩容」后会在合成期间"
                f"按 GPU 功耗/显存/温度余量自动增减本地 worker（{reserve_desc}）。"
            )
        else:
            count = int(self.local_workers.currentData() or 1)
            self.local_workers_hint.setText(
                f"固定启动 {count} 个本地并发 worker（0.5B 模型单实例约占 3.3–3.8 GB 显存）；"
                "固定模式下不自动增减进程数。"
            )

    def _sync_voice_controls(self) -> None:
        enabled = self.voice_mode.currentData() == "preset"
        if enabled:
            self.ensure_presets_loaded()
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

    def validate(self, parent=None, *, only_when_enabled: bool = False) -> bool:
        """校验音色与覆盖确认；内嵌到主设置时仅在开启配音或新勾选覆盖时提示。"""
        host = parent or self
        if (not only_when_enabled or self.enabled.isChecked()) and (
                self.voice_mode.currentData() == "preset" and not self.preset.currentData()):
            QMessageBox.warning(host, "未选择音色", "请选择一个现有音色，或改回自动截取。")
            return False
        need_confirm_overwrite = self.overwrite.isChecked() and (
            not only_when_enabled or (self.enabled.isChecked() and not self._initial_overwrite)
        )
        if need_confirm_overwrite:
            answer = QMessageBox.warning(
                host, "确认覆盖原视频",
                "开启后会把配音直接写入原视频路径，原文件会被覆盖且不备份。\n继续保存吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return False
        return True

    def collect_updates(self) -> dict:
        return {
            "dubbing.enabled": self.enabled.isChecked(),
            "dubbing.provider": self.backend.currentData(),
            "dubbing.execution_mode": self.execution_mode.currentData(),
            "dubbing.local_workers": self.local_workers.currentData(),
            "dubbing.local_dynamic_scale": self.local_dynamic_scale.isChecked(),
            "dubbing.low_vram_reserve": self.low_vram_reserve.isChecked(),
            "dubbing.cuda_graph": self.cuda_graph.isChecked(),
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


class DubbingSettingsDialog(QDialog):
    """独立配音设置窗口（保留兼容旧调用与单测，内部复用 DubbingSettingsPanel）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("配音设置")
        self.setMinimumWidth(680)
        layout = QVBoxLayout(self)

        self.panel = DubbingSettingsPanel(self)
        layout.addWidget(self.panel)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        # 代理常用控件属性，保持与历史单测/调用方的完全兼容
        for name in (
            "enabled", "backend", "execution_mode", "btn_colab_config",
            "local_workers", "local_dynamic_scale", "low_vram_reserve", "cuda_graph", "local_workers_hint",
            "repo", "python", "model", "device",
            "voice_mode", "preset", "preset_refresh", "preset_hint",
            "max_speedup", "merge_gap", "loudness_mode", "loudness_target",
            "loudness_hint", "track_mode", "replace_track", "track_hint", "overwrite",
        ):
            setattr(self, name, getattr(self.panel, name))

    def _save(self) -> None:
        if not self.panel.validate(self, only_when_enabled=False):
            return
        values = self.panel.collect_updates()
        try:
            if update_key is _config_utils.update_key:
                _config_utils.update_keys(values, add_missing=True)
            else:
                for key, value in values.items():
                    update_key(key, value, add_missing=True)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(error).__name__}: {error}")
            return
        self.accept()
