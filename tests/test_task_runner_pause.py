"""队列整体暂停/停止依赖的两条 TaskRunner 语义：

1. 可以在 start() 之前 pause()，让新任务「带着暂停」启动（否则队列恢复时，
   下一条任务会先跑出第一个检查点才停住）；
2. 可以在 start() 之前 stop()，此时一步都不跑。
"""

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.task_runner import SkipTask, TaskRunner  # noqa: E402


class TestRunnerPreStartControls(unittest.TestCase):
    def test_pause_before_start_holds_first_step(self):
        runner = TaskRunner()
        ran = []
        runner.pause()
        runner.start([("step", lambda: ran.append(1))])
        try:
            self.assertEqual(runner.state, "paused")
            time.sleep(0.1)
            self.assertEqual(ran, [], "预置暂停后第一步不应执行")
            runner.resume()
            self.assertTrue(runner.wait(2))
            self.assertEqual(ran, [1])
            self.assertEqual(runner.state, "completed")
        finally:
            runner.stop()
            runner.wait(2)

    def test_stop_before_start_skips_everything(self):
        runner = TaskRunner()
        ran = []
        runner.stop()
        runner.start([("step", lambda: ran.append(1))])
        self.assertTrue(runner.wait(2))
        self.assertEqual(ran, [])
        self.assertEqual(runner.state, "stopped")

    def test_pause_then_stop_before_start_skips_everything(self):
        runner = TaskRunner()
        ran = []
        runner.pause()
        runner.stop()
        runner.start([("step", lambda: ran.append(1))])
        self.assertTrue(runner.wait(2))
        self.assertEqual(ran, [])
        self.assertEqual(runner.state, "stopped")

    def test_resume_before_start_runs_normally(self):
        runner = TaskRunner()
        ran = []
        runner.pause()
        runner.resume()
        runner.start([("step", lambda: ran.append(1))])
        self.assertTrue(runner.wait(2))
        self.assertEqual(ran, [1])
        self.assertEqual(runner.state, "completed")

    def test_pause_mid_run_blocks_next_step(self):
        first_started = threading.Event()
        release = threading.Event()
        ran = []

        def first():
            first_started.set()
            release.wait(5)

        runner = TaskRunner()
        runner.start([("first", first), ("second", lambda: ran.append("second"))])
        try:
            self.assertTrue(first_started.wait(2))
            runner.pause()
            release.set()
            time.sleep(0.2)
            self.assertEqual(ran, [], "暂停后第二步不应开始")
            self.assertEqual(runner.state, "paused")
            runner.resume()
            self.assertTrue(runner.wait(2))
            self.assertEqual(ran, ["second"])
        finally:
            release.set()
            runner.stop()
            runner.wait(2)


class TestRunnerSubprogress(unittest.TestCase):
    def test_report_subprogress_inside_last_step(self):
        started = threading.Event()
        release = threading.Event()

        def step():
            TaskRunner.report_subprogress(0.5)
            started.set()
            release.wait(5)

        runner = TaskRunner()
        runner.start([("配音（副音轨）", step)])
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(runner.subprogress, 0.5)
            # 单步任务：0.5 基础半步 + 0.5×细进度 = 0.75，而不是旧版固定 0.5
            self.assertAlmostEqual(runner.progress, 0.75, places=3)
            self.assertGreaterEqual(runner.step_elapsed, 0.0)
        finally:
            release.set()
            runner.wait(2)


class TestRunnerSkip(unittest.TestCase):
    def test_skip_task_is_not_an_error(self):
        runner = TaskRunner()
        ran = []

        def asr():
            raise SkipTask("未检测到人声/字幕文本")

        runner.start([("转录（ASR）", asr), ("翻译", lambda: ran.append("x"))])
        self.assertTrue(runner.wait(2))
        self.assertEqual(runner.state, "skipped", runner.error_msg)
        self.assertEqual(runner.skip_reason, "未检测到人声/字幕文本")
        self.assertEqual(ran, [], "跳过后续步骤不应继续执行")
        self.assertTrue(runner.is_done)
        self.assertEqual(runner.progress, 1.0)


if __name__ == "__main__":
    unittest.main()
