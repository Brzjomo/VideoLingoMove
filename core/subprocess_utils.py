"""不弹控制台窗口地启动子进程（Windows）。

为什么需要
----------
PySide6 的 GUI 进程没有自己的控制台。Windows 上从这种进程启动 `ffmpeg` /
`ffprobe` / 独立 Python worker 这类**控制台程序**时，系统会给每个子进程新开
一个黑色控制台窗口。配音阶段每段音频都要跑好几次 ffmpeg（裁静音、测响度、
变速、混流），于是会接连闪出大量窗口（用户实测在“配音对齐”阶段最明显）。

`CREATE_NO_WINDOW` + `STARTUPINFO(SW_HIDE)` 让子进程完全在后台运行；输出仍可
通过 `capture_output` / 管道拿到，和普通 `subprocess` 没有区别。

非 Windows 平台不做任何事，直接透传给 `subprocess`。
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

#: Windows 的 CREATE_NO_WINDOW 标志：不为子进程创建控制台窗口
CREATE_NO_WINDOW = 0x08000000

_default_installed = False


def _startupinfo():
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return startupinfo


def _hidden_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    return {
        "creationflags": CREATE_NO_WINDOW,
        "startupinfo": _startupinfo(),
    }


def _merged(kwargs: dict[str, Any]) -> dict[str, Any]:
    # 调用方显式传了 creationflags / startupinfo 时以调用方为准
    # （例如安装器要刻意弹一个新控制台）。
    return {**_hidden_kwargs(), **kwargs}


def run_hidden(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """`subprocess.run()` 的替身：Windows 下不弹控制台窗口。"""
    return subprocess.run(cmd, **_merged(kwargs))


def popen_hidden(cmd: Any, **kwargs: Any) -> subprocess.Popen:
    """`subprocess.Popen()` 的替身：Windows 下不弹控制台窗口。"""
    return subprocess.Popen(cmd, **_merged(kwargs))


def install_no_console_default() -> bool:
    """给 `subprocess.Popen` 装一个进程级默认值（仅 Windows，装一次）。

    第三方库（`whisperx.audio` 的 ffmpeg 解码、`pydub` 的 ffprobe/ffmpeg）
    会自己启动子进程，改不到它们的代码；在 GUI 入口统一兜底：

    * 未显式指定 `creationflags` 的子进程一律 `CREATE_NO_WINDOW`；
    * 显式指定者保持原样（设置页「体检环境 / 修复」要刻意弹出控制台）。

    返回是否本次真正安装（重复调用/非 Windows 返回 False）。
    """
    global _default_installed
    if _default_installed or sys.platform != "win32":
        return False
    original_init = subprocess.Popen.__init__

    def _init(self, *args, **kwargs):
        if not kwargs.get("creationflags"):
            kwargs["creationflags"] = CREATE_NO_WINDOW
            kwargs.setdefault("startupinfo", _startupinfo())
        original_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _init
    _default_installed = True
    return True
