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
        # 先按目录分组（a.mp4 → deep/… → sub/…），目录内再按名称
        self.assertEqual([p.name for p in found],
                         ["a.mp4", "d.mp3", "b.MKV", "c.mov"])

    def test_numeric_names_sort_naturally(self):
        names = [
            "1.Coloso - Marvelous Designer - Trailer(Av680718718,P1).mp4",
            "2. Orientation(Av680718718,P2).mp4",
            "10. Detailed cloth(Av680718718,P10).mp4",
            "11. Cloth animation(Av680718718,P11).mp4",
        ]
        for name in names:
            (self.root / name).write_bytes(b"x")
        found = ingest.expand_paths([self.root], EXTS)
        ordered = [p.name for p in found]
        # 数字按数值排：1、2、10、11，而不是 1、10、11、2
        self.assertEqual(ordered[:4], names)
        self.assertEqual(ordered[4:], ["a.mp4", "d.mp3", "b.MKV", "c.mov"])

    def test_nested_numeric_folders_sort_naturally(self):
        for part in ("Part 2", "Part 10"):
            folder = self.root / part
            folder.mkdir()
            (folder / "01.mp4").write_bytes(b"x")
        found = ingest.expand_paths([self.root], EXTS)
        parts = [p.parent.name for p in found if p.parent.name.startswith("Part")]
        self.assertEqual(parts, ["Part 2", "Part 10"])

    def test_explicit_files_in_same_folder_sort_naturally(self):
        (self.root / "10.mp4").write_bytes(b"x")
        (self.root / "2.mp4").write_bytes(b"x")
        found = ingest.expand_paths(
            [self.root / "10.mp4", self.root / "2.mp4"], EXTS)
        self.assertEqual([p.name for p in found], ["2.mp4", "10.mp4"])

    def test_explicit_files_in_different_folders_keep_order(self):
        (self.root / "sub" / "z.mp4").write_bytes(b"x")
        found = ingest.expand_paths(
            [self.root / "sub" / "z.mp4", self.root / "a.mp4"], EXTS)
        self.assertEqual([p.name for p in found], ["z.mp4", "a.mp4"])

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

    def test_apple_double_metadata_files_are_ignored(self):
        """macOS 随视频带出的 ._xxx.mp4 不是视频，不能入队。"""
        (self.root / "._Overview.mp4").write_bytes(b"x")
        (self.root / "._notes.mkv").write_bytes(b"x")
        macos = self.root / "__MACOSX"
        macos.mkdir()
        (macos / "hidden.mp4").write_bytes(b"x")
        found = ingest.expand_paths([self.root], EXTS)
        names = [p.name for p in found]
        self.assertNotIn("._Overview.mp4", names)
        self.assertNotIn("._notes.mkv", names)
        self.assertNotIn("hidden.mp4", names)
        # 显式拖入单个 ._ 文件也不认
        self.assertEqual(ingest.expand_paths([self.root / "._Overview.mp4"], EXTS), [])

    def test_media_extensions_from_config(self):
        extensions = ingest.media_extensions()
        self.assertIn(".mp4", extensions)
        self.assertTrue(all(ext.startswith(".") for ext in extensions))

    def test_has_same_name_subtitle(self):
        self.assertFalse(ingest.has_same_name_subtitle(self.root / "a.mp4"))
        (self.root / "a.srt").write_text("1\n", encoding="utf-8")
        self.assertTrue(ingest.has_same_name_subtitle(self.root / "a.mp4"))
        # 只有同名 stem 才算：语言变体 / 别的视频的字幕都不算
        (self.root / "sub" / "b.zh.srt").write_text("1\n", encoding="utf-8")
        self.assertFalse(ingest.has_same_name_subtitle(self.root / "sub" / "b.MKV"))
        (self.root / "sub" / "b.srt").write_text("1\n", encoding="utf-8")
        self.assertTrue(ingest.has_same_name_subtitle(self.root / "sub" / "b.MKV"))

    def test_skip_with_subtitle_filters_and_reports(self):
        (self.root / "a.srt").write_text("1\n", encoding="utf-8")
        skipped = []
        found = ingest.expand_paths(
            [self.root], EXTS, skip_with_subtitle=True, skipped=skipped)
        self.assertNotIn("a.mp4", [p.name for p in found])
        self.assertEqual([p.name for p in skipped], ["a.mp4"])
        # 其余视频照常展开
        self.assertEqual([p.name for p in found], ["d.mp3", "b.MKV", "c.mov"])
        # 开关关掉时行为不变
        found = ingest.expand_paths([self.root], EXTS)
        self.assertIn("a.mp4", [p.name for p in found])

    def test_skip_with_subtitle_honours_explicit_files(self):
        (self.root / "a.srt").write_text("1\n", encoding="utf-8")
        skipped = []
        found = ingest.expand_paths(
            [self.root / "a.mp4", self.root / "a.mp4"],
            EXTS, skip_with_subtitle=True, skipped=skipped)
        self.assertEqual(found, [])
        self.assertEqual(len(skipped), 1, "同一个被跳过的文件只报一次")


class TestMpegtsSniff(unittest.TestCase):
    """`.ts` 既是 MPEG-TS 视频也是 TypeScript 源码，靠同步字节区分。

    纯按扩展名过滤时，拖一个代码目录进来会把 .ts 源码当视频入队。
    """

    EXTS = EXTS | {".ts", ".m2ts", ".mts"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _packets(count=6, stride=188, prefix=0):
        """拼 count 个定长包：prefix 个字节 + 每包 0x47 开头 + 填充。"""
        return bytes(prefix) + (b"\x47" + bytes(stride - 1)) * count

    def _write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_typescript_source_is_not_media(self):
        source = ("import { ref } from 'vue';\n"
                  "export const count: number = 0;\n"
                  "function tick(): void { count += 1; }\n") * 40
        path = self._write("index.ts", source.encode("utf-8"))
        self.assertFalse(ingest.is_media_file(path, self.EXTS))
        self.assertEqual(ingest.expand_paths([path], self.EXTS), [])

    def test_mpegts_188_packets_accepted(self):
        path = self._write("record.ts", self._packets())
        self.assertTrue(ingest.is_media_file(path, self.EXTS))

    def test_m2ts_192_packets_accepted(self):
        path = self._write("camera.m2ts", self._packets(stride=192, prefix=4))
        self.assertTrue(ingest.is_media_file(path, self.EXTS))

    def test_stream_starting_mid_file_accepted(self):
        """录制从流中间开始：同步字节不在文件开头，也要能认出来。"""
        path = self._write("late.ts", self._packets(prefix=37))
        self.assertTrue(ingest.is_media_file(path, self.EXTS))

    def test_too_short_to_be_video(self):
        path = self._write("tiny.ts", self._packets(count=2))
        self.assertFalse(ingest.is_media_file(path, self.EXTS))

    def test_ts_video_works_with_old_config(self):
        """旧 config.yaml 的白名单里没有 ts，也要能入队（升级不用手改配置）。"""
        legacy_exts = set(EXTS)
        video = self._write("record.ts", self._packets())
        self.assertTrue(ingest.is_media_file(video, legacy_exts))
        code = self._write("main.ts", b"export const a = 1;\n" * 80)
        self.assertFalse(ingest.is_media_file(code, legacy_exts))

    def test_mixed_folder_keeps_only_real_video(self):
        self._write("index.ts", b"export const a = 1;\n" * 60)
        self._write("main.ts", self._packets())
        found = ingest.expand_paths([self.root], self.EXTS)
        self.assertEqual([p.name for p in found], ["main.ts"])


if __name__ == "__main__":
    unittest.main()
