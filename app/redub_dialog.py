"""重新配音确认框：自动使用结果目录里的字幕，按当前设置重跑配音。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from core.config_utils import load_key_or


def _fmt(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    hours = int(seconds // 3600)
    minutes = int(seconds % 3600 // 60)
    return f"{hours:02d}:{minutes:02d}:{seconds % 60:05.2f}"


class ReDubDialog(QDialog):
    def __init__(self, parent, source: Optional[Path], result_dir: Path,
                 candidate: Dict[str, Any]):
        super().__init__(parent)
        self.setWindowTitle("重新配音")
        self.setMinimumWidth(620)
        self.result_dir = Path(result_dir)
        self.candidate = dict(candidate)
        self.subtitle_path: Optional[Path] = Path(candidate["path"])
        self.video_path: Optional[Path] = (
            Path(source) if source and Path(source).is_file() else None)

        layout = QVBoxLayout(self)
        hint = QLabel("默认使用 details/trans.srt（纯译文）重新合成配音：不会重新转录或翻译。"
                      "文本与音色相同的句子会跳过 TTS。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = QFormLayout()
        video_row = QHBoxLayout()
        self.video_edit = QLineEdit(str(self.video_path or ""))
        self.video_edit.setPlaceholderText("选择原视频（或结果目录里的成片）")
        video_browse = QPushButton("浏览…")
        video_browse.clicked.connect(self._browse_video)
        video_row.addWidget(self.video_edit, 1)
        video_row.addWidget(video_browse)
        form.addRow("视频", video_row)

        try:
            subtitle_text = str(self.subtitle_path.relative_to(self.result_dir))
        except ValueError:
            subtitle_text = str(self.subtitle_path)
        form.addRow("字幕", QLabel(subtitle_text))
        layout.addLayout(form)

        self.preview = QLabel("")
        self.preview.setWordWrap(True)
        layout.addWidget(self.preview)

        track_mode = str(load_key_or("dubbing.track_mode", "auto") or "auto").lower()
        replace_track = load_key_or("dubbing.replace_track", 2)
        track_text = (f"替换第 {replace_track} 音轨" if track_mode == "replace"
                      else "从第 2 轨起找空位追加（auto）")
        overwrite = bool(load_key_or("dubbing.overwrite_source", False))
        inside_results = False
        if self.video_path is not None:
            try:
                inside_results = self.result_dir.resolve() in self.video_path.resolve().parents
            except OSError:
                inside_results = False
        target_text = ("输入视频在结果目录内：只输出新成片"
                       if inside_results else
                       ("直接写入原视频" if overwrite else "生成新成片并更新结果目录"))
        self._track_text = track_text
        self._overwrite_setting = overwrite
        settings = QLabel(
            f"音轨：{track_text}（当前设置）\n"
            f"原视频：{target_text}"
        )
        settings.setWordWrap(True)
        self.settings_label = settings
        layout.addWidget(settings)

        warning = QLabel("结果目录会原地更新；旧成片保留为 <视频名>.prev.mp4。")
        warning.setWordWrap(True)
        warning.setStyleSheet("color: #666;")
        layout.addWidget(warning)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始重新配音")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._buttons = buttons
        layout.addWidget(buttons)

        self.video_edit.textChanged.connect(self._refresh)
        self._refresh()

    def _browse_video(self) -> None:
        from app.ingest import dialog_filter

        path, _ = QFileDialog.getOpenFileName(
            self, "选择视频", str(self.result_dir), dialog_filter(video_only=True))
        if path:
            self.video_edit.setText(path)

    def _refresh(self) -> None:
        from core.dubbing import timeline

        video_text = self.video_edit.text().strip()
        video = Path(video_text) if video_text else None
        inside_results = False
        if video is not None and video.is_file():
            try:
                inside_results = self.result_dir.resolve() in video.resolve().parents
            except OSError:
                inside_results = False
        target_text = ("输入视频在结果目录内：只输出新成片" if inside_results else
                       ("直接写入原视频" if self._overwrite_setting
                        else "生成新成片并更新结果目录"))
        self.settings_label.setText(
            f"音轨：{self._track_text}（当前设置）\n原视频：{target_text}")
        problems = []
        if video is None or not video.is_file():
            problems.append("视频不存在")
        try:
            rows = timeline.load_subtitle_rows(Path(self.candidate["path"]),
                                               self.candidate.get("layout"))
            first = min(float(row["start"]) for row in rows)
            last = max(float(row["end"]) for row in rows)
            self.preview.setText(
                f"已自动选择：{len(rows)} 条字幕，{_fmt(first)} → {_fmt(last)}")
            self.preview.setStyleSheet("color: #2e7d32;")
        except Exception as error:  # noqa: BLE001
            problems.append(f"字幕无法解析：{error}")
            self.preview.setText(f"字幕无法解析：{error}")
            self.preview.setStyleSheet("color: #c62828;")
        if problems and video is not None:
            self.preview.setText("；".join(problems))
            self.preview.setStyleSheet("color: #c62828;")
        self._buttons.button(QDialogButtonBox.Ok).setEnabled(not problems)

    def accept(self) -> None:
        from core.dubbing import timeline

        video_text = self.video_edit.text().strip()
        video = Path(video_text) if video_text else None
        if video is None or not video.is_file():
            QMessageBox.warning(self, "缺少视频", "请选择原视频（或结果目录里的成片）。")
            return
        try:
            timeline.load_subtitle_rows(Path(self.candidate["path"]),
                                        self.candidate.get("layout"))
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "字幕无法读取", str(error))
            return
        self.video_path = video
        self.subtitle_path = Path(self.candidate["path"])
        super().accept()
