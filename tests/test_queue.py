"""队列持久化：重启恢复、运行中→排队中、坏文件不炸。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import queue  # noqa: E402


class TestQueuePersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "queue.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip(self):
        items = [
            queue.QueueItem(path="/videos/a.mp4", status=queue.DONE, seconds=12.5,
                            amount=0.02, result_dir="/results/a"),
            queue.QueueItem(path="/videos/b.mp4", status=queue.FAILED, error="boom"),
        ]
        queue.save_queue(items, self.path)
        loaded = queue.load_queue(self.path)
        self.assertEqual([item.path for item in loaded], ["/videos/a.mp4", "/videos/b.mp4"])
        self.assertEqual(loaded[0].status, queue.DONE)
        self.assertEqual(loaded[0].seconds, 12.5)
        self.assertEqual(loaded[1].error, "boom")

    def test_running_becomes_pending(self):
        queue.save_queue([queue.QueueItem(path="x.mp4", status=queue.RUNNING)], self.path)
        loaded = queue.load_queue(self.path)
        self.assertEqual(loaded[0].status, queue.PENDING)

    def test_missing_file_is_empty(self):
        self.assertEqual(queue.load_queue(self.path), [])

    def test_corrupt_file_is_empty(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(queue.load_queue(self.path), [])

    def test_unknown_status_falls_back_to_pending(self):
        queue.save_queue([queue.QueueItem(path="x.mp4")], self.path)
        data = self.path.read_text(encoding="utf-8").replace('"pending"', '"weird"')
        self.path.write_text(data, encoding="utf-8")
        self.assertEqual(queue.load_queue(self.path)[0].status, queue.PENDING)

    def test_status_labels_cover_all(self):
        for status in (queue.PENDING, queue.RUNNING, queue.DONE, queue.FAILED, queue.STOPPED):
            self.assertIn(status, queue.STATUS_LABELS)


if __name__ == "__main__":
    unittest.main()
