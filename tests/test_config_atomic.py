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

    def test_read_cache_hits_and_invalidates_on_external_or_same_len_edit(self):
        config_utils.invalidate_config_cache()
        config_utils._write_config({"whisper": {"language": "en"}, "items": [1, 2]})
        with mock.patch.object(config_utils.yaml, "load", wraps=config_utils.yaml.load) as spy_load:
            self.assertEqual(config_utils.load_key("whisper.language"), "en")
            self.assertEqual(config_utils.load_key("whisper.language"), "en")
            self.assertEqual(config_utils.load_key("items"), [1, 2])
            self.assertEqual(spy_load.call_count, 1)

            # Deepcopy protection: mutating returned container must not pollute cache
            items = config_utils.load_key("items")
            items.append(99)
            self.assertEqual(config_utils.load_key("items"), [1, 2])
            self.assertEqual(spy_load.call_count, 1)

            # Same-length external edit must invalidate via raw bytes check
            updated_text = Path(self.path).read_text(encoding="utf-8").replace("en", "zh")
            Path(self.path).write_text(updated_text, encoding="utf-8")
            self.assertEqual(config_utils.load_key("whisper.language"), "zh")
            self.assertEqual(spy_load.call_count, 2)

            # update_key invalidates cache even when _write_config writes atomically
            config_utils.update_key("whisper.language", "ja")
            self.assertEqual(config_utils.load_key("whisper.language"), "ja")

    def test_update_keys_batches_into_single_atomic_write(self):
        Path(self.path).write_text(
            "# top comment\nwhisper:\n  language: auto\n  detected_language: zh\n",
            encoding="utf-8",
        )
        config_utils.invalidate_config_cache()
        with mock.patch.object(
            config_utils, "_write_config", wraps=config_utils._write_config
        ) as spy_write:
            ok = config_utils.update_keys(
                {
                    "whisper.language": "en",
                    "asr.backend": "qwen",
                    "dubbing.enabled": True,
                },
                add_missing=True,
            )
        self.assertTrue(ok)
        spy_write.assert_called_once()
        self.assertEqual(config_utils.load_key("whisper.language"), "en")
        self.assertEqual(config_utils.load_key("whisper.detected_language"), "en")
        self.assertEqual(config_utils.load_key("asr.backend"), "qwen")
        self.assertIs(config_utils.load_key("dubbing.enabled"), True)
        self.assertIn("# top comment", self._read())


if __name__ == "__main__":
    unittest.main()
