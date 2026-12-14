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


class TestCancelCheckpoints(unittest.TestCase):
    """步骤内部的 check_cancel() 检查点：暂停要真的停住，停止要能脱身。

    配音（TTS）以前整段循环没有检查点，点暂停只会改界面状态、TTS 继续合成到
    整段结束；这里的语义就是修复后的契约。
    """

    def test_pause_inside_step_blocks_and_resume_continues(self):
        import easy_util as eu

        ticks = []
        started = threading.Event()
        finished = threading.Event()

        def step():
            for index in range(200):
                eu.check_cancel()
                ticks.append(index)
                started.set()
                time.sleep(0.01)
            finished.set()

        runner = TaskRunner()
        runner.start([("配音（副音轨）", step)])
        try:
            self.assertTrue(started.wait(2))
            runner.pause()
            time.sleep(0.2)
            frozen = len(ticks)
            self.assertEqual(runner.state, "paused")
            time.sleep(0.2)
            self.assertEqual(len(ticks), frozen, "暂停后步骤内部循环必须停住")
            runner.resume()
            self.assertTrue(finished.wait(10))
            self.assertTrue(runner.wait(5))
            self.assertEqual(runner.state, "completed")
            self.assertGreater(len(ticks), frozen)
        finally:
            runner.stop()
            runner.wait(2)

    def test_stop_inside_step_stops_runner(self):
        import easy_util as eu

        ticks = []
        started = threading.Event()

        def step():
            for index in range(1000):
                eu.check_cancel()
                ticks.append(index)
                started.set()
                time.sleep(0.01)

        runner = TaskRunner()
        runner.start([("配音（副音轨）", step)])
        try:
            self.assertTrue(started.wait(2))
            runner.stop()
            self.assertTrue(runner.wait(5))
            self.assertEqual(runner.state, "stopped")
            count = len(ticks)
            time.sleep(0.1)
            self.assertEqual(len(ticks), count, "停止后不应继续合成")
        finally:
            runner.stop()
            runner.wait(2)

    def test_resume_count_increments_on_resume_and_resets(self):
        import easy_util as eu

        self.assertEqual(TaskRunner.current_resume_count(), 0)
        counts = []
        step_entered = threading.Event()
        allow_tick = threading.Event()

        def step():
            counts.append(TaskRunner.current_resume_count())
            step_entered.set()
            while len(counts) < 3:
                allow_tick.wait(2)
                eu.check_cancel()
                counts.append(TaskRunner.current_resume_count())
                allow_tick.clear()

        runner = TaskRunner()
        runner.start([("配音（副音轨）", step)])
        try:
            self.assertTrue(step_entered.wait(2))
            self.assertEqual(counts[0], 0)

            runner.pause()
            allow_tick.set()
            time.sleep(0.1)
            runner.resume()
            time.sleep(0.1)
            self.assertEqual(counts[-1], 1)

            runner.pause()
            allow_tick.set()
            time.sleep(0.1)
            runner.resume()
            self.assertTrue(runner.wait(3))
            self.assertEqual(counts, [0, 1, 2])
        finally:
            allow_tick.set()
            runner.stop()
            runner.wait(2)

        runner.reset()
        self.assertEqual(runner._resume_count, 0)  # noqa: SLF001
        seen_after_reset = []
        runner.start([("step", lambda: seen_after_reset.append(TaskRunner.current_resume_count()))])
        self.assertTrue(runner.wait(2))
        self.assertEqual(seen_after_reset, [0])


if __name__ == "__main__":
    unittest.main()
