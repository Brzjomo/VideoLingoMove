"""设置对话框：离线模型目录、体检/修复入口、保存键值（离屏，不真的装东西）。"""

import importlib.util
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAS_QT = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(HAS_QT, "PySide6 未安装")
class TestSettingsDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_constructs_with_offline_field(self):
        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        self.assertTrue(hasattr(dialog, "offline_dir"))
        self.assertIn(dialog.backend.currentData(), ("auto", "qwen", "whisper"))
        dialog.close()

    def test_launch_tool_builds_installer_command(self):
        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        with mock.patch("app.settings.subprocess.Popen") as popen:
            dialog._launch_tool(["--check", "--smoke"])
        command = popen.call_args.args[0]
        self.assertIn("installer.py", " ".join(command))
        self.assertIn("--check", command)
        self.assertIn("--smoke", command)
        dialog.close()

    def test_repair_confirms_then_runs(self):
        from PySide6.QtWidgets import QMessageBox

        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        with mock.patch("app.settings.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(dialog, "_launch_tool") as launch:
            dialog._repair()
        launch.assert_called_once_with(["--force", "--no-launch", "--no-shortcut"])
        dialog.close()

    def test_save_writes_offline_dir(self):
        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        dialog.offline_dir.setText(r"D:\models")
        with mock.patch("app.settings.update_key") as update:
            dialog._save()
        keys = {call.args[0]: call.args[1] for call in update.call_args_list}
        self.assertEqual(keys["asr.offline_dir"], r"D:\models")
        self.assertTrue(all(call.kwargs.get("add_missing") for call in update.call_args_list))
        dialog.close()


if __name__ == "__main__":
    unittest.main()
