"""原生窗口冒烟：能构建窗口、拖入路径能进队列（离屏运行，不弹窗）。

真正的处理链路依赖模型与 GPU，不在单测里跑；这里只保证：
* PySide6 可用、`app.main` 导入不炸；
* `add_paths()` 能把文件/目录展开成表格行；
* 没有媒体时给提示而不是崩溃（用 monkeypatch 顶掉 QMessageBox）。
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAS_QT = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(HAS_QT, "PySide6 未安装")
class TestNativeWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "one.mp4").write_bytes(b"x")
        nested = self.root / "episodes"
        nested.mkdir()
        (nested / "02.mkv").write_bytes(b"x")
        (nested / "01.mp4").write_bytes(b"x")
        (nested / "readme.txt").write_text("x", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_window_constructs(self):
        from app.main import MainWindow

        window = MainWindow()
        self.assertEqual(window.table.rowCount(), 0)
        window.close()

    def test_add_paths_expands_and_dedupes(self):
        from app.main import MainWindow

        window = MainWindow()
        with mock.patch("app.main.QMessageBox.information"):
            window.add_paths([str(self.root)])
            window.add_paths([str(self.root / "one.mp4")])
        # one.mp4 + episodes/01.mp4 + episodes/02.mkv，重复的不再增加
        self.assertEqual(window.table.rowCount(), 3)
        names = {window.tasks[i].name for i in range(len(window.tasks))}
        self.assertEqual(names, {"one.mp4", "01.mp4", "02.mkv"})
        window.close()

    def test_empty_selection_shows_hint(self):
        from app.main import MainWindow

        window = MainWindow()
        with mock.patch("app.main.QMessageBox.information") as info:
            window.add_paths([str(self.root / "readme.txt")])
        info.assert_called_once()
        self.assertEqual(window.table.rowCount(), 0)
        window.close()


if __name__ == "__main__":
    unittest.main()
