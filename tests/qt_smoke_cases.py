"""Qt 窗口冒烟（独立进程运行，不参与 unittest 收集）。

为什么要独立进程：Windows 上 PySide6 6.12 在 unittest 进程退出阶段会以
0xC0000409 随机 abort（与代码无关）；真实 app.exec() 循环退出 5/5 稳定。
把 Qt 构造放在脚本里、由 tests/test_qt_ui.py 以子进程调用，既保留冒烟覆盖，
又不让偶发 abort 把整套测试搞红。每步打印 `OK <name>` 并 flush。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _check(name, func) -> bool:
    try:
        func()
    except Exception as error:  # noqa: BLE001 - 冒烟要把失败打印出来
        print(f"FAIL {name}: {type(error).__name__}: {error}", flush=True)
        return False
    print(f"OK {name}", flush=True)
    return True


def main() -> int:
    from PySide6.QtCore import QLockFile
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    ok = True

    def window_case():
        from app.main import MainWindow

        window = MainWindow()
        assert window.table.rowCount() == 0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "one.mp4").write_bytes(b"x")
            nested = root / "episodes"
            nested.mkdir()
            (nested / "02.mkv").write_bytes(b"x")
            (nested / "01.mp4").write_bytes(b"x")
            (nested / "readme.txt").write_text("x", encoding="utf-8")
            window.add_paths([str(root)])
            assert window.table.rowCount() == 3, window.table.rowCount()
            window.add_paths([str(root / "one.mp4")])
            assert window.table.rowCount() == 3, "重复路径不应新增行"
        window.close()

    def models_case():
        from app.models_dialog import ModelsDialog

        dialog = ModelsDialog()
        assert dialog.table.rowCount() == 3
        dialog.close()

    def settings_case():
        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        assert hasattr(dialog, "offline_dir")
        assert dialog.backend.currentData() in ("auto", "qwen", "whisper")
        dialog.close()

    def lock_case():
        import gc

        directory = tempfile.mkdtemp()
        path = str(Path(directory) / "instance.lock")
        first = QLockFile(path)
        assert first.tryLock(0)
        second = QLockFile(path)
        assert not second.tryLock(0)
        first.unlock()
        assert second.tryLock(0)
        second.unlock()
        del first, second
        gc.collect()

    ok &= _check("window", window_case)
    ok &= _check("models", models_case)
    ok &= _check("settings", settings_case)
    ok &= _check("single-instance", lock_case)
    print("DONE", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
