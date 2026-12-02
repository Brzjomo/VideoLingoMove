"""整段翻译模式的基础纯函数测试（不调用 LLM）。"""

import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import utterance_mode as um  # noqa: E402


class TestUtteranceRows(unittest.TestCase):
    def test_build_rows_proportional_and_monotonic(self):
        text = "これは最初の文です。これは二番目の文です。"
        words = [{"word": ch, "start": 10.0 + i * 0.1, "end": 10.0 + (i + 1) * 0.1}
                 for i, ch in enumerate(text) if not ch.isspace()]
        utterances = [{
            "id": 0, "text": text, "translation": "这是第一句。这是第二句。",
            "start": 10.0, "end": 20.0, "words": words,
        }]
        limits = types.SimpleNamespace(tr_limit=8.0)
        with mock.patch.object(um, "_semantic_split", return_value=["这是第一句。", "这是第二句。"]):
            rows = um._build_rows(utterances, limits)
        self.assertEqual(len(rows), 2)
        self.assertGreaterEqual(rows[0]["start"], 10.0)
        self.assertLessEqual(rows[-1]["end"], 20.0)
        self.assertGreaterEqual(rows[1]["start"], rows[0]["end"])
        self.assertTrue(all(row["end"] > row["start"] for row in rows))

    def test_deterministic_lines_respects_punctuation(self):
        lines = um._deterministic_lines("第一句。第二句。第三句。", 8.0)
        self.assertGreater(len(lines), 1)
        self.assertEqual("".join(lines), "第一句。第二句。第三句。")

    def test_many_target_lines_never_duplicate_full_source(self):
        source = "あいうえおかきくけこ"
        words = [{"word": ch, "start": float(i), "end": float(i) + 1}
                 for i, ch in enumerate(source)]
        utterances = [{"id": 0, "text": source, "translation": "译" * 30,
                       "start": 0.0, "end": 10.0, "words": words}]
        limits = types.SimpleNamespace(tr_limit=1.0)
        with mock.patch.object(um, "_semantic_split", return_value=["译" * 2] * 15):
            rows = um._build_rows(utterances, limits)
        self.assertEqual(len(rows), 15)
        self.assertTrue(all(row["Source"] != source for row in rows))
        self.assertTrue(all(len(row["Source"]) <= 2 for row in rows))

    def test_short_cue_merges_into_next(self):
        rows = [
            {"Source": "a", "Translation": "我是Jay。", "start": 0.0, "end": 0.24},
            {"Source": "b", "Translation": "我将担任你们的讲师。", "start": 0.24, "end": 6.0},
        ]
        merged = um._merge_short_cues(rows, types.SimpleNamespace(tr_limit=60.0))
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["Translation"], "我是Jay。我将担任你们的讲师。")
        self.assertEqual(merged[0]["start"], 0.0)
        self.assertEqual(merged[0]["end"], 6.0)

    def test_time_format(self):
        self.assertEqual(um._fmt_time(65.5), "00:01:05,500")


if __name__ == "__main__":
    unittest.main()
