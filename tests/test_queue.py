"""队列持久化：重启恢复、运行中→排队中、坏文件不炸。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import task_queue  # noqa: E402


class TestQueuePersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "queue.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip(self):
        items = [
            task_queue.QueueItem(path="/videos/a.mp4", status=task_queue.DONE, seconds=12.5,
                            amount=0.02, result_dir="/results/a"),
            task_queue.QueueItem(path="/videos/b.mp4", status=task_queue.FAILED, error="boom"),
        ]
        task_queue.save_queue(items, self.path)
        loaded = task_queue.load_queue(self.path)
        self.assertEqual([item.path for item in loaded], ["/videos/a.mp4", "/videos/b.mp4"])
        self.assertEqual(loaded[0].status, task_queue.DONE)
        self.assertEqual(loaded[0].seconds, 12.5)
        self.assertEqual(loaded[1].error, "boom")

    def test_duration_estimate_fields_roundtrip(self):
        item = task_queue.QueueItem(
            path="/videos/a.mp4", duration=523.2, chars=7533, chars_source="subtitle",
            trans_chars=3010,
            estimate=1450.0, estimate_low=1200.0, estimate_high=1700.0,
            estimate_note="按 13 条历史", estimate_ready=True,
            estimate_stages={"asr": 200.0, "dubbing": 1200.0})
        task_queue.save_queue([item], self.path)
        loaded = task_queue.load_queue(self.path)[0]
        self.assertEqual(loaded.duration, 523.2)
        self.assertEqual(loaded.chars, 7533)
        self.assertEqual(loaded.chars_source, "subtitle")
        self.assertEqual(loaded.trans_chars, 3010)
        self.assertEqual(loaded.estimate, 1450.0)
        self.assertEqual(loaded.estimate_low, 1200.0)
        self.assertEqual(loaded.estimate_high, 1700.0)
        self.assertEqual(loaded.estimate_note, "按 13 条历史")
        self.assertTrue(loaded.estimate_ready)
        self.assertEqual(loaded.estimate_stages, {"asr": 200.0, "dubbing": 1200.0})

    def test_old_queue_entries_default_estimate_fields(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            '{"items": [{"path": "x.mp4", "status": "done", "seconds": 5}]}',
            encoding="utf-8")
        loaded = task_queue.load_queue(self.path)[0]
        self.assertEqual(loaded.duration, 0.0)
        self.assertEqual(loaded.estimate, 0.0)
        self.assertFalse(loaded.estimate_ready)

    def test_apple_double_entries_are_dropped_on_restore(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            '{"items": ['
            '{"path": "L:/c/._Overview.mp4", "status": "pending"},'
            '{"path": "L:/c/Overview.mp4", "status": "pending"}'
            ']}', encoding="utf-8")
        loaded = task_queue.load_queue(self.path)
        self.assertEqual([Path(item.path).name for item in loaded], ["Overview.mp4"])

    def test_running_becomes_pending(self):
        task_queue.save_queue([task_queue.QueueItem(path="x.mp4", status=task_queue.RUNNING)], self.path)
        loaded = task_queue.load_queue(self.path)
        self.assertEqual(loaded[0].status, task_queue.PENDING)

    def test_paused_becomes_pending(self):
        """整批暂停时关掉程序，重启后不能停在「已暂停」上，要回到排队中。"""
        task_queue.save_queue([task_queue.QueueItem(path="x.mp4", status=task_queue.PAUSED)], self.path)
        loaded = task_queue.load_queue(self.path)
        self.assertEqual(loaded[0].status, task_queue.PENDING)

    def test_missing_file_is_empty(self):
        self.assertEqual(task_queue.load_queue(self.path), [])

    def test_corrupt_file_is_empty(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(task_queue.load_queue(self.path), [])

    def test_unknown_status_falls_back_to_pending(self):
        task_queue.save_queue([task_queue.QueueItem(path="x.mp4")], self.path)
        data = self.path.read_text(encoding="utf-8").replace('"pending"', '"weird"')
        self.path.write_text(data, encoding="utf-8")
        self.assertEqual(task_queue.load_queue(self.path)[0].status, task_queue.PENDING)

    def test_status_labels_cover_all(self):
        for status in (task_queue.PENDING, task_queue.RUNNING, task_queue.PAUSED,
                       task_queue.DONE, task_queue.SKIPPED,
                       task_queue.FAILED, task_queue.STOPPED):
            self.assertIn(status, task_queue.STATUS_LABELS)

    def test_legacy_keyerror_text_migrates_to_skipped(self):
        result_dir = self.path.parent / "results" / "music_failed"
        details = result_dir / "details"
        details.mkdir(parents=True)
        (details / "asr_segments.json").write_text("[]", encoding="utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            '{"items": [{"path": "music.mp4", "status": "failed",'
            ' "error": "KeyError: \'text\'",'
            ' "result_dir": ' + json.dumps(str(result_dir)) + '}]}',
            encoding="utf-8")
        loaded = task_queue.load_queue(self.path)[0]
        self.assertEqual(loaded.status, task_queue.SKIPPED)
        self.assertIn("未检测到人声", loaded.error)

    def test_finish_times_roundtrip(self):
        task_queue.save_queue(
            [task_queue.QueueItem(path="a.mp4", status=task_queue.DONE)],
            self.path, finished_at=2000.0, estimated_finish_at=1900.0)
        items, meta = task_queue.load_queue_state(self.path)
        self.assertEqual(len(items), 1)
        self.assertEqual(meta["finished_at"], 2000.0)
        self.assertEqual(meta["estimated_finish_at"], 1900.0)
        # load_queue 兼容旧调用，只返回条目
        self.assertEqual(len(task_queue.load_queue(self.path)), 1)

    def test_skipped_status_survives_roundtrip(self):
        task_queue.save_queue([
            task_queue.QueueItem(path="music.mp4", status=task_queue.SKIPPED,
                                 error="未检测到人声/字幕文本")], self.path)
        loaded = task_queue.load_queue(self.path)[0]
        self.assertEqual(loaded.status, task_queue.SKIPPED)
        self.assertEqual(task_queue.STATUS_LABELS[loaded.status], "已跳过")

    def test_paused_label_is_distinct(self):
        self.assertNotEqual(task_queue.STATUS_LABELS[task_queue.PAUSED],
                            task_queue.STATUS_LABELS[task_queue.PENDING])
        self.assertNotEqual(task_queue.STATUS_LABELS[task_queue.PAUSED],
                            task_queue.STATUS_LABELS[task_queue.RUNNING])

    def test_as_dict_and_save_queue_payload_match_dataclass(self):
        from dataclasses import fields

        item = task_queue.QueueItem(
            path="/videos/demo.mp4",
            status=task_queue.DONE,
            seconds=42.5,
            amount=0.123,
            result_dir="/results/demo",
            duration=120.0,
            chars=1500,
            chars_source="subtitle",
            trans_chars=900,
            estimate=50.0,
            estimate_low=40.0,
            estimate_high=60.0,
            estimate_note="ok",
            estimate_ready=True,
            estimate_stages={"asr": 10.0, "dubbing": 30.0},
        )
        raw = item.as_dict()
        self.assertEqual(set(raw.keys()), {f.name for f in fields(task_queue.QueueItem)})
        raw["estimate_stages"]["asr"] = 999.0
        self.assertEqual(item.estimate_stages["asr"], 10.0)

        payload = task_queue.build_queue_payload([item], finished_at=1234.0, estimated_finish_at=1200.0)
        task_queue.save_queue_payload(payload, self.path)
        loaded, meta = task_queue.load_queue_state(self.path)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].estimate_stages, {"asr": 10.0, "dubbing": 30.0})
        self.assertEqual(meta["finished_at"], 1234.0)
        self.assertEqual(meta["estimated_finish_at"], 1200.0)


if __name__ == "__main__":
    unittest.main()
