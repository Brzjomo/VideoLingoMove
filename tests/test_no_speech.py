"""纯音乐/静音视频：ASR 空结果应走「已跳过」，而不是 KeyError 失败。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.task_runner import SkipTask, TaskRunner  # noqa: E402


class TestSegmentsHaveText(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 这个模块会 import torch/whisperx，放到类级别只加载一次。
        from core import step2_asr

        cls.step2 = step2_asr

    def test_empty_segments_have_no_text(self):
        self.assertFalse(self.step2._segments_have_text([]))
        self.assertFalse(self.step2._segments_have_text([{}]))
        self.assertFalse(self.step2._segments_have_text(
            [{"start": 0, "end": 1, "words": []}]))
        self.assertFalse(self.step2._segments_have_text(
            [{"text": "   ", "words": [{"word": " "}]}]))

    def test_text_or_words_count_as_speech(self):
        self.assertTrue(self.step2._segments_have_text([{"text": "hello"}]))
        self.assertTrue(self.step2._segments_have_text(
            [{"words": [{"word": "你好"}]}]))


class TestSkipTaskPropagation(unittest.TestCase):
    def test_task_runner_marks_skip(self):
        runner = TaskRunner()
        runner.start([("转录（ASR）", lambda: (_ for _ in ()).throw(
            SkipTask("未检测到人声/字幕文本（可能是纯音乐或静音）")))])
        self.assertTrue(runner.wait(2))
        self.assertEqual(runner.state, "skipped")
        self.assertIn("未检测到人声", runner.skip_reason)


if __name__ == "__main__":
    unittest.main()
