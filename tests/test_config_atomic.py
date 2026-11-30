"""config.yaml 的原子写：写到一半失败不能把原文件截断，并保留 .bak。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import config_utils  # noqa: E402


class TestAtomicConfigWrite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "config.yaml")
        self.patch = mock.patch.object(config_utils, "CONFIG_PATH", self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _read(self):
        with open(self.path, encoding="utf-8") as handle:
            return handle.read()

    def test_write_then_backup(self):
        config_utils._write_config({"a": 1})
        first = self._read()
        config_utils._write_config({"a": 2})
        self.assertIn("a: 2", self._read())
        backup = Path(self.path + ".bak")
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), first)

    def test_failure_keeps_original_and_cleans_temp(self):
        config_utils._write_config({"a": 1})
        before = self._read()
        with mock.patch.object(config_utils.os, "replace", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                config_utils._write_config({"a": 2})
        self.assertEqual(self._read(), before)
        leftovers = [name for name in os.listdir(self.tmp.name) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "失败后不能留下临时文件")

    def test_update_key_uses_atomic_writer(self):
        config_utils._write_config({"asr": {"backend": "auto"}})
        with mock.patch.object(config_utils, "_write_config") as writer:
            config_utils.update_key("asr.backend", "qwen")
        writer.assert_called_once()


if __name__ == "__main__":
    unittest.main()
