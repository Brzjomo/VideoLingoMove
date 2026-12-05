"""费用明细窗口：展示某个结果目录里归档的费用台账。

数据来自 `results/<视频名>/details/`：

* `cost_ledger.json` —— 逐次 LLM 调用（阶段、输入命中/未命中、输出、金额、峰谷、时间）；
* `cost_report.txt` / `cost.txt` —— 运行期写出的人读报表；
* `task.json` —— 旧结果没有台账时的总费用与耗时。

本模块只管展示；查找与解析在 `core.pricing.read_archived_cost()`，不依赖 Qt。
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
)

TIER_LABELS = {"peak": "高峰", "off_peak": "空闲"}

#: 台账里的阶段名是 `log_title`，对用户显示成中文；键名仍保留在 tooltip 里
STAGE_LABELS = {
    "summary": "术语提取",
    "sentence_splitbymeaning": "语义断句",
    "utterance_translate": "整段翻译",
    "polish_audit": "润色审校",
    "polish_subs": "字幕润色",
    "polish_subs_nothink": "字幕润色",
    "align_subs": "时间轴对齐",
    "subtitle_trim": "字幕裁剪",
    "default": "LLM 调用",
    "llm": "LLM 调用",
}


def stage_label(stage: str) -> str:
    """`log_title` → 中文阶段名；未知阶段原样显示（不要吞掉信息）。"""
    text = str(stage or "").strip()
    if not text:
        return "(未标注)"
    if text in STAGE_LABELS:
        return STAGE_LABELS[text]
    if text.startswith("translate_"):
        return "翻译"
    if text.startswith("polish_subs"):
        return "字幕润色"
    return text


def _tokens(value: Any) -> str:
    try:
        return f"{int(value or 0):,}"
    except (TypeError, ValueError):
        return "0"


def _money(value: Any, digits: int = 4) -> str:
    try:
        return f"{float(value or 0):.{digits}f}"
    except (TypeError, ValueError):
        return "0.0000"


def _duration(seconds: Any) -> str:
    try:
        total = max(0, int(round(float(seconds or 0))))
    except (TypeError, ValueError):
        total = 0
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _share(value: float) -> str:
    """占比：10% 以上取整，10% 以下留一位小数（小阶段不会全显示成 0%）。"""
    value = max(0.0, float(value or 0.0))
    return f"{value:.1f}%" if 0 < value < 10 else f"{value:.0f}%"


def _time_text(value: Any) -> str:
    text = str(value or "").replace("T", " ")
    return text[:19] if text else "-"


class CostDialog(QDialog):
    """只读窗口：总览 + 按阶段 + 逐次调用 + 报表原文。"""

    def __init__(
        self,
        parent=None,
        result_dir: Optional[Path] = None,
        *,
        video: str = "",
        amount: float = 0.0,
        seconds: float = 0.0,
        report: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(parent)
        from core import pricing

        self.report = report if report is not None else pricing.read_archived_cost(
            result_dir, video=video, amount=amount, seconds=seconds)
        self.setWindowTitle("费用明细")
        self.resize(920, 680)

        layout = QVBoxLayout(self)
        layout.addWidget(self._build_summary())
        layout.addWidget(self._build_tabs(), 1)
        layout.addWidget(self._build_notes())
        layout.addLayout(self._build_buttons())

    # ------------------------------------------------------------ 总览 ----

    def _build_summary(self) -> QLabel:
        report = self.report
        video = html.escape(str(report.get("video") or "（未知视频）"))
        amount = _money(report.get("amount"))
        currency = html.escape(str(report.get("currency") or "CNY"))
        calls = int(report.get("calls") or 0)
        tokens = report.get("tokens") or {}
        rate = float(report.get("cache_hit_rate") or 0.0) * 100
        tiers = report.get("tiers") or {}
        seconds = report.get("seconds") or 0

        label = QLabel(
            f"<b>{video}</b><br>"
            f"总费用 <b style='font-size:15px'>{amount}</b> {currency}"
            f" &nbsp;·&nbsp; 调用 {calls} 次"
            f" &nbsp;·&nbsp; 缓存命中率 {rate:.1f}%"
            f" &nbsp;·&nbsp; 峰/谷 {int(tiers.get('peak') or 0)}/{int(tiers.get('off_peak') or 0)}"
            f" &nbsp;·&nbsp; 耗时 {_duration(seconds)}<br>"
            f"输入 {_tokens(tokens.get('input_cache_miss'))} 未命中"
            f" / {_tokens(tokens.get('input_cache_hit'))} 命中"
            f" &nbsp;·&nbsp; 输出 {_tokens(tokens.get('output'))}"
        )
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setWordWrap(True)
        label.setStyleSheet("padding: 6px 4px;")
        return label

    # ------------------------------------------------------------ 表格 ----

    def _make_table(self, headers: List[str], stretch_column: int = 0) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        # 只让名称列吸收多余宽度；否则最后一列（金额/占比）会被拉得很宽
        header.setSectionResizeMode(stretch_column, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(False)
        return table

    def _set_cell(self, table: QTableWidget, row: int, column: int, text: str,
                  *, align_right: bool = False, tooltip: str = "") -> None:
        item = QTableWidgetItem(text)
        if align_right:
            item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if tooltip:
            item.setToolTip(tooltip)
        table.setItem(row, column, item)

    def _build_tabs(self) -> QTabWidget:
        tabs = QTabWidget()
        tabs.addTab(self._build_stage_table(), f"按阶段（{len(self.report.get('by_stage') or [])}）")
        entries = self.report.get("entries") or []
        tabs.addTab(self._build_entry_table(entries), f"逐次调用（{len(entries)}）")
        tabs.addTab(self._build_report_view(), "报表原文")
        self.tabs = tabs
        return tabs

    def _build_stage_table(self) -> QTableWidget:
        headers = ["阶段", "调用次数", "输入未命中", "输入命中", "输出", "金额(元)", "占比"]
        table = self._make_table(headers, stretch_column=0)
        groups = self.report.get("by_stage") or []
        total = float(self.report.get("amount") or 0.0)
        table.setRowCount(len(groups))
        for row, group in enumerate(groups):
            tokens = group.get("tokens") or {}
            amount = float(group.get("amount") or 0.0)
            share = (amount / total * 100) if total else 0.0
            raw_stage = str(group.get("stage") or "")
            label = stage_label(raw_stage)
            self._set_cell(table, row, 0, label,
                           tooltip=raw_stage if label != raw_stage else "")
            self._set_cell(table, row, 1, str(int(group.get("calls") or 0)), align_right=True)
            self._set_cell(table, row, 2, _tokens(tokens.get("input_cache_miss")), align_right=True)
            self._set_cell(table, row, 3, _tokens(tokens.get("input_cache_hit")), align_right=True)
            self._set_cell(table, row, 4, _tokens(tokens.get("output")), align_right=True)
            self._set_cell(table, row, 5, _money(amount), align_right=True)
            self._set_cell(table, row, 6, _share(share), align_right=True)
        if not groups:
            self._set_empty(table, len(headers), "没有 LLM 调用记录")
        return table

    def _build_entry_table(self, entries: List[Dict[str, Any]]) -> QTableWidget:
        headers = ["#", "时间", "阶段", "模型", "时段",
                   "输入未命中", "输入命中", "输出", "金额(元)"]
        table = self._make_table(headers, stretch_column=2)
        table.setRowCount(len(entries))
        for row, entry in enumerate(entries, start=1):
            entry = entry if isinstance(entry, dict) else {}
            tokens = entry.get("tokens") if isinstance(entry.get("tokens"), dict) else {}
            raw_stage = str(entry.get("stage") or "")
            label = stage_label(raw_stage)
            at = str(entry.get("at") or "")
            self._set_cell(table, row - 1, 0, str(row), align_right=True)
            self._set_cell(table, row - 1, 1, _time_text(at), tooltip=at)
            self._set_cell(table, row - 1, 2, label,
                           tooltip=raw_stage if label != raw_stage else "")
            self._set_cell(table, row - 1, 3, str(entry.get("model") or "-"))
            self._set_cell(table, row - 1, 4,
                           TIER_LABELS.get(str(entry.get("tier") or ""), str(entry.get("tier") or "-")))
            self._set_cell(table, row - 1, 5, _tokens(tokens.get("input_cache_miss")),
                           align_right=True)
            self._set_cell(table, row - 1, 6, _tokens(tokens.get("input_cache_hit")),
                           align_right=True)
            self._set_cell(table, row - 1, 7, _tokens(tokens.get("output")), align_right=True)
            self._set_cell(table, row - 1, 8, _money(entry.get("amount"), digits=6),
                           align_right=True)
        if not entries:
            self._set_empty(table, len(headers), "没有逐次调用记录")
        return table

    def _set_empty(self, table: QTableWidget, columns: int, text: str) -> None:
        table.setRowCount(1)
        table.setSpan(0, 0, 1, columns)
        item = QTableWidgetItem(text)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setItem(0, 0, item)

    def _build_report_view(self) -> QPlainTextEdit:
        view = QPlainTextEdit()
        view.setReadOnly(True)
        text = str(self.report.get("report_text") or "").strip()
        view.setPlainText(text or "该结果没有保存费用报表。")
        return view

    # ------------------------------------------------------------ 底部 ----

    def _build_notes(self) -> QLabel:
        notes = [str(note) for note in (self.report.get("notes") or []) if note]
        ledger_path = str(self.report.get("ledger_path") or "")
        if ledger_path:
            notes.append(f"台账：{ledger_path}")
        label = QLabel("\n".join(notes))
        label.setWordWrap(True)
        label.setStyleSheet("color: #666; padding: 2px 4px;")
        label.setVisible(bool(notes))
        self.notes_label = label
        return label

    def _build_buttons(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.btn_copy = QPushButton("复制明细")
        self.btn_copy.clicked.connect(self._copy_details)
        row.addWidget(self.btn_copy)
        row.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        row.addWidget(buttons)
        return row

    # ------------------------------------------------------------ 复制 ----

    def as_text(self) -> str:
        """把总览、按阶段、逐次调用拼成制表符分隔的纯文本（便于贴到表格/聊天）。"""
        report = self.report
        lines = [
            f"视频：{report.get('video') or ''}",
            f"总费用：{_money(report.get('amount'))} {report.get('currency') or 'CNY'}",
            f"调用次数：{int(report.get('calls') or 0)}",
            f"缓存命中率：{float(report.get('cache_hit_rate') or 0.0) * 100:.1f}%",
            f"耗时：{_duration(report.get('seconds') or 0)}",
            "",
            "\t".join(["阶段", "调用次数", "输入未命中", "输入命中", "输出", "金额(元)", "占比"]),
        ]
        total = float(report.get("amount") or 0.0)
        for group in report.get("by_stage") or []:
            tokens = group.get("tokens") or {}
            amount = float(group.get("amount") or 0.0)
            share = (amount / total * 100) if total else 0.0
            lines.append("\t".join([
                stage_label(str(group.get("stage") or "")),
                str(int(group.get("calls") or 0)),
                _tokens(tokens.get("input_cache_miss")),
                _tokens(tokens.get("input_cache_hit")),
                _tokens(tokens.get("output")),
                _money(amount),
                _share(share),
            ]))
        entries = report.get("entries") or []
        if entries:
            lines.extend(["", "\t".join(
                ["#", "时间", "阶段", "模型", "时段", "输入未命中", "输入命中", "输出", "金额(元)"])])
            for index, entry in enumerate(entries, start=1):
                entry = entry if isinstance(entry, dict) else {}
                tokens = entry.get("tokens") if isinstance(entry.get("tokens"), dict) else {}
                lines.append("\t".join([
                    str(index),
                    _time_text(entry.get("at")),
                    stage_label(str(entry.get("stage") or "")),
                    str(entry.get("model") or ""),
                    TIER_LABELS.get(str(entry.get("tier") or ""), str(entry.get("tier") or "")),
                    _tokens(tokens.get("input_cache_miss")),
                    _tokens(tokens.get("input_cache_hit")),
                    _tokens(tokens.get("output")),
                    _money(entry.get("amount"), digits=6),
                ]))
        return "\n".join(lines)

    def _copy_details(self) -> None:
        QGuiApplication.clipboard().setText(self.as_text())
        self.btn_copy.setText("已复制")
        QTimer.singleShot(1500, lambda: self.btn_copy.setText("复制明细"))
