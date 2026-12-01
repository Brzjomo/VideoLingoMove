"""整块翻译失败时拆半重试，且不能吞掉 StopTask。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import step4_2_translate_all as s4  # noqa: E402
from core.task_runner import StopTask  # noqa: E402


class TestTranslateFallback(unittest.TestCase):
    def setUp(self):
        self.patches = [
            mock.patch.object(s4, "search_things_to_note_in_prompt", return_value=""),
            mock.patch.object(s4, "get_previous_content", return_value=None),
            mock.patch.object(s4, "get_after_content", return_value=None),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def test_splits_chunk_in_half_and_merges_order(self):
        calls = []

        def fake_translate(text, *args):
            calls.append(text)
            if len(calls) == 1:
                raise ValueError("truncated")
            return (f"T{len(calls)}", f"E{len(calls)}")

        with mock.patch.object(s4, "translate_lines", side_effect=fake_translate):
            index, english, translation = s4.translate_chunk(
                "a\nb\nc\nd", ["chunk"], "theme", 0)
        self.assertEqual(index, 0)
        self.assertEqual(calls[0], "a\nb\nc\nd")
        self.assertEqual(calls[1], "a\nb")
        self.assertEqual(calls[2], "c\nd")
        self.assertEqual(translation, "T2\nT3")
        self.assertEqual(english, "E2\nE3")

    def test_stop_task_is_not_swallowed(self):
        with mock.patch.object(s4, "translate_lines", side_effect=StopTask()):
            with self.assertRaises(StopTask):
                s4.translate_chunk("a\nb", ["chunk"], "theme", 0)

    def test_single_line_gives_up_without_infinite_split(self):
        with mock.patch.object(s4, "translate_lines", side_effect=ValueError("bad")):
            with self.assertRaises(ValueError):
                s4.translate_chunk("a", ["chunk"], "theme", 0)


if __name__ == "__main__":
    unittest.main()
