"""桌面快捷方式（Windows）。

安装成功后自动建一个 `VideoLingo.lnk`，指向项目里的 `run_native.bat`；
失败只提示、不影响安装。也可单独运行：`python -m app.shortcut`。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _powershell_desktop() -> Path | None:
    """用 .NET 取真实桌面路径（能正确处理 OneDrive 重定向与中文「桌面」）。"""
    if sys.platform != "win32":
        return None
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[Environment]::GetFolderPath('Desktop')"],
            capture_output=True, text=True, timeout=15,
        )
        text = (result.stdout or "").strip()
        if text and Path(text).is_dir():
            return Path(text)
    except Exception:
        pass
    return None


def desktop_dir() -> Path | None:
    found = _powershell_desktop()
    if found is not None:
        return found
    profile = Path(os.environ.get("USERPROFILE") or Path.home())
    for candidate in (profile / "Desktop", profile / "OneDrive" / "Desktop",
                      profile / "桌面", profile / "OneDrive" / "桌面"):
        if candidate.is_dir():
            return candidate
    return None


def shortcut_path() -> Path | None:
    directory = desktop_dir()
    return directory / "VideoLingo.lnk" if directory is not None else None


def create_shortcut(force: bool = False) -> Path:
    """创建桌面快捷方式并返回路径；失败抛异常（调用方决定是否忽略）。"""
    if sys.platform != "win32":
        raise RuntimeError("桌面快捷方式目前只支持 Windows")
    link = shortcut_path()
    if link is None:
        raise RuntimeError("找不到桌面目录（Desktop）")
    target = project_root() / "run_native.bat"
    if not target.is_file():
        raise RuntimeError(f"启动脚本不存在：{target}")
    if link.exists() and not force:
        return link

    script = (
        f'$s = (New-Object -ComObject WScript.Shell).CreateShortcut("{link}");'
        f'$s.TargetPath = "{target}";'
        f'$s.WorkingDirectory = "{project_root()}";'
        f'$s.Description = "VideoLingo 视频翻译";'
        f'$s.Save()'
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        check=True, capture_output=True,
    )
    if not link.is_file():
        raise RuntimeError(f"快捷方式没有创建成功：{link}")
    return link


def main() -> int:
    try:
        path = create_shortcut()
    except Exception as error:  # noqa: BLE001
        print(f"❌ 创建快捷方式失败：{error}")
        return 1
    print(f"✅ 桌面快捷方式：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
