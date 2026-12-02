import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.task_runner import TaskRunner  # noqa: E402


class TestTaskRunnerProgress(unittest.TestCase):
    def test_last_step_does_not_report_100_early(self):
        started = threading.Event()
        release = threading.Event()

        def first():
            started.set()
            release.wait(5)

        def second():
            time.sleep(0.05)

        runner = TaskRunner()
        runner.start([("first", first), ("second", second)])
        try:
            self.assertTrue(started.wait(2))
            time.sleep(0.05)
            self.assertLess(runner.progress, 1.0)
            release.set()
            self.assertTrue(runner.wait(5))
            self.assertEqual(runner.progress, 1.0)
        finally:
            release.set()
            runner.stop()
            runner.wait(2)


    def test_last_step_still_below_100(self):
        started = threading.Event()
        release = threading.Event()

        def first():
            time.sleep(0.02)

        def last():
            started.set()
            release.wait(5)

        runner = TaskRunner()
        runner.start([("first", first), ("last", last)])
        try:
            self.assertTrue(started.wait(2))
            time.sleep(0.05)
            self.assertLess(runner.progress, 1.0)
            release.set()
            self.assertTrue(runner.wait(5))
            self.assertEqual(runner.progress, 1.0)
        finally:
            release.set()
            runner.stop()
            runner.wait(2)

if __name__ == "__main__":
    unittest.main()
