"""清理工具：缓存/结果目录的大小统计与删除。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import cleanup  # noqa: E402


class TestCleanup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cache_info_and_clear(self):
        cache = self.root / "asr"
        (cache / "abc").mkdir(parents=True)
        (cache / "abc" / "part.json").write_bytes(b"x" * 100)
        (cache / "def").mkdir()
        info = cleanup.cache_info(cache)
        self.assertEqual(info["entries"], 2)
        self.assertGreaterEqual(info["bytes"], 100)
        self.assertTrue(cleanup.clear_cache(cache))
        self.assertFalse(cache.exists())
        self.assertFalse(cleanup.clear_cache(cache))

    def test_results_info_and_clear(self):
        results = self.root / "results"
        (results / "one").mkdir(parents=True)
        (results / "one" / "a.srt").write_text("x", encoding="utf-8")
        (results / "two").mkdir()
        info = cleanup.results_info(results)
        self.assertEqual(info["folders"], 2)
        self.assertEqual(cleanup.clear_results(results), 2)
        self.assertEqual(list(results.iterdir()), [])

    def test_missing_paths_are_zero(self):
        self.assertEqual(cleanup.dir_size(self.root / "nope"), 0)
        self.assertEqual(cleanup.cache_info(self.root / "nope")["entries"], 0)
        self.assertEqual(cleanup.clear_results(self.root / "nope"), 0)

    def test_clear_cache_and_results_keep_estimate_history(self):
        """清理缓存/结果目录不能动 .state/estimate_history.json（估算样本）。"""
        cache = self.root / ".cache" / "asr"
        cache.mkdir(parents=True)
        (cache / "one").mkdir()
        results = self.root / "results"
        (results / "one").mkdir(parents=True)
        state = self.root / ".state"
        state.mkdir()
        history = state / "estimate_history.json"
        history.write_text('{"version": 1, "records": []}', encoding="utf-8")

        cleanup.clear_cache(cache)
        cleanup.clear_results(results)

        self.assertFalse(cache.exists())
        self.assertFalse((results / "one").exists())
        self.assertTrue(history.is_file(), "估算历史不能被清理按钮删掉")
        self.assertIn("records", history.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
