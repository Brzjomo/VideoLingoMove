"""原生 app 的引擎：工作区准备、产物归档、烧录开关判定（不跑真实流水线）。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import engine  # noqa: E402


class TestPrepareWorkspace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "output"
        self.video = self.root / "clip one.mp4"
        self.video.write_bytes(b"video-bytes")

    def tearDown(self):
        self.tmp.cleanup()

    def test_uses_source_in_place_and_writes_manifest(self):
        target, media_type = engine.prepare_workspace(self.video, workspace=str(self.workspace))
        self.assertEqual(media_type, "video")
        self.assertEqual(target, self.video.resolve(), "跨盘/同盘都不应复制源文件")
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"video-bytes")
        manifest = json.loads((self.workspace / "input_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["type"], "video")
        self.assertEqual(Path(manifest["path"]), self.video.resolve())

    def test_source_inside_workspace_is_staged_before_clearing(self):
        nested = self.workspace / "nested" / "clip.mp4"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"nested-bytes")
        target, _ = engine.prepare_workspace(nested, workspace=str(self.workspace))
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"nested-bytes")
        self.assertIn(".input_staging", target.parts)
        self.assertFalse(nested.exists(), "工作区应被清空")

    def test_clears_previous_workspace(self):
        stale = self.workspace / "old.srt"
        stale.parent.mkdir(parents=True)
        stale.write_text("old", encoding="utf-8")
        engine.prepare_workspace(self.video, workspace=str(self.workspace))
        self.assertFalse(stale.exists())

    def test_audio_input_detected(self):
        audio = self.root / "voice.mp3"
        audio.write_bytes(b"id3")
        _, media_type = engine.prepare_workspace(audio, workspace=str(self.workspace))
        self.assertEqual(media_type, "audio")

    def test_unsafe_characters_sanitized(self):
        self.assertEqual(engine.sanitize_name('a<b>c?.mp4'), 'abc.mp4')
        self.assertEqual(engine.sanitize_name(' .. '), 'untitled')


class TestArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "output"
        (self.workspace / "log").mkdir(parents=True)
        (self.workspace / "src.srt").write_text("1", encoding="utf-8")
        (self.workspace / "trans.srt").write_text("2", encoding="utf-8")
        (self.workspace / "trans_src.srt").write_text("双语", encoding="utf-8")
        (self.workspace / "output_sub.mp4").write_bytes(b"mp4")
        (self.workspace / "log" / "cost_ledger.json").write_text("{}", encoding="utf-8")
        (self.workspace / "cost.txt").write_text("cost", encoding="utf-8")
        (self.workspace / "audio").mkdir()
        (self.workspace / "audio" / "raw.mp3").write_bytes(b"big")
        self.patch = mock.patch.object(engine, "results_root", return_value=self.root / "results")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_archives_artifacts_and_metadata(self):
        source = self.root / "视频 一.mp4"
        source.write_bytes(b"v")
        result = engine.TaskResult(source=str(source), ok=True, seconds=12.3, amount=0.42,
                                   video="视频 一.mp4")
        target = engine.archive_results(source, result, workspace=str(self.workspace))
        details = target / engine.RESULT_DETAILS_DIR
        self.assertTrue(details.is_dir())
        names = sorted(item.name for item in details.iterdir())
        self.assertIn("src.srt", names)
        self.assertIn("trans.srt", names)
        self.assertIn("output_sub.mp4", names)
        self.assertIn("cost_ledger.json", names)
        self.assertIn("cost.txt", names)
        self.assertIn("task.json", names)
        self.assertNotIn("raw.mp3", names)  # 音频中间产物不入结果目录
        self.assertTrue((target / "视频 一.srt").is_file(), "顶层应为视频同名双语字幕")
        self.assertEqual((target / "视频 一.srt").read_text(encoding="utf-8"), "双语")
        metadata = json.loads((details / "task.json").read_text(encoding="utf-8"))
        self.assertTrue(metadata["ok"])
        self.assertEqual(metadata["amount"], 0.42)
        self.assertEqual(metadata["result_dir"], str(target))

    def test_failed_archive_has_suffix_and_error(self):
        source = self.root / "broken.mp4"
        source.write_bytes(b"v")
        (self.workspace / "run.log").write_text("boom", encoding="utf-8")
        result = engine.TaskResult(source=str(source), ok=False, error="boom", error_step="翻译")
        target = engine.archive_results(source, result, workspace=str(self.workspace), failed=True)
        self.assertTrue(target.name.endswith("_failed"))
        metadata = json.loads((target / engine.RESULT_DETAILS_DIR / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["error"], "boom")
        self.assertEqual(metadata["error_step"], "翻译")
        self.assertTrue((target / engine.RESULT_DETAILS_DIR / "run.log").is_file())
    def test_archive_avoids_name_collision(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        result = engine.TaskResult(source=str(source), ok=True)
        first = engine.archive_results(source, result, workspace=str(self.workspace))
        second = engine.archive_results(source, result, workspace=str(self.workspace))
        self.assertNotEqual(first, second)
        self.assertTrue(second.is_dir())


class TestCopySubtitleToSource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "课程 01.mp4"
        self.video.write_bytes(b"v")
        self.result = engine.TaskResult(source=str(self.video), ok=True)
        self.result.result_dir = str(self.root / "results" / "课程 01")
        details = Path(self.result.result_dir) / engine.RESULT_DETAILS_DIR
        details.mkdir(parents=True)
        (details / "trans_src.srt").write_text("译\n原\n", encoding="utf-8")
        (details / "src_trans.srt").write_text("原\n译\n", encoding="utf-8")
        (details / "trans.srt").write_text("译\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_copies_named_like_video(self):
        target = engine.copy_bilingual_to_source(
            self.video, Path(self.result.result_dir) / "details" / "trans_src.srt")
        self.assertEqual(target, self.video.with_suffix(".srt"))
        self.assertEqual(target.read_text(encoding="utf-8"), "译\n原\n")

    def test_respects_which_setting_and_can_be_disabled(self):
        with mock.patch.object(engine, "load_key_or",
                               side_effect=lambda key, default=None: {
                                   "subtitle.copy_to_source_dir": True,
                                   "subtitle.copy_to_source_which": "src_trans",
                               }.get(key, default)):
            target = engine.copy_subtitle_if_enabled(
                self.video, self.result, workspace=str(self.root / "output"))
        self.assertEqual(target.read_text(encoding="utf-8"), "原\n译\n")

        target.unlink()
        with mock.patch.object(engine, "load_key_or",
                               side_effect=lambda key, default=None: {
                                   "subtitle.copy_to_source_dir": True,
                                   "subtitle.copy_to_source_which": "trans",
                               }.get(key, default)):
            target = engine.copy_subtitle_if_enabled(
                self.video, self.result, workspace=str(self.root / "output"))
        self.assertEqual(target.read_text(encoding="utf-8"), "译\n")
        target.unlink()
        with mock.patch.object(engine, "load_key_or",
                               side_effect=lambda key, default=None: {
                                   "subtitle.copy_to_source_dir": False,
                               }.get(key, default)):
            self.assertIsNone(engine.copy_subtitle_if_enabled(
                self.video, self.result, workspace=str(self.root / "output")))
        self.assertFalse(self.video.with_suffix(".srt").exists())

class TestBurnToggle(unittest.TestCase):
    def test_explicit_output_burn_subtitles(self):
        values = {"output.burn_subtitles": False, "resolution": "1920x1080"}
        with mock.patch.object(engine, "load_key_or", side_effect=lambda key, default=None: values.get(key, default)):
            self.assertFalse(engine._burn_enabled())

    def test_legacy_resolution_zero_means_no_burn(self):
        values = {"resolution": "0x0"}
        with mock.patch.object(engine, "load_key_or", side_effect=lambda key, default=None: values.get(key, default)):
            self.assertFalse(engine._burn_enabled())

    def test_default_burns_when_resolution_set(self):
        values = {"resolution": "1920x1080"}
        with mock.patch.object(engine, "load_key_or", side_effect=lambda key, default=None: values.get(key, default)):
            self.assertTrue(engine._burn_enabled())


if __name__ == "__main__":
    unittest.main()
