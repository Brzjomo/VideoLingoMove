"""Qt 窗口冒烟（独立进程运行，不参与 unittest 收集）。

为什么要独立进程：Windows 上 PySide6 6.12 在 unittest 进程退出阶段会以
0xC0000409 随机 abort（与代码无关）；真实 app.exec() 循环退出 5/5 稳定。
把 Qt 构造放在脚本里、由 tests/test_qt_ui.py 以子进程调用，既保留冒烟覆盖，
又不让偶发 abort 把整套测试搞红。每步打印 `OK <name>` 并 flush。
"""

from __future__ import annotations

import sys
import tempfile
import time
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
        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "queue.json")
            try:
                window = MainWindow()
                assert window.table.rowCount() == 0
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
            finally:
                queue_mod.QUEUE_PATH = old_path

    def models_case():
        from app.models_dialog import ModelsDialog

        dialog = ModelsDialog()
        assert dialog.table.rowCount() >= 7
        dialog.table.selectRow(0)
        dialog._on_download_progress(1.5e9, 3e9, "model.bin", 10e6)
        assert dialog.progress.value() == 500, dialog.progress.value()
        assert "MB/s" in dialog.download_label.text()
        from unittest import mock

        with mock.patch("app.models_dialog.os.startfile") as start:
            dialog.open_selected_dir()
        assert start.call_count == 1, "打开目录不能静默返回"
        dialog.close()

    def settings_case():
        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        assert hasattr(dialog, "offline_dir")
        assert dialog.backend.currentData() in ("auto", "qwen", "whisper")
        assert hasattr(dialog, "copy_subtitle") and hasattr(dialog, "copy_which")
        assert hasattr(dialog, "utterance_mode")
        assert hasattr(dialog, "dubbing")
        dialog.copy_subtitle.setChecked(False)
        assert not dialog.copy_which.isEnabled()
        dialog.copy_subtitle.setChecked(True)
        assert dialog.copy_which.isEnabled()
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

    def queue_case():
        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                (videos / "a.mp4").write_bytes(b"x")
                (videos / "b.mkv").write_bytes(b"x")
                window.add_paths([str(videos)])
                assert window.table.rowCount() == 2, window.table.rowCount()
                # 多选删除：选中两行后点「删除选中」应一次删掉全部
                from PySide6.QtCore import QItemSelectionModel

                selection = window.table.selectionModel()
                model = window.table.model()
                flags = (QItemSelectionModel.SelectionFlag.Select
                         | QItemSelectionModel.SelectionFlag.Rows)
                selection.select(model.index(0, 0), flags)
                selection.select(model.index(1, 0), flags)
                assert len(selection.selectedRows()) == 2, len(selection.selectedRows())
                window.remove_selected()
                assert window.table.rowCount() == 0, window.table.rowCount()
                # 重新加回，继续原有的单行删除流程
                window.add_paths([str(videos)])
                assert window.table.rowCount() == 2, window.table.rowCount()
                window.table.selectRow(0)
                window.remove_selected()
                assert window.table.rowCount() == 1
                window.items[0].status = queue_mod.FAILED
                window.items[0].error = "boom"
                window.retry_failed()
                assert window.items[0].status == queue_mod.PENDING
                # 真正跑一次队列（engine 打桩），防止 QueueWorker 里的 import 回归
                from unittest import mock
                from app import engine

                fake = engine.TaskResult(source="b.mkv", video="b.mkv", ok=True,
                                         seconds=1.0, amount=0.0)
                with mock.patch("app.engine.run_task", return_value=fake):
                    window.start_queue()
                    deadline = time.time() + 3
                    while time.time() < deadline and window.worker is not None \
                            and window.worker.isRunning():
                        app.processEvents()
                        time.sleep(0.01)
                    app.processEvents()
                assert window.items[0].status == queue_mod.DONE, window.items[0].status
                window.persist_queue()
                second = MainWindow()
                assert second.table.rowCount() == 1, second.table.rowCount()
                second.close()

                # 清空列表：连“已添加但没处理”的任务一起清掉；取消时不动队列
                from PySide6.QtWidgets import QMessageBox

                assert hasattr(window, "btn_clear_all"), "缺少「清空列表」按钮"
                window.add_paths([str(videos)])  # b.mkv 已在队列，这里会补回 a.mp4
                assert window.table.rowCount() == 2, window.table.rowCount()
                with mock.patch("app.main.QMessageBox.question",
                                return_value=QMessageBox.StandardButton.No):
                    window.clear_all()
                assert window.table.rowCount() == 2, "点「否」不应清空"
                with mock.patch("app.main.QMessageBox.question",
                                return_value=QMessageBox.StandardButton.Yes):
                    window.clear_all()
                assert window.table.rowCount() == 0, window.table.rowCount()
                assert window.items == []
                assert queue_mod.load_queue() == [], "清空后队列文件也应为空"
                window.clear_all()  # 空队列再点一次：只提示，不弹窗/不报错
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    ok &= _check("window", window_case)
    ok &= _check("queue", queue_case)
    ok &= _check("models", models_case)
    ok &= _check("settings", settings_case)
    ok &= _check("single-instance", lock_case)
    print("DONE", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
