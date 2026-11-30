"""桌面快捷方式（纯逻辑，不需要 Qt）。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import shortcut  # noqa: E402


class TestShortcut(unittest.TestCase):
    def test_desktop_and_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(shortcut, "desktop_dir", return_value=Path(tmp)):
                self.assertEqual(shortcut.shortcut_path(), Path(tmp) / "VideoLingo.lnk")

    @unittest.skipUnless(sys.platform == "win32", "仅 Windows")
    def test_creates_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "VideoLingo.lnk"

            def fake_run(args, **kwargs):
                link.write_bytes(b"lnk")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(shortcut, "desktop_dir", return_value=Path(tmp)), \
                    mock.patch.object(shortcut.subprocess, "run", side_effect=fake_run) as run:
                self.assertEqual(shortcut.create_shortcut(), link)
            command = " ".join(run.call_args.args[0])
            self.assertIn("run_native.bat", command)
            self.assertIn("VideoLingo.lnk", command)

    @unittest.skipUnless(sys.platform == "win32", "仅 Windows")
    def test_existing_link_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "VideoLingo.lnk"
            link.write_bytes(b"old")
            with mock.patch.object(shortcut, "desktop_dir", return_value=Path(tmp)), \
                    mock.patch.object(shortcut.subprocess, "run") as run:
                self.assertEqual(shortcut.create_shortcut(), link)
            run.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "仅 Windows")
    def test_missing_launcher_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(shortcut, "desktop_dir", return_value=Path(tmp)), \
                    mock.patch.object(shortcut, "project_root", return_value=Path(tmp)):
                with self.assertRaises(RuntimeError):
                    shortcut.create_shortcut()


if __name__ == "__main__":
    unittest.main()
