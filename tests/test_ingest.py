"""拖入路径展开：格式过滤、目录递归、去重、跳过产物目录。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ingest  # noqa: E402

EXTS = {".mp4", ".mkv", ".mov", ".mp3"}


class TestIngest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "a.mp4").write_bytes(b"x")
        (self.root / "notes.txt").write_text("ignore me", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "b.MKV").write_bytes(b"x")
        (self.root / "sub" / "c.mov").write_bytes(b"x")
        (self.root / "deep" / "more").mkdir(parents=True)
        (self.root / "deep" / "more" / "d.mp3").write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def test_single_file(self):
        found = ingest.expand_paths([self.root / "a.mp4"], EXTS)
        self.assertEqual([p.name for p in found], ["a.mp4"])

    def test_directory_recursive_and_sorted(self):
        found = ingest.expand_paths([self.root], EXTS)
        self.assertEqual([p.name for p in found], ["a.mp4", "b.MKV", "c.mov", "d.mp3"])

    def test_unsupported_extension_ignored(self):
        found = ingest.expand_paths([self.root / "notes.txt"], EXTS)
        self.assertEqual(found, [])

    def test_duplicate_paths_collapse(self):
        found = ingest.expand_paths([self.root / "a.mp4", self.root / "a.mp4"], EXTS)
        self.assertEqual(len(found), 1)

    def test_generated_output_is_skipped(self):
        (self.root / "output_sub.mp4").write_bytes(b"x")
        found = ingest.expand_paths([self.root], EXTS)
        self.assertNotIn("output_sub.mp4", [p.name for p in found])

    def test_skip_output_dir(self):
        (self.root / "output").mkdir()
        (self.root / "output" / "rendered.mp4").write_bytes(b"x")
        found = ingest.expand_paths([self.root], EXTS)
        self.assertNotIn("rendered.mp4", [p.name for p in found])

    def test_media_extensions_from_config(self):
        extensions = ingest.media_extensions()
        self.assertIn(".mp4", extensions)
        self.assertTrue(all(ext.startswith(".") for ext in extensions))


if __name__ == "__main__":
    unittest.main()
