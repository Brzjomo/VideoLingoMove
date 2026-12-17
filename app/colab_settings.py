"""Google Colab 算力设置面板、登录向导与独立管理弹窗。"""

from __future__ import annotations

import time
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Set

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core import config_utils as _config_utils
from core.config_utils import load_key_or, update_key
from core.dubbing.colab_api import (
    HIGH_MEM_ONLY_ACCELERATORS,
    build_gpu_specs,
    choose_default_accelerator,
)
from core.dubbing.colab_auth import ColabAuthManager
from core.dubbing.colab_pool import get_colab_pool
from core.dubbing.reference import infer_local_model_variant


_DETACHED_WORKERS: Set["_AsyncCallWorker"] = set()


class _AsyncCallWorker(QThread):
    """Run blocking Colab API/auth calls off the Qt UI thread."""

    finished_ok = Signal(object)
    finished_err = Signal(str)

    def __init__(self, fn: Callable[[], Any], parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            res = self._fn()
            self.finished_ok.emit(res)
        except Exception as exc:  # noqa: BLE001
            self.finished_err.emit(str(exc))


class ColabLoginDialog(QDialog):
    """Browser-assisted OAuth2 login dialog (no WSL2 / no GCP project needed)."""

    def __init__(self, parent=None, *, proxy: str = "", client_config_path: str = ""):
        super().__init__(parent)
        self.setWindowTitle("登录 Google Colab 账号")
        self.setMinimumWidth(620)
        self.profile = None
        self._oauth_session = None
        self._worker: Optional[_AsyncCallWorker] = None

        pool = get_colab_pool()
        self._auth = pool.auth
        self._auth.configure(
            auth_mode="oauth2",
            proxy=proxy,
            client_config_path=client_config_path,
        )

        layout = QVBoxLayout(self)
        hint = QLabel(
            "1. 点击「打开浏览器授权」，用你的 Google 账号（含 Colab 订阅）同意授权；\n"
            "2. 页面会展示一串授权码（Authorization Code），复制后粘贴到下方输入框；\n"
            "3. 点击「完成登录」即可，本地仅在系统凭据库/安全文件中保存加密令牌。"
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        try:
            self._oauth_session = self._auth.begin_oauth_login(proxy=proxy)
            url_text = self._oauth_session.auth_url
            init_err = ""
        except Exception as exc:  # noqa: BLE001
            url_text = ""
            init_err = str(exc)

        form = QFormLayout()
        url_row = QHBoxLayout()
        self.url_edit = QLineEdit(url_text)
        self.url_edit.setReadOnly(True)
        self.btn_open = QPushButton("打开浏览器授权")
        self.btn_copy = QPushButton("复制链接")
        self.btn_open.clicked.connect(self._open_browser)
        self.btn_copy.clicked.connect(self._copy_url)
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(self.btn_open)
        url_row.addWidget(self.btn_copy)
        form.addRow("授权链接", url_row)

        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("粘贴 Google 页面给出的授权码（或完整回调 URL）")
        form.addRow("授权码", self.code_edit)
        layout.addLayout(form)

        self.status_label = QLabel(init_err or "请先在浏览器完成授权，再粘贴授权码。")
        self.status_label.setStyleSheet("color: #c0392b" if init_err else "color: gray")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.ok_btn = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_btn.setText("完成登录")
        self.ok_btn.setEnabled(bool(url_text))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self._submit)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        if not url_text:
            self.btn_open.setEnabled(False)
            self.btn_copy.setEnabled(False)

    def _open_browser(self) -> None:
        url = self.url_edit.text().strip()
        if url:
            webbrowser.open(url)
            self.status_label.setStyleSheet("color: #2e7d32")
            self.status_label.setText("已打开浏览器，请在页面同意授权后复制授权码粘贴到上方。")

    def _copy_url(self) -> None:
        url = self.url_edit.text().strip()
        if url:
            QApplication.clipboard().setText(url)
            self.status_label.setStyleSheet("color: #2e7d32")
            self.status_label.setText("授权链接已复制到剪贴板。")

    def _submit(self) -> None:
        code = self.code_edit.text().strip()
        if not code:
            QMessageBox.warning(self, "缺少授权码", "请粘贴浏览器页面显示的授权码。")
            return
        if self._oauth_session is None:
            return
        self.ok_btn.setEnabled(False)
        self.status_label.setStyleSheet("color: gray")
        self.status_label.setText("正在向 Google 交换授权令牌…")

        session = self._oauth_session
        worker = _AsyncCallWorker(lambda: self._auth.finish_oauth_login(session, code), self)
        self._worker = worker
        worker.finished_ok.connect(self._on_login_ok)
        worker.finished_err.connect(self._on_login_err)
        worker.start()

    def _on_login_ok(self, profile) -> None:
        self.profile = profile
        self.accept()

    def _on_login_err(self, err: str) -> None:
        self.ok_btn.setEnabled(True)
        self.status_label.setStyleSheet("color: #c0392b")
        self.status_label.setText(f"登录失败：{err}")


class ColabSettingsPanel(QWidget):
    """Colab 算力、余额、规格、权重一致性与自动释放管理面板。"""

    def __init__(self, parent=None, *, embedded: bool = True):
        super().__init__(parent)
        self._embedded = embedded
        self._closing = False
        self._signed_in = False
        self._workers: List[_AsyncCallWorker] = []
        self._last_eligible_gpus: List[str] = []
        self._last_ineligible_gpus: List[str] = []
        self._has_refreshed_specs = False
        self._last_balance_key: Optional[tuple] = None
        self._last_account_from_cache = False
        self._last_account_fetched_at = 0.0
        self._refresh_in_flight = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # ---- 1. 账号与算力单元余额 ----
        acct_box = QGroupBox("Google Colab 账号与算力单元余额")
        acct_form = QFormLayout(acct_box)
        acct_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.auth_mode = QComboBox()
        self.auth_mode.addItem("浏览器 OAuth2 登录（推荐，免装 gcloud/WSL）", "oauth2")
        self.auth_mode.addItem("gcloud ADC 凭证（复用本地命令行登录）", "adc")
        current_auth = str(load_key_or("dubbing.colab.auth_mode", "oauth2") or "oauth2").lower()
        self.auth_mode.setCurrentIndex(max(0, self.auth_mode.findData(current_auth)))

        self.proxy = QLineEdit(str(load_key_or("dubbing.colab.proxy", "") or ""))
        self.proxy.setPlaceholderText("留空跟随系统/环境变量（例如 http://127.0.0.1:7890）")

        auth_row = QHBoxLayout()
        auth_row.addWidget(self.auth_mode, 1)
        auth_row.addSpacing(10)
        auth_row.addWidget(QLabel("代理"))
        auth_row.addWidget(self.proxy, 1)
        acct_form.addRow("认证与网络", auth_row)

        self.account_label = QLabel("未查询")
        self.balance_label = QLabel("—")
        self.balance_label.setStyleSheet("font-weight: 600;")

        acct_btn_row = QHBoxLayout()
        self.btn_login = QPushButton("登录 Google 账号…")
        self.btn_logout = QPushButton("退出登录")
        self.btn_refresh = QPushButton("刷新余额与算力规格")
        self.btn_login.clicked.connect(self._open_login)
        self.btn_logout.clicked.connect(self._logout)
        self.btn_refresh.clicked.connect(self.refresh_account_async)
        acct_btn_row.addWidget(self.account_label, 1)
        acct_btn_row.addWidget(self.btn_login)
        acct_btn_row.addWidget(self.btn_logout)
        acct_btn_row.addWidget(self.btn_refresh)
        acct_form.addRow("账号状态", acct_btn_row)
        acct_form.addRow("算力单元余额", self.balance_label)
        root.addWidget(acct_box)

        # ---- 2. 模型权重、算力规格与负载均衡 ----
        deploy_box = QGroupBox("Ming 3.0 部署与负载均衡")
        deploy_form = QFormLayout(deploy_box)
        deploy_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.execution_mode = QComboBox()
        self.execution_mode.addItem("仅本地（不连接 Colab）", "local")
        self.execution_mode.addItem("本地 + Colab 负载均衡（推荐，并行分担）", "hybrid")
        self.execution_mode.addItem("仅在 Colab 上运行（本地可干别的）", "colab_only")
        cur_mode = str(load_key_or("dubbing.execution_mode", "local") or "local").lower()
        self.execution_mode.setCurrentIndex(max(0, self.execution_mode.findData(cur_mode)))
        self.execution_mode.currentIndexChanged.connect(self._sync_hints)
        deploy_form.addRow("执行模式", self.execution_mode)

        local_model = str(load_key_or("dubbing.model", "") or "")
        local_variant = infer_local_model_variant(local_model)
        self.model_variant = QComboBox()
        self.model_variant.addItem(f"跟随本地设置（当前本地：{local_variant}）", "follow_local")
        self.model_variant.addItem("Ming-3.0-tts-0.5b（轻量，约 3.2GB 显存）", "0.5b")
        self.model_variant.addItem("Ming-3.0-tts-tiny（MoE 7.9B/1.3B，需 ≥24GB 显存）", "tiny")
        cur_var = str(load_key_or("dubbing.colab.model_variant", "follow_local") or "follow_local")
        self.model_variant.setCurrentIndex(max(0, self.model_variant.findData(cur_var)))
        self.model_variant.currentIndexChanged.connect(self._on_variant_changed)
        deploy_form.addRow("Ming 3.0 权重", self.model_variant)

        self.variant_warn = QLabel("")
        self.variant_warn.setStyleSheet("color: #d35400")
        self.variant_warn.setWordWrap(True)
        self.variant_warn.setVisible(False)
        deploy_form.addRow("", self.variant_warn)

        self.accelerator = QComboBox()
        self.shape = QComboBox()
        self.shape.addItem("标准内存", "standard")
        self.shape.addItem("高内存 (High-RAM)", "highmem")
        cur_shape = str(load_key_or("dubbing.colab.shape", "standard") or "standard").lower()
        if cur_shape not in ("standard", "highmem"):
            cur_shape = "standard"
        self._user_shape = cur_shape
        self.shape.setCurrentIndex(max(0, self.shape.findData(cur_shape)))
        self.accelerator.currentIndexChanged.connect(self._sync_shape_for_accelerator)
        self.shape.currentIndexChanged.connect(self._on_shape_changed)

        spec_row = QHBoxLayout()
        spec_row.addWidget(self.accelerator, 2)
        spec_row.addSpacing(10)
        spec_row.addWidget(QLabel("内存规格"))
        spec_row.addWidget(self.shape, 1)
        deploy_form.addRow("GPU 算力规格", spec_row)
        self._populate_gpu_combo(
            eligible_gpus=[],
            configured=str(load_key_or("dubbing.colab.accelerator", "auto") or "auto"),
        )

        self.instance_count = QSpinBox()
        self.instance_count.setRange(1, 4)
        self.instance_count.setValue(
            max(1, min(4, int(load_key_or("dubbing.colab.instance_count", 1) or 1)))
        )
        self.instance_count.setToolTip("同时申请的 Colab GPU 实例数；多实例可成倍加速但成倍消耗计算单元")
        self.instance_count.valueChanged.connect(self._sync_hints)

        self.idle_release_minutes = QSpinBox()
        self.idle_release_minutes.setRange(0, 120)
        self.idle_release_minutes.setSuffix(" 分钟")
        raw_idle = load_key_or("dubbing.colab.idle_release_minutes", 5)
        idle_val = 5 if raw_idle is None else int(raw_idle)
        self.idle_release_minutes.setValue(max(0, min(120, idle_val)))
        self.idle_release_minutes.setToolTip("整批队列全部完成后空闲多久自动释放实例；0 表示立刻释放")

        concurrency_row = QHBoxLayout()
        concurrency_row.addWidget(self.instance_count, 1)
        concurrency_row.addSpacing(12)
        concurrency_row.addWidget(QLabel("队列完成后空闲释放"))
        concurrency_row.addWidget(self.idle_release_minutes, 1)
        deploy_form.addRow("并发实例数", concurrency_row)

        self.concurrency_hint = QLabel("")
        self.concurrency_hint.setStyleSheet("color: gray")
        self.concurrency_hint.setWordWrap(True)
        deploy_form.addRow("", self.concurrency_hint)

        self.prefer_numeric_remote = QCheckBox(
            "含数字/百分比/货币/单位符号的任务优先分配给远程 Linux（自动启用 pynini FST 文本正则化）"
        )
        self.prefer_numeric_remote.setChecked(
            bool(load_key_or("dubbing.colab.prefer_numeric_remote", True))
        )
        deploy_form.addRow("", self.prefer_numeric_remote)

        self.voice_sync_hint = QLabel(
            "音色与参数同步：与本地「音色来源 / 语速 / 响度 / 种子 1895」完全一致；"
            "若使用本地自定义或视频截取音色，会自动上传并注册到 Colab。"
        )
        self.voice_sync_hint.setStyleSheet("color: gray")
        self.voice_sync_hint.setWordWrap(True)
        deploy_form.addRow("", self.voice_sync_hint)
        root.addWidget(deploy_box)

        # ---- 3. 实时实例监控与手动管理 ----
        monitor_box = QGroupBox("Colab 实例生命周期与状态监控")
        monitor_layout = QVBoxLayout(monitor_box)

        self.runtime_table = QTableWidget(0, 6)
        self.runtime_table.setHorizontalHeaderLabels(
            ["实例", "GPU", "权重", "状态", "已完成句数", "运行时长 / 空闲释放"]
        )
        self.runtime_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.runtime_table.verticalHeader().setVisible(False)
        self.runtime_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.runtime_table.setMinimumHeight(110)
        self.runtime_table.setMaximumHeight(160)
        monitor_layout.addWidget(self.runtime_table)

        ctrl_row = QHBoxLayout()
        self.btn_warmup = QPushButton("预热测试实例")
        self.btn_release = QPushButton("立即释放全部实例")
        self.btn_cleanup_remote = QPushButton("清理远端残留实例")
        self.btn_warmup.clicked.connect(self._warmup_test)
        self.btn_release.clicked.connect(self._release_all_now)
        self.btn_cleanup_remote.clicked.connect(self._cleanup_remote_assignments)
        ctrl_row.addWidget(self.btn_warmup)
        ctrl_row.addWidget(self.btn_release)
        ctrl_row.addWidget(self.btn_cleanup_remote)
        ctrl_row.addStretch(1)
        monitor_layout.addLayout(ctrl_row)

        self.monitor_status = QLabel("提示：仅本地模式不会启动 Colab；退出主程序时会自动释放全部活跃实例。")
        self.monitor_status.setStyleSheet("color: gray")
        self.monitor_status.setWordWrap(True)
        monitor_layout.addWidget(self.monitor_status)
        root.addWidget(monitor_box)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self.refresh_runtime_table)
        if not self._embedded:
            self._poll_timer.start()

        self._auth_checked = False
        self._auth_check_in_flight = False
        if self._should_sync_auth_status():
            self._reload_local_auth_status()
            has_fresh_cache = self._restore_cached_account_info()
            self._sync_hints()
            self.refresh_runtime_table()
            if self._signed_in and (not self._embedded or not has_fresh_cache):
                QTimer.singleShot(0, self.refresh_on_show)
        else:
            self.account_label.setText("正在检测登录状态…")
            self.account_label.setStyleSheet("color: #666")
            self._sync_hints()
            self.refresh_runtime_table()
            if not self._embedded:
                QTimer.singleShot(0, self._reload_local_auth_status_async)

    # ------------------------------------------------------------------ UI helpers

    def stop_polling(self) -> None:
        self._closing = True
        if self._poll_timer.isActive():
            self._poll_timer.stop()
        for worker in list(self._workers):
            if worker.isRunning():
                worker.setParent(None)
                _DETACHED_WORKERS.add(worker)
                worker.finished.connect(lambda w=worker: _DETACHED_WORKERS.discard(w))
        self._workers.clear()

    def _effective_variant(self) -> str:
        choice = str(self.model_variant.currentData() or "follow_local")
        if choice in ("0.5b", "tiny"):
            return choice
        return infer_local_model_variant(str(load_key_or("dubbing.model", "") or ""))

    def _on_shape_changed(self) -> None:
        if self.shape.isEnabled():
            self._user_shape = str(self.shape.currentData() or "standard")

    def _sync_shape_for_accelerator(self) -> None:
        selected = str(self.accelerator.currentData() or "auto")
        if selected.lower() == "auto":
            effective_gpu = choose_default_accelerator(
                self._last_eligible_gpus,
                model_variant=self._effective_variant(),
            )
        else:
            effective_gpu = selected.upper()
        if effective_gpu in HIGH_MEM_ONLY_ACCELERATORS:
            self.shape.blockSignals(True)
            self.shape.setCurrentIndex(max(0, self.shape.findData("highmem")))
            self.shape.blockSignals(False)
            self.shape.setEnabled(False)
            self.shape.setToolTip(
                f"{effective_gpu} 固定为高内存 (High-RAM)，不可手动切换（与 Colab 网页端一致）"
            )
        else:
            self.shape.blockSignals(True)
            self.shape.setCurrentIndex(max(0, self.shape.findData(self._user_shape)))
            self.shape.blockSignals(False)
            self.shape.setEnabled(True)
            self.shape.setToolTip("T4 / A100 等机型可选标准内存或高内存 (High-RAM)")

    def _populate_gpu_combo(
        self,
        eligible_gpus: List[str],
        *,
        ineligible_gpus: Optional[List[str]] = None,
        configured: Optional[str] = None,
    ) -> None:
        current_value = configured if configured is not None else (self.accelerator.currentData() or "auto")
        variant = self._effective_variant()
        default_pick = choose_default_accelerator(eligible_gpus, model_variant=variant)
        self.accelerator.blockSignals(True)
        self.accelerator.clear()
        self.accelerator.addItem(
            f"自动选择（默认 {default_pick} 优先）",
            "auto",
        )
        specs = build_gpu_specs(
            eligible_gpus,
            ineligible_gpus=ineligible_gpus if ineligible_gpus is not None else self._last_ineligible_gpus,
            model_variant=variant,
        )
        for spec in specs:
            if not self._has_refreshed_specs and not eligible_gpus:
                prefix = "（待刷新）"
            else:
                prefix = "✓ " if spec.eligible else "（当前账号不可用）"
            rate_txt = f" ~{spec.approx_cu_rate:g} CU/h" if spec.approx_cu_rate > 0 else ""
            text = f"{prefix}{spec.label}{rate_txt}"
            self.accelerator.addItem(text, spec.name)
            idx = self.accelerator.count() - 1
            if spec.note:
                self.accelerator.setItemData(idx, spec.note, Qt.ItemDataRole.ToolTipRole)
            if (self._has_refreshed_specs or eligible_gpus) and not spec.eligible:
                item = self.accelerator.model().item(idx)
                if item is not None:
                    item.setEnabled(False)
        target_idx = self.accelerator.findData(str(current_value).upper() if str(current_value).lower() != "auto" else "auto")
        self.accelerator.setCurrentIndex(max(0, target_idx))
        self.accelerator.blockSignals(False)
        self._sync_shape_for_accelerator()

    def _on_variant_changed(self) -> None:
        self._populate_gpu_combo(self._last_eligible_gpus, ineligible_gpus=self._last_ineligible_gpus)
        self._sync_hints()

    def _sync_hints(self) -> None:
        mode = str(self.execution_mode.currentData() or "local")
        local_var = infer_local_model_variant(str(load_key_or("dubbing.model", "") or ""))
        selected_var = str(self.model_variant.currentData() or "follow_local")
        effective_var = self._effective_variant()
        mismatch = mode == "hybrid" and selected_var != "follow_local" and effective_var != local_var
        self.variant_warn.setVisible(mismatch)
        if mismatch:
            self.variant_warn.setText(
                f"⚠ 混合模式下本地是 {local_var}，而 Colab 选了 {effective_var}：同一视频不同句子可能出现轻微音色差异，建议保持「跟随本地设置」。"
            )
        count = int(self.instance_count.value())
        idle_min = int(self.idle_release_minutes.value())
        idle_txt = "队列结束后立刻释放" if idle_min == 0 else f"队列结束后空闲 {idle_min} 分钟自动释放"
        self.concurrency_hint.setText(
            f"当前并发：{count} 个 Colab 实例（计算单元消耗 ≈ 单实例 × {count}）；{idle_txt}。"
        )

    def _should_sync_auth_status(self) -> bool:
        pool = get_colab_pool()
        auth = pool.auth
        if getattr(auth.status, "__func__", None) is not ColabAuthManager.status:
            return True
        if str(self.auth_mode.currentData() or "oauth2") == "adc":
            return False
        has_cached = getattr(auth, "has_cached_credentials", None)
        return not callable(has_cached) or bool(has_cached())

    def _apply_auth_status_info(self, info: Dict[str, Any]) -> None:
        self._auth_checked = True
        self._signed_in = bool(info.get("signed_in"))
        if self._signed_in:
            who = info.get("email") or f"已登录（{info.get('source')}）"
            self.account_label.setText(f"已登录：{who}")
            self.account_label.setStyleSheet("color: #2e7d32")
        else:
            self.account_label.setText("未登录（点击右侧登录 Google 账号）")
            self.account_label.setStyleSheet("color: #666")

    def _reload_local_auth_status(self) -> None:
        pool = get_colab_pool()
        auth = pool.auth
        auth.configure(
            auth_mode=str(self.auth_mode.currentData() or "oauth2"),
            proxy=self.proxy.text().strip(),
        )
        info = auth.status(probe_email=False)
        self._apply_auth_status_info(info)

    def _reload_local_auth_status_async(self) -> None:
        if self._closing or self._auth_check_in_flight:
            return
        self._auth_check_in_flight = True
        auth_mode = str(self.auth_mode.currentData() or "oauth2")
        proxy = self.proxy.text().strip()

        def probe() -> Dict[str, Any]:
            pool = get_colab_pool()
            auth = pool.auth
            auth.configure(auth_mode=auth_mode, proxy=proxy)
            return auth.status(probe_email=False)

        def ok(info: Dict[str, Any]) -> None:
            self._auth_check_in_flight = False
            if self._closing:
                return
            self._apply_auth_status_info(info)
            if self._signed_in:
                has_fresh_cache = self._restore_cached_account_info()
                if (not self._embedded or not has_fresh_cache) and (
                    self._last_account_fetched_at <= 0.0
                    or (time.time() - self._last_account_fetched_at) > 15.0
                ):
                    self.refresh_account_async()

        def err(_msg: str) -> None:
            self._auth_check_in_flight = False

        self._run_async(probe, ok, err)

    @staticmethod
    def _balance_key(info) -> tuple:
        return (
            int(getattr(info, "active_assignments", 0) or 0),
            getattr(info, "current_balance", None),
            round(float(getattr(info, "consumption_rate_hourly", 0.0) or 0.0), 6),
        )

    def _render_balance_label(self, info, *, from_cache: bool = False) -> None:
        bal = f"{info.current_balance:.2f} 算力单元" if info.current_balance is not None else "未知"
        cache_tag = "（上次缓存，后台更新中）" if from_cache else ""
        self.balance_label.setText(
            f"{bal}  |  当前消耗速率：{info.consumption_rate_hourly:.2f}/小时  |  "
            f"远端活跃实例：{info.active_assignments} 个{cache_tag}"
        )

    def _sync_balance_from_pool(self) -> None:
        if not self._signed_in:
            return
        pool = get_colab_pool()
        cached = pool.get_cached_account_info(model_variant=self._effective_variant())
        if cached is None:
            return
        info, _updated_at = cached
        new_key = self._balance_key(info)
        if self._last_balance_key != new_key:
            self._last_balance_key = new_key
            self._render_balance_label(info, from_cache=self._last_account_from_cache)

    def _apply_account_info(self, info, *, from_cache: bool = False) -> None:
        email = info.email or "Google 账号"
        tier = info.subscription_tier
        tier_suffix = f"（{tier}）" if tier and tier != "UNKNOWN" else ""
        self.account_label.setText(f"已登录：{email}{tier_suffix}")
        self.account_label.setStyleSheet("color: #2e7d32")
        self._last_balance_key = self._balance_key(info)
        self._last_account_from_cache = from_cache
        if not from_cache:
            self._last_account_fetched_at = time.time()
        self._render_balance_label(info, from_cache=from_cache)
        self._last_eligible_gpus = list(info.eligible_gpus)
        self._last_ineligible_gpus = list(info.ineligible_gpus)
        self._has_refreshed_specs = True
        self._populate_gpu_combo(
            self._last_eligible_gpus,
            ineligible_gpus=self._last_ineligible_gpus,
        )
        self.monitor_status.setText(
            f"可用 GPU：{', '.join(info.eligible_gpus) or '无'}"
            + (f"（不可用：{', '.join(info.ineligible_gpus)}）" if info.ineligible_gpus else "")
            + f"  |  远端活跃实例：{info.active_assignments} 个"
        )
        self.refresh_runtime_table()

    def _restore_cached_account_info(self) -> bool:
        if not self._signed_in:
            return False
        cached = get_colab_pool().get_cached_account_info(model_variant=self._effective_variant())
        if cached is None:
            return False
        info, updated_at = cached
        age = time.time() - float(updated_at or 0.0)
        is_fresh = bool(info.eligible_gpus) and age <= 300.0
        self._apply_account_info(info, from_cache=not is_fresh)
        return is_fresh

    def _run_async(self, fn: Callable[[], Any], on_ok: Callable[[Any], None], on_err: Callable[[str], None]) -> None:
        worker = _AsyncCallWorker(fn, self)
        self._workers.append(worker)

        def cleanup() -> None:
            if worker in self._workers:
                self._workers.remove(worker)

        worker.finished_ok.connect(on_ok)
        worker.finished_err.connect(on_err)
        worker.finished.connect(cleanup)
        worker.start()

    # ------------------------------------------------------------------ Actions

    def _open_login(self) -> None:
        self.auth_mode.setCurrentIndex(max(0, self.auth_mode.findData("oauth2")))
        dialog = ColabLoginDialog(
            self,
            proxy=self.proxy.text().strip(),
            client_config_path=str(load_key_or("dubbing.colab.oauth_client_config", "") or ""),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._reload_local_auth_status()
            self.refresh_account_async()

    def _logout(self) -> None:
        pool = get_colab_pool()
        pool.auth.logout()
        pool.clear_account_cache()
        self._last_eligible_gpus = []
        self._last_ineligible_gpus = []
        self._has_refreshed_specs = False
        self._last_balance_key = None
        self._last_account_from_cache = False
        self._last_account_fetched_at = 0.0
        self._populate_gpu_combo([], ineligible_gpus=[], configured=self.accelerator.currentData() or "auto")
        self.balance_label.setText("—")
        self._reload_local_auth_status()
        self.refresh_runtime_table()
        self.monitor_status.setText("已退出 Google Colab 登录并清除本地令牌。")

    def pause_polling(self) -> None:
        if self._poll_timer.isActive():
            self._poll_timer.stop()

    def refresh_on_show(self) -> None:
        if self._closing:
            return
        if not self._poll_timer.isActive():
            self._poll_timer.start()
        self.refresh_runtime_table()
        if not self._auth_checked:
            if self._should_sync_auth_status():
                self._reload_local_auth_status()
                if self._signed_in:
                    self._restore_cached_account_info()
            else:
                self._reload_local_auth_status_async()
                return
        if not self._signed_in or self._refresh_in_flight:
            return
        if self._last_account_fetched_at <= 0.0 or (time.time() - self._last_account_fetched_at) > 15.0:
            self.refresh_account_async()

    def refresh_account_async(self) -> None:
        if self._closing or self._refresh_in_flight:
            return
        pool = get_colab_pool()
        pool.auth.configure(
            auth_mode=str(self.auth_mode.currentData() or "oauth2"),
            proxy=self.proxy.text().strip(),
            client_config_path=str(load_key_or("dubbing.colab.oauth_client_config", "") or ""),
        )
        pool.client.set_proxy(self.proxy.text().strip())
        variant = self._effective_variant()

        self._refresh_in_flight = True
        self.btn_refresh.setEnabled(False)
        if not self._has_refreshed_specs:
            self.balance_label.setText("正在查询 Google Colab 余额与算力规格…")
        self.monitor_status.setText("正在刷新账号余额、算力规格与远端实例状态…")

        def ok(info) -> None:
            self._refresh_in_flight = False
            if self._closing:
                return
            self.btn_refresh.setEnabled(True)
            self._apply_account_info(info, from_cache=False)

        def err(msg: str) -> None:
            self._refresh_in_flight = False
            if self._closing:
                return
            self.btn_refresh.setEnabled(True)
            self.refresh_runtime_table()
            if not self._has_refreshed_specs:
                self.balance_label.setText(f"查询失败：{msg}")
            self.monitor_status.setText(f"查询余额/规格失败：{msg}")

        self._run_async(lambda: pool.fetch_account_info(model_variant=variant), ok, err)

    def _warmup_test(self) -> None:
        pool = get_colab_pool()
        pool.auth.configure(
            auth_mode=str(self.auth_mode.currentData() or "oauth2"),
            proxy=self.proxy.text().strip(),
        )
        pool.client.set_proxy(self.proxy.text().strip())
        variant = self._effective_variant()
        acc = str(self.accelerator.currentData() or "auto")
        shape = str(self.shape.currentData() or "standard")
        git_url = str(load_key_or("dubbing.colab.ming_git_url", "https://github.com/inclusionAI/Ming-3.0-tts.git") or "https://github.com/inclusionAI/Ming-3.0-tts.git")
        self.btn_warmup.setEnabled(False)
        self.monitor_status.setText(f"正在预热 1 个 Colab 测试实例（{acc} / {variant}），首次部署需 1–3 分钟…")

        def work():
            pool.mark_busy()
            try:
                slots = pool.acquire_workers(
                    count=1,
                    model_variant=variant,
                    accelerator=acc,
                    shape=shape,
                    git_url=git_url,
                    log=lambda _m: None,
                )
                return slots[0].snapshot() if slots else {}
            finally:
                pool.mark_idle(idle_minutes=float(self.idle_release_minutes.value()))

        def ok(snap: dict) -> None:
            if self._closing:
                return
            self.btn_warmup.setEnabled(True)
            self.refresh_runtime_table()
            fst = "pynini 已开启" if snap.get("fst_normalization") else "pynini 未开启"
            self.monitor_status.setText(
                f"预热成功：{snap.get('accelerator')} / {snap.get('model_variant')}（{fst}），将复用至队列运行。"
            )

        def err(msg: str) -> None:
            if self._closing:
                return
            self.btn_warmup.setEnabled(True)
            self.refresh_runtime_table()
            self.monitor_status.setText(f"预热失败：{msg}")

        self._run_async(work, ok, err)

    def _release_all_now(self) -> None:
        pool = get_colab_pool()
        self.btn_release.setEnabled(False)
        self.monitor_status.setText("正在释放全部本地管理的 Colab 实例…")

        def ok(count: int) -> None:
            if self._closing:
                return
            self.btn_release.setEnabled(True)
            self.refresh_runtime_table()
            if self._signed_in:
                self.refresh_account_async()
            self.monitor_status.setText(f"已立即释放 {count} 个 Colab 实例。")

        def err(msg: str) -> None:
            if self._closing:
                return
            self.btn_release.setEnabled(True)
            self.monitor_status.setText(f"释放失败：{msg}")

        self._run_async(lambda: pool.release_all(reason="用户手动释放"), ok, err)

    def _cleanup_remote_assignments(self) -> None:
        pool = get_colab_pool()
        pool.auth.configure(
            auth_mode=str(self.auth_mode.currentData() or "oauth2"),
            proxy=self.proxy.text().strip(),
        )
        pool.client.set_proxy(self.proxy.text().strip())
        self.btn_cleanup_remote.setEnabled(False)
        self.monitor_status.setText("正在扫描账号下远端残留实例…")

        def work() -> int:
            managed = pool.release_all(reason="清理残留")
            assignments = pool.client.list_assignments()
            remote_released = 0
            for item in assignments:
                ep = str(item.get("endpoint") or "")
                if ep:
                    try:
                        pool.client.unassign_runtime(ep)
                        remote_released += 1
                    except Exception:  # noqa: BLE001
                        pass
            pool.clear_remote_assignments_cache()
            return managed + remote_released

        def ok(count: int) -> None:
            if self._closing:
                return
            self.btn_cleanup_remote.setEnabled(True)
            self.refresh_runtime_table()
            if self._signed_in:
                self.refresh_account_async()
            self.monitor_status.setText(
                f"远端扫描完成：已释放 {count} 个残留实例。" if count else "远端没有残留的 Colab 实例。"
            )

        def err(msg: str) -> None:
            if self._closing:
                return
            self.btn_cleanup_remote.setEnabled(True)
            self.monitor_status.setText(f"清理远端实例失败：{msg}")

        self._run_async(work, ok, err)

    def refresh_runtime_table(self) -> None:
        pool = get_colab_pool()
        snapshots = pool.snapshot()
        unmanaged = pool.unmanaged_remote_assignments()
        self.runtime_table.setRowCount(len(snapshots) + len(unmanaged))
        status_map = {
            "idle": "待机",
            "starting": "部署/加载中",
            "ready": "就绪",
            "busy": "合成中",
            "error": "异常",
            "released": "已释放",
        }
        for row, snap in enumerate(snapshots):
            idle_rem = float(snap.get("idle_remaining_seconds") or 0.0)
            elapsed = float(snap.get("elapsed") or 0.0)
            time_txt = f"{int(elapsed)}s"
            if idle_rem > 0:
                mins, secs = divmod(int(idle_rem), 60)
                time_txt += f" / 释放倒计时 {mins:02d}:{secs:02d}"
            fst = " (pynini)" if snap.get("fst_normalization") else ""
            values = [
                str(snap.get("slot_id") or ""),
                str(snap.get("accelerator") or ""),
                f"{snap.get('model_variant')}{fst}",
                status_map.get(str(snap.get("status") or ""), str(snap.get("status") or "")),
                str(snap.get("completed_jobs") or 0),
                time_txt,
            ]
            for col, val in enumerate(values):
                item = QTableWidgetItem(val)
                if snap.get("error"):
                    item.setToolTip(str(snap["error"]))
                self.runtime_table.setItem(row, col, item)
        for offset, remote in enumerate(unmanaged):
            row = len(snapshots) + offset
            ep = str(remote.get("endpoint") or "")
            acc = str(remote.get("accelerator") or "GPU").upper()
            values = [
                f"远端-{ep[:8]}",
                acc,
                "待接管",
                "远端运行中（任务启动自动接管）",
                "—",
                "远端活跃",
            ]
            for col, val in enumerate(values):
                item = QTableWidgetItem(val)
                if ep:
                    item.setToolTip(f"远端实例 endpoint: {ep}")
                self.runtime_table.setItem(row, col, item)
        self._sync_balance_from_pool()

    # ------------------------------------------------------------------ Config collect

    def validate(self, parent=None) -> bool:
        return True

    def collect_updates(self) -> Dict[str, Any]:
        return {
            "dubbing.execution_mode": str(self.execution_mode.currentData() or "local"),
            "dubbing.colab.auth_mode": str(self.auth_mode.currentData() or "oauth2"),
            "dubbing.colab.proxy": self.proxy.text().strip(),
            "dubbing.colab.model_variant": str(self.model_variant.currentData() or "follow_local"),
            "dubbing.colab.accelerator": str(self.accelerator.currentData() or "auto"),
            "dubbing.colab.shape": self._user_shape,
            "dubbing.colab.instance_count": int(self.instance_count.value()),
            "dubbing.colab.idle_release_minutes": int(self.idle_release_minutes.value()),
            "dubbing.colab.prefer_numeric_remote": self.prefer_numeric_remote.isChecked(),
        }


class ColabManagerDialog(QDialog):
    """独立 Colab 算力管理窗口，可从主窗口工具栏或配音设置直接打开。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Colab 算力与负载均衡管理")
        self.setMinimumWidth(780)
        layout = QVBoxLayout(self)

        self.panel = ColabSettingsPanel(self, embedded=False)
        layout.addWidget(self.panel)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        for name in (
            "execution_mode",
            "auth_mode",
            "proxy",
            "model_variant",
            "accelerator",
            "shape",
            "instance_count",
            "idle_release_minutes",
            "prefer_numeric_remote",
            "account_label",
            "balance_label",
            "runtime_table",
        ):
            setattr(self, name, getattr(self.panel, name))

    def _save(self) -> None:
        if not self.panel.validate(self):
            return
        values = self.panel.collect_updates()
        try:
            if update_key is _config_utils.update_key:
                _config_utils.update_keys(values, add_missing=True)
            else:
                for key, value in values.items():
                    update_key(key, value, add_missing=True)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(exc).__name__}: {exc}")
            return
        self.panel.stop_polling()
        self.accept()

    def reject(self) -> None:
        self.panel.stop_polling()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.panel.stop_polling()
        super().closeEvent(event)
