"""时长估算：SRT 字数、历史拟合、设置差异、归档补录。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import duration_estimate as estimate  # noqa: E402

SRT = """1
00:00:00,000 --> 00:00:05,000
你好，世界

2
00:00:05,000 --> 00:00:10,000
This is a test.
"""


class TestSrtChars(unittest.TestCase):
    def test_counts_text_and_ignores_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.srt"
            path.write_text(SRT, encoding="utf-8")
            # 你好，世界 = 5；This is a test. 去空白 = 12；合计 17
            self.assertEqual(estimate.srt_text_chars(path), 17)
            self.assertEqual(estimate.srt_end_seconds(path), 10.0)

    def test_missing_file_is_zero(self):
        self.assertEqual(estimate.srt_text_chars("nope.srt"), 0)
        self.assertEqual(estimate.srt_end_seconds("nope.srt"), 0)


class TestCalibration(unittest.TestCase):
    def _records(self):
        records = []
        for index in range(1, 5):
            duration = 100.0 * index
            chars = 1000 * index
            base = 0.10 * duration + 0.03 * chars + 45.0
            dubbing = 0.16 * chars
            records.append(estimate.HistoryRecord(
                at="", source=f"v{index}.mp4", video=f"v{index}.mp4",
                seconds=base + dubbing, duration=duration, chars=chars,
                dubbing=True, dubbing_seconds=dubbing,
                profile={"dubbing": True}, result_dir="", origin="test"))
            records.append(estimate.HistoryRecord(
                at="", source=f"n{index}.mp4", video=f"n{index}.mp4",
                seconds=base, duration=duration, chars=chars,
                dubbing=False, dubbing_seconds=0.0,
                profile={"dubbing": False}, result_dir="", origin="test"))
        return records

    def test_learns_dubbing_rate_and_base(self):
        model = estimate.calibrate(self._records())
        self.assertEqual(model.samples, 8)
        self.assertAlmostEqual(model.dubbing_per_char, 0.16, delta=0.03)
        self.assertGreater(model.base_per_second, 0.03)
        self.assertGreater(model.base_per_char, 0.005)

    def test_dubbing_on_is_clearly_slower_than_off(self):
        model = estimate.calibrate(self._records())
        on = estimate.estimate_values(600, 6000, {"dubbing": True}, model)
        off = estimate.estimate_values(600, 6000, {"dubbing": False}, model)
        self.assertGreater(on["seconds"], off["seconds"] * 1.5)
        self.assertGreater(on["dubbing"], 0)
        self.assertEqual(off["dubbing"], 0)
        self.assertGreater(on["low"], 0)
        self.assertGreater(on["high"], on["seconds"])

    def test_transcription_only_is_cheaper(self):
        model = estimate.calibrate(self._records())
        full = estimate.estimate_values(600, 6000, {"dubbing": False}, model)
        only = estimate.estimate_values(
            600, 6000, {"dubbing": False, "transcription_only": True}, model)
        self.assertLess(only["seconds"], full["seconds"])

    def test_empty_history_uses_defaults(self):
        model = estimate.calibrate([])
        self.assertEqual(model.samples, 0)
        self.assertEqual(model.source, "default")
        self.assertGreater(model.dubbing_per_char, 0)


class TestEstimatePath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"not-a-real-video")
        self.model = estimate.DurationModel(
            samples=10, base_per_second=0.1, base_per_char=0.03,
            overhead=45, dubbing_per_char=0.16, chars_per_second=13,
            source="history")

    def tearDown(self):
        self.tmp.cleanup()

    def test_adjacent_subtitle_is_ignored_for_initial_estimate(self):
        """视频旁的 .srt 可能是复制回去的译文，不能当原文文本量。"""
        self.video.with_suffix(".srt").write_text(SRT, encoding="utf-8")
        with mock.patch.object(estimate, "probe_media_duration", return_value=120.0):
            info = estimate.estimate_path(
                self.video, model=self.model, profile={"dubbing": False})
        self.assertEqual(info["duration"], 120.0)
        self.assertEqual(info["chars"], 1560)  # 120s × 13 字/秒
        self.assertEqual(info["chars_source"], "duration")
        self.assertGreater(info["estimate"], 0)

    def test_archived_source_subtitle_is_used(self):
        archived = self.root / "src.srt"
        archived.write_text(SRT, encoding="utf-8")
        with mock.patch.object(estimate, "_find_archive_text", return_value=archived), \
                mock.patch.object(estimate, "probe_media_duration", return_value=120.0):
            info = estimate.estimate_path(
                self.video, model=self.model, profile={"dubbing": False})
        self.assertEqual(info["chars"], 17)
        self.assertEqual(info["chars_source"], "archive")

    def test_without_subtitle_estimates_chars_from_duration(self):
        with mock.patch.object(estimate, "probe_media_duration", return_value=100.0):
            chars, source = estimate.resolve_chars(
                self.video, 100.0, self.model)
        self.assertEqual(source, "duration")
        self.assertEqual(chars, 1300)

    def test_known_chars_win(self):
        with mock.patch.object(estimate, "probe_media_duration", return_value=100.0):
            info = estimate.estimate_path(
                self.video, model=self.model, profile={"dubbing": False},
                known_duration=100.0, known_chars=500)
        self.assertEqual(info["chars"], 500)
        self.assertEqual(info["chars_source"], "known")


class TestHistoryPersistence(unittest.TestCase):
    def setUp(self):
        # Windows 上偶发“目录不是空的”清理竞态（与业务无关），这里容忍它。
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / "state" / "estimate_history.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_roundtrip_and_dedupe(self):
        estimate.record_completion(
            "C:/v/a.mp4", 100.0, 50.0, 700, dubbing_seconds=40,
            profile={"dubbing": True}, result_dir="C:/r/a", history=self.path)
        estimate.record_completion(
            "C:/v/a.mp4", 100.0, 50.0, 700, dubbing_seconds=40,
            profile={"dubbing": True}, result_dir="C:/r/a", history=self.path)
        records = estimate.load_history(self.path)
        self.assertEqual(len(records), 1, "同一结果重复记录应去重")
        self.assertEqual(records[0].chars, 700)
        self.assertTrue(records[0].dubbing)
        self.assertEqual(records[0].dubbing_seconds, 40)

    def test_corrupt_history_is_empty(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(estimate.load_history(self.path), [])


class TestBackfill(unittest.TestCase):
    def test_reads_task_json_srt_and_dubbing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "results"
            archive = root / "demo"
            details = archive / "details"
            details.mkdir(parents=True)
            (details / "src.srt").write_text(SRT, encoding="utf-8")
            (details / "trans.srt").write_text("译文\n", encoding="utf-8")
            (details / "dubbing" / "clips").mkdir(parents=True)
            (details / "dubbing" / "clips" / "a.wav").write_bytes(b"x")
            (details / "task.json").write_text(json.dumps({
                "source": "L:/v/demo.mp4",
                "video": "demo.mp4",
                "ok": True,
                "seconds": 300.0,
                "duration": 120.0,
                "chars": 18,
                "dubbing_seconds": 40.0,
            }, ensure_ascii=False), encoding="utf-8")
            history_path = Path(tmp) / "state" / "history.json"
            added = estimate.backfill_from_results(
                results_root=root, path=history_path)
            self.assertEqual(added, 1)
            records = estimate.load_history(history_path)
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record.duration, 120.0)
            self.assertEqual(record.chars, 18)
            self.assertTrue(record.dubbing)
            self.assertEqual(record.dubbing_seconds, 40.0)
            self.assertEqual(record.origin, "archive")


if __name__ == "__main__":
    unittest.main()
