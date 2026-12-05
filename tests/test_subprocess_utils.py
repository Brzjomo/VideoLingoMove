"""子进程隐藏：统一入口在 Windows 上带 CREATE_NO_WINDOW，普通运行结果不变。"""

import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import subprocess_utils as utils  # noqa: E402


class TestHiddenSubprocess(unittest.TestCase):
    def test_run_hidden_matches_subprocess(self):
        proc = utils.run_hidden(
            [sys.executable, "-c", "print('hello')"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("hello", proc.stdout)

    def test_popen_hidden_matches_subprocess(self):
        proc = utils.popen_hidden(
            [sys.executable, "-c", "print('hi')"],
            stdout=subprocess.PIPE, text=True)
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("hi", out)

    @unittest.skipUnless(sys.platform == "win32", "Windows 专属：CREATE_NO_WINDOW")
    def test_run_hidden_sets_no_window_flag(self):
        with mock.patch.object(utils.subprocess, "run", return_value="ok") as fake:
            self.assertEqual(utils.run_hidden(["ffmpeg", "-version"]), "ok")
        kwargs = fake.call_args.kwargs
        self.assertTrue(kwargs["creationflags"] & utils.CREATE_NO_WINDOW)
        self.assertIn("startupinfo", kwargs)

    @unittest.skipUnless(sys.platform == "win32", "Windows 专属：CREATE_NO_WINDOW")
    def test_popen_hidden_sets_no_window_flag(self):
        with mock.patch.object(utils.subprocess, "Popen", return_value="proc") as fake:
            self.assertEqual(utils.popen_hidden(["ffmpeg"]), "proc")
        kwargs = fake.call_args.kwargs
        self.assertTrue(kwargs["creationflags"] & utils.CREATE_NO_WINDOW)
        self.assertIn("startupinfo", kwargs)

    @unittest.skipUnless(sys.platform == "win32", "Windows 专属")
    def test_caller_creation_flags_win(self):
        with mock.patch.object(utils.subprocess, "run", return_value="ok") as fake:
            utils.run_hidden(["x"], creationflags=0x10)
        self.assertEqual(fake.call_args.kwargs["creationflags"], 0x10)

    def test_non_windows_is_passthrough(self):
        with mock.patch.object(utils.sys, "platform", "linux"), \
                mock.patch.object(utils.subprocess, "run", return_value="ok") as fake:
            self.assertEqual(utils.run_hidden(["x"], timeout=5), "ok")
        kwargs = fake.call_args.kwargs
        self.assertNotIn("creationflags", kwargs)
        self.assertNotIn("startupinfo", kwargs)

    @unittest.skipUnless(sys.platform == "win32", "Windows 专属")
    def test_install_default_covers_third_party_and_keeps_explicit_flags(self):
        import subprocess as sp

        original = sp.Popen.__init__
        captured = {}

        def fake_init(self, *args, **kwargs):
            captured.update(kwargs)

        try:
            with mock.patch.object(sp.Popen, "__init__", fake_init):
                self.assertTrue(utils.install_no_console_default())
                self.assertFalse(utils.install_no_console_default(), "只能安装一次")
                sp.Popen(["ffmpeg", "-version"])
                self.assertTrue(captured["creationflags"] & utils.CREATE_NO_WINDOW)
                self.assertIn("startupinfo", captured)

                captured.clear()
                sp.Popen(["installer"], creationflags=0x00000010)
                self.assertEqual(captured["creationflags"], 0x10,
                                 "显式 creationflags 不能被覆盖")
        finally:
            sp.Popen.__init__ = original
            utils._default_installed = False

    @unittest.skipUnless(sys.platform == "win32", "Windows 专属")
    def test_install_default_is_idempotent_across_helpers(self):
        import subprocess as sp

        original = sp.Popen.__init__
        try:
            self.assertTrue(utils.install_no_console_default())
            # 装了默认值之后，显式 helper 仍然正常工作（不重复包一层）
            proc = utils.run_hidden([sys.executable, "-c", "print('ok')"],
                                    capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0)
        finally:
            sp.Popen.__init__ = original
            utils._default_installed = False


if __name__ == "__main__":
    unittest.main()
