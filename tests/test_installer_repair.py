"""installer --repair：只补缺失依赖，不重装 torch。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import installer  # noqa: E402


class TestInstallerRepair(unittest.TestCase):
    def test_nothing_missing_returns_immediately(self):
        with mock.patch.object(installer, "REQUIRED_IMPORTS", {"sys": "sys"}), \
                mock.patch.object(installer.subprocess, "run") as run, \
                mock.patch.object(installer, "health_check") as health:
            self.assertEqual(installer.repair_environment(quiet=True), 0)
        run.assert_not_called()
        health.assert_not_called()

    def test_missing_package_is_installed(self):
        imports = {"definitely_missing_module_xyz": "fake-pkg", "sys": "sys"}
        with mock.patch.object(installer, "REQUIRED_IMPORTS", imports), \
                mock.patch.object(installer.subprocess, "run",
                                  return_value=mock.Mock(returncode=0)) as run, \
                mock.patch.object(installer, "health_check", return_value=0) as health:
            self.assertEqual(installer.repair_environment(quiet=True), 0)
        command = run.call_args.args[0]
        self.assertIn("pip", command)
        self.assertIn("fake-pkg", command)
        self.assertNotIn("torch", command)
        health.assert_called_once()

    def test_pip_failure_propagates(self):
        imports = {"definitely_missing_module_xyz": "fake-pkg"}
        with mock.patch.object(installer, "REQUIRED_IMPORTS", imports), \
                mock.patch.object(installer.subprocess, "run",
                                  return_value=mock.Mock(returncode=2)), \
                mock.patch.object(installer, "health_check") as health:
            self.assertEqual(installer.repair_environment(quiet=True), 2)
        health.assert_not_called()


if __name__ == "__main__":
    unittest.main()
