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
        # 归档行为不受本机 config.yaml（可能开着 overwrite_source）影响
        self.config_patch = mock.patch.object(
            engine, "load_key_or", side_effect=lambda key, default=None: default)
        self.config_patch.start()

    def tearDown(self):
        self.config_patch.stop()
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
    def test_skipped_archive_has_suffix_and_flag(self):
        source = self.root / "music.mp4"
        source.write_bytes(b"v")
        result = engine.TaskResult(
            source=str(source), skipped=True, error="未检测到人声/字幕文本",
            error_step="转录（ASR）")
        target = engine.archive_results(
            source, result, workspace=str(self.workspace), skipped=True)
        self.assertTrue(target.name.endswith("_skipped"))
        metadata = json.loads(
            (target / engine.RESULT_DETAILS_DIR / "task.json").read_text(
                encoding="utf-8"))
        self.assertTrue(metadata["skipped"])
        self.assertIn("未检测到人声", metadata["error"])

    def test_archive_skips_video_when_direct_write(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        result = engine.TaskResult(source=str(source), ok=True)
        with mock.patch.object(
                engine, "load_key_or",
                side_effect=lambda key, default=None: True
                if key in ("dubbing.enabled", "dubbing.overwrite_source") else default):
            target = engine.archive_results(source, result, workspace=str(self.workspace))
        details = target / engine.RESULT_DETAILS_DIR
        self.assertEqual(list(details.glob("*.mp4")), [])
        metadata = json.loads((details / "task.json").read_text(encoding="utf-8"))
        self.assertFalse(metadata["video_stored"])

    def test_finalize_redub_direct_write_removes_result_video(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        result_dir = self.root / "results" / "tutorial"
        details = result_dir / engine.RESULT_DETAILS_DIR
        details.mkdir(parents=True)
        old_video = details / "tutorial.mp4"
        old_video.write_bytes(b"old")
        output_video = self.root / "output.mp4"
        output_video.write_bytes(b"new")
        subtitle = self.root / "trans.srt"
        subtitle.write_text("1", encoding="utf-8")
        with mock.patch.object(engine, "_archive_dubbing"):
            target = engine._finalize_redub(
                source, subtitle, result_dir, output_video, 1.0, overwrite=True)
        self.assertEqual(target, result_dir)
        self.assertFalse(old_video.exists())
        metadata = json.loads((details / "redub.json").read_text(encoding="utf-8"))
        self.assertFalse(metadata["video_stored"])

    def test_finalize_redub_promotes_failed_result_dir(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        failed = self.root / "results" / "tutorial_failed"
        details = failed / engine.RESULT_DETAILS_DIR
        details.mkdir(parents=True)
        output_video = self.root / "output.mp4"
        output_video.write_bytes(b"new")
        subtitle = self.root / "trans.srt"
        subtitle.write_text("1", encoding="utf-8")
        with mock.patch.object(engine, "_archive_dubbing"):
            target = engine._finalize_redub(
                source, subtitle, failed, output_video, 1.0, overwrite=True)
        promoted = self.root / "results" / "tutorial"
        self.assertEqual(target, promoted)
        self.assertTrue(promoted.is_dir())
        self.assertFalse(failed.exists())
        metadata = json.loads(
            (promoted / engine.RESULT_DETAILS_DIR / "redub.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["result_dir"], str(promoted))

    def test_replace_result_video_drops_prev(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "video.mp4"
            previous = root / "video.prev.mp4"
            new = root / "new.mp4"
            destination.write_bytes(b"old")
            previous.write_bytes(b"prev")
            new.write_bytes(b"new")
            engine._replace_result_video(destination, new)
            self.assertEqual(destination.read_bytes(), b"new")
            self.assertFalse(previous.exists())

    def test_archive_includes_dubbing_cache(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        dubbing = self.workspace / "dubbing"
        (dubbing / "clips").mkdir(parents=True)
        (dubbing / "dub.wav").write_bytes(b"wav")
        (dubbing / "dub.srt").write_text("1", encoding="utf-8")
        (dubbing / "manifest.json").write_text("{}", encoding="utf-8")
        (dubbing / "clips" / "abc.wav").write_bytes(b"clip")
        result = engine.TaskResult(source=str(source), ok=True)
        target = engine.archive_results(source, result, workspace=str(self.workspace))
        details = target / engine.RESULT_DETAILS_DIR / "dubbing"
        self.assertTrue((details / "dub.wav").is_file())
        self.assertTrue((details / "manifest.json").is_file())
        self.assertTrue((details / "clips" / "abc.wav").is_file())

    def test_archive_reuses_same_result_directory(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        result = engine.TaskResult(source=str(source), ok=True)
        first = engine.archive_results(source, result, workspace=str(self.workspace))
        marker = first / engine.RESULT_DETAILS_DIR / "old-marker.txt"
        marker.write_text("old", encoding="utf-8")
        second = engine.archive_results(source, result, workspace=str(self.workspace))
        self.assertEqual(first, second)
        self.assertTrue(second.is_dir())
        self.assertFalse(marker.exists(), "重跑时应先清理同一个结果目录")

    def test_archive_reuses_legacy_timestamp_directory(self):
        source = self.root / "tutorial.mp4"
        source.write_bytes(b"v")
        legacy = self.root / "results" / "tutorial_20260101_000000"
        (legacy / engine.RESULT_DETAILS_DIR).mkdir(parents=True)
        (legacy / engine.RESULT_DETAILS_DIR / "old.txt").write_text("old", encoding="utf-8")
        result = engine.TaskResult(source=str(source), ok=True)
        target = engine.archive_results(source, result, workspace=str(self.workspace))
        self.assertEqual(target, legacy)
        self.assertFalse((legacy / engine.RESULT_DETAILS_DIR / "old.txt").exists())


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

class TestRunTaskEstimateData(unittest.TestCase):
    """跑任务时记录真实时长/字幕字数，并在原文出现后回调界面。"""

    def test_records_completion_and_reports_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "output"
            workspace.mkdir()
            video = root / "clip.mp4"
            video.write_bytes(b"v")
            result_dir = root / "results" / "clip"
            result_dir.mkdir(parents=True)
            seen = []
            seen_trans = []

            def fake_step():
                (workspace / "src.srt").write_text("你好\n", encoding="utf-8")
                (workspace / "trans.srt").write_text("译文\n", encoding="utf-8")

            with mock.patch.object(engine, "build_steps",
                                   return_value=[("转录（ASR）", fake_step)]), \
                    mock.patch.object(
                        engine, "prepare_workspace",
                        return_value=(video, "video")), \
                    mock.patch.object(
                        engine, "archive_results",
                        return_value=result_dir), \
                    mock.patch("core.step1_input.probe_duration",
                               return_value=321.0), \
                    mock.patch("app.duration_estimate.srt_text_chars",
                               side_effect=[123, 56]), \
                    mock.patch("app.duration_estimate.current_profile",
                               return_value={"dubbing": False}), \
                    mock.patch("app.duration_estimate.record_completion") as record:
                result = engine.run_task(
                    video, workspace=str(workspace), log=lambda message: None,
                    on_text=lambda duration, chars: seen.append((duration, chars)),
                    on_trans_text=lambda duration, chars, tc: seen_trans.append((duration, chars, tc)))
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.duration, 321.0)
        self.assertEqual(result.chars, 123)
        self.assertEqual(result.trans_chars, 56)
        self.assertEqual(seen, [(321.0, 123)])
        self.assertEqual(seen_trans, [(321.0, 123, 56)])
        self.assertIn("转录（ASR）", result.step_seconds)
        record.assert_called_once()
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["seconds"], result.seconds)
        self.assertEqual(kwargs["duration"], 321.0)
        self.assertEqual(kwargs["chars"], 123)
        self.assertEqual(kwargs["trans_chars"], 56)
        self.assertEqual(kwargs["result_dir"], str(result_dir))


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
