"""把拖入的路径展开成待处理视频列表。

规则：
* 文件：按 `allowed_video_formats + allowed_audio_formats` 过滤；
  `.ts`/`.m2ts`/`.mts` 额外按 MPEG-TS 同步字节校验，避免把 TypeScript 源码
  当成视频（见 `core.step1_input.looks_like_mpegts`）；
* 目录：递归查找，按**自然顺序**（1、2、3…10，而不是 1、10、11…2）排序；
  跳过 `output/`、`results/`、`_model_cache/` 等产物目录；
* 同一目录下多选/拖入的多个文件也按自然顺序排；跨目录时保持传入顺序；
* 去重：按解析后的绝对路径（大小写不敏感，Windows）；
* 跳过流程自己生成的文件（`output_sub.mp4` 等），避免把成品当输入；
* 跳过 macOS 复制带出的 `._*` AppleDouble 元数据与 `__MACOSX/` 目录；
* 可选（`subtitle.skip_if_source_has_subtitle=true`）：同目录下已有同名 `.srt`
  的视频直接跳过、不入队。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List

from core.config_utils import load_key_or
from core.step1_input import MPEGTS_SUFFIXES, looks_like_mpegts

#: 路径里的数字块；用于让 "2" 排在 "10" 前面（按字符比较会排反）
_DIGITS = re.compile(r"(\d+)")

#: 「已有字幕」的判定后缀。Windows 下大小写不敏感，Linux 下补一个大写变体。
SUBTITLE_SUFFIXES = (".srt", ".SRT")


def natural_sort_key(value: object) -> tuple:
    """把路径切成文本/数字块做排序键。

    数字块按数值比较，所以 `1, 2, 10` 不会被排成 `1, 10, 2`；
    文本块（含盘符、目录、扩展名）按大小写不敏感比较。
    """
    parts = _DIGITS.split(str(value).casefold())
    return tuple(int(part) if part.isdigit() else part for part in parts)


def _sorted_paths(paths: Iterable[Path]) -> List[Path]:
    """按自然顺序排序；同值时用原始路径兜底，保证结果稳定。"""
    return sorted(paths, key=lambda item: (natural_sort_key(item),
                                           str(item).casefold()))


def _natural_when_same_folder(files: List[Path]) -> List[Path]:
    """同一目录下的多个文件按名称自然排序；跨目录保持传入顺序。"""
    if len(files) < 2:
        return files
    try:
        parents = {str(item.parent.resolve()).casefold() for item in files}
    except OSError:
        return files
    if len(parents) != 1:
        return files
    return _sorted_paths(files)

#: 流程产物，永远不算待处理输入
GENERATED_NAMES = {"output_sub.mp4", "output_dub.mp4"}
#: macOS 的 AppleDouble 元数据文件：`._foo.mp4` 不是视频，只是资源分支/属性。
APPLE_DOUBLE_PREFIX = "._"
#: 递归时跳过的目录（产物/缓存/环境）
SKIP_DIRS = {"output", "results", ".venv", "_model_cache", "_downloads",
             "ffmpeg", ".git", "logs", "__macosx", "node_modules"}


def is_ignored_name(name: str) -> bool:
    """macOS 元数据/系统文件不是可处理媒体（`._x.mp4`、`.DS_Store` 等）。"""
    lowered = str(name).casefold()
    return lowered.startswith(APPLE_DOUBLE_PREFIX) or lowered in {
        ".ds_store", "thumbs.db", "desktop.ini"}


def is_ignored_path(path: str | Path) -> bool:
    """路径本身或任一目录段是 macOS 元数据/资源目录时忽略。"""
    item = Path(path)
    if is_ignored_name(item.name):
        return True
    return any(part.casefold() == "__macosx" for part in item.parts)


def media_extensions() -> set:
    videos = load_key_or("allowed_video_formats", []) or []
    audios = load_key_or("allowed_audio_formats", []) or []
    return {
        f".{str(ext).lower().lstrip('.')}"
        for ext in list(videos) + list(audios)
        if str(ext).strip()
    }


def _glob_patterns(exts: Iterable) -> List[str]:
    """把 config 里的扩展名（`mp4` / `.MP4`）规范成 `*.mp4`，去重保序。"""
    patterns: List[str] = []
    for ext in exts or []:
        name = str(ext).strip().lower().lstrip(".")
        if name and f"*.{name}" not in patterns:
            patterns.append(f"*.{name}")
    return patterns


def dialog_filter(video_only: bool = False) -> str:
    """给 QFileDialog 用的过滤器字符串，由 config 的格式白名单生成。

    以前 `app/main.py` 与 `app/redub_dialog.py` 各自硬编码了一份后缀列表，
    和在 config 里加格式这件事脱节：config 认 `.ts`，对话框却选不出来。
    统一走这里，以后加格式只改 config。
    """
    videos = _glob_patterns(load_key_or("allowed_video_formats", []) or [])
    label, patterns = "视频", videos
    if not video_only:
        audios = _glob_patterns(load_key_or("allowed_audio_formats", []) or [])
        label, patterns = "媒体文件", videos + audios
    if not patterns:
        return "所有文件 (*.*)"
    return f"{label} ({' '.join(patterns)});;所有文件 (*.*)"


def is_media_file(path: Path, extensions: set | None = None) -> bool:
    extensions = extensions or media_extensions()
    path = Path(path)
    if not path.is_file():
        return False
    if path.name.lower() in GENERATED_NAMES:
        return False
    if is_ignored_path(path):
        return False
    suffix = path.suffix.lower()
    # `.ts` 也是 TypeScript 源码的后缀：按内容判定，而不是只看 config 白名单
    # （旧 config.yaml 里没有 ts，升级后不该还得手改配置才能用）
    if suffix in MPEGTS_SUFFIXES:
        return looks_like_mpegts(path)
    return suffix in extensions


def has_same_name_subtitle(path: str | Path,
                           suffixes: Iterable[str] = SUBTITLE_SUFFIXES) -> bool:
    """同目录下是否已有与媒体同名的字幕（默认 `<名>.srt`）。

    只认**完全同名**的 stem：`a.mp4` 认 `a.srt`，不认 `a.zh.srt` 或 `a.en.srt`
    （那些是语言变体，不能说明这条视频已经处理过）。
    """
    path = Path(path)
    stem = path.stem
    for suffix in suffixes:
        try:
            if path.with_name(stem + suffix).is_file():
                return True
        except OSError:
            continue
    return False


def expand_paths(
    paths: Iterable[str | Path],
    extensions: set | None = None,
    *,
    skip_with_subtitle: bool = False,
    skipped: List[Path] | None = None,
) -> List[Path]:
    """展开文件/目录为去重后的媒体文件列表。

    目录内按自然顺序（1、2、3…10）展开；同一目录下多选的多个文件同样按
    自然顺序排，跨目录时保持传入顺序。

    `skip_with_subtitle=True` 时，同目录下已有同名 `.srt` 的媒体被跳过；
    传入 `skipped` 列表可拿到被跳过的路径（用于在界面上提示数量）。
    """
    extensions = extensions or media_extensions()
    seen: set = set()
    skipped_seen: set = set()
    result: List[Path] = []
    expanded_directory = False

    def _key(path: Path) -> str:
        try:
            return str(path.resolve()).lower()
        except OSError:
            return str(path).lower()

    def add(path: Path) -> None:
        key = _key(path)
        if key in seen:
            return
        seen.add(key)
        result.append(path)

    def skip(path: Path) -> None:
        key = _key(path)
        if key in skipped_seen:
            return
        skipped_seen.add(key)
        if skipped is not None:
            skipped.append(path)

    def accept(path: Path) -> None:
        if skip_with_subtitle and has_same_name_subtitle(path):
            skip(path)
            return
        add(path)

    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            expanded_directory = True
            # 自然排序：1、2、3…10，而不是字符顺序 1、10、11…2
            for item in _sorted_paths(path.rglob("*")):
                if not item.is_file():
                    continue
                if any(part.lower() in SKIP_DIRS for part in item.parts):
                    continue
                if is_media_file(item, extensions):
                    accept(item)
        elif is_media_file(path, extensions):
            accept(path)
    if not expanded_directory:
        result = _natural_when_same_folder(result)
    return result
