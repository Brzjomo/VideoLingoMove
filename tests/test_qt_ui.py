"""验证 Qt 冒烟脚本：在子进程里跑，容忍已知的退出阶段 abort。

判据：所有 `OK <name>` 都出现、没有 `FAIL`，且退出码为 0 或已知的 Windows
abort 码（0xC0000409）。真实功能/断言在 qt_smoke_cases.py 里完成。
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tests" / "qt_smoke_cases.py"
EXPECTED = ("OK window", "OK estimate-columns", "OK queue", "OK done-summary",
            "OK skipped", "OK pause-stop", "OK balance", "OK cost", "OK skip-srt",
            "OK models", "OK settings", "OK dubbing-settings", "OK colab-settings",
            "OK ui-responsiveness", "OK single-instance", "DONE")
#: 0 正常；其余是 PySide6 退出阶段已知崩溃码（0xC0000409 / 0xC0000005，有符号/无符号两种表示）
ALLOWED_CODES = {0, -1073740791, 3221226505, -1073741819, 3221225477}


class TestQtSmoke(unittest.TestCase):
    def test_ui_smoke_in_subprocess(self):
        import importlib.util

        if importlib.util.find_spec("PySide6") is None:
            self.skipTest("PySide6 未安装")
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        proc = subprocess.run(
            [sys.executable, "-u", str(SCRIPT)],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, timeout=300,
        )
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        self.assertNotIn("FAIL ", output, output[-2000:])
        missing = [marker for marker in EXPECTED if marker not in (proc.stdout or "")]
        self.assertEqual(missing, [], f"冒烟输出缺少 {missing}\n{output[-2000:]}")
        self.assertIn(proc.returncode, ALLOWED_CODES,
                      f"退出码 {proc.returncode}\n{output[-2000:]}")


if __name__ == "__main__":
    unittest.main()
