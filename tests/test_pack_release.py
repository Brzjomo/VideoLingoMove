"""发布包：排除重目录/缓存，生成 zip 与 SHA256SUMS。"""

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import pack_release  # noqa: E402


class TestPackRelease(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "app").mkdir()
        (self.root / "app" / "__init__.py").write_text('__version__ = "4.3.11"\n', encoding="utf-8")
        (self.root / "code.py").write_text("print(1)\n", encoding="utf-8")
        for name in (".git", ".cache", ".pip-cache", "_model_cache", "output", "results", "__pycache__"):
            folder = self.root / name
            folder.mkdir()
            (folder / "junk.bin").write_bytes(b"x")
        (self.root / "old.pyc").write_bytes(b"x")
        (self.root / "run.log").write_text("x", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_filters_and_hashes(self):
        output = self.root / "dist" / "release.zip"
        path, digest = pack_release.build(self.root, output)
        self.assertTrue(path.is_file())
        self.assertEqual(len(digest), 64)
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
        self.assertIn("app/__init__.py", names)
        self.assertIn("code.py", names)
        self.assertFalse(any(name.startswith((".git/", ".cache/", ".pip-cache/", "_model_cache/", "output/", "results/", "__pycache__/")) for name in names))
        self.assertNotIn("old.pyc", names)
        self.assertNotIn("run.log", names)
        sums = (output.parent / "SHA256SUMS").read_text(encoding="utf-8")
        self.assertIn(digest, sums)

    def test_version_read_from_app(self):
        self.assertEqual(pack_release.version(), "4.3.11")


if __name__ == "__main__":
    unittest.main()
