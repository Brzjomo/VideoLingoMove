"""独立的大模型 API 设置窗口。"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QMessageBox, QSpinBox,
    QVBoxLayout,
)

from core.config_utils import load_key_or, update_key


class APISettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("模型 API 设置")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.base_url = QLineEdit(str(load_key_or("api.base_url", "")))
        self.base_url.setPlaceholderText("例如 https://api.deepseek.com")
        self.api_key = QLineEdit(str(load_key_or("api.key", "")))
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.model = QLineEdit(str(load_key_or("api.model", "")))
        self.model.setPlaceholderText("例如 deepseek-chat")
        self.max_tokens = QSpinBox()
        self.max_tokens.setRange(256, 32768)
        self.max_tokens.setValue(int(load_key_or("api.max_tokens", 8192) or 8192))
        self.max_tokens.setToolTip("单次回答的最大输出 token；长翻译可适当提高")
        self.workers = QSpinBox()
        self.workers.setRange(1, 2500)
        self.workers.setValue(int(load_key_or("api.max_workers", 8) or 8))
        self.workers.setToolTip("同时发出的 LLM 请求数；默认 8 足够单视频")

        form.addRow("Base URL", self.base_url)
        form.addRow("API Key", self.api_key)
        form.addRow("模型", self.model)
        form.addRow("最大输出 token", self.max_tokens)
        form.addRow("翻译并发", self.workers)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self) -> None:
        try:
            for key, value in {
                "api.base_url": self.base_url.text().strip(),
                "api.key": self.api_key.text().strip(),
                "api.model": self.model.text().strip(),
                "api.max_tokens": int(self.max_tokens.value()),
                "api.max_workers": int(self.workers.value()),
            }.items():
                update_key(key, value, add_missing=True)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(error).__name__}: {error}")
            return
        self.accept()
