"""整段翻译模式的基础纯函数测试（不调用 LLM）。"""

import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import utterance_mode as um  # noqa: E402


def _words(text, start=10.0, step=0.2):
    """按空格切词并给每个词递增时间；标点留在词尾（模拟 ASR）。"""
    result = []
    clock = start
    for token in text.split():
        result.append({"word": token, "start": clock, "end": clock + step})
        clock += step
    return result


class TestSentenceUnits(unittest.TestCase):
    def test_sentence_spans_split_cjk_without_spaces(self):
        text = "これは最初の文です。これは二番目の文です。"
        spans = um._sentence_spans(text)
        self.assertEqual(len(spans), 2)
        self.assertEqual(text[spans[0][0]:spans[0][1]], "これは最初の文です。")
        self.assertEqual(text[spans[1][0]:spans[1][1]], "これは二番目の文です。")

    def test_units_use_real_word_times(self):
        text = "Hello world. Second sentence here."
        words = _words(text)
        utterance = {"id": 0, "text": text, "start": 10.0, "end": 11.0, "words": words}
        units = um._utterance_units(utterance)
        self.assertEqual(len(units), 2)
        self.assertEqual(units[0]["text"], "Hello world.")
        self.assertAlmostEqual(units[0]["start"], words[0]["start"])
        self.assertAlmostEqual(units[0]["end"], words[1]["end"])
        self.assertEqual(units[1]["text"], "Second sentence here.")
        self.assertAlmostEqual(units[1]["start"], words[2]["start"])
        self.assertAlmostEqual(units[1]["end"], words[4]["end"])

    def test_long_sentence_is_split_at_clauses(self):
        sentence = "，".join(["这是一个很长的从句" * 4] * 12) + "。"
        utterance = {"id": 0, "text": sentence, "start": 0.0, "end": 30.0, "words": []}
        units = um._utterance_units(utterance)
        self.assertGreater(len(units), 1)
        self.assertTrue(all(len(unit["text"]) <= um.SENTENCE_MAX_CHARS for unit in units))
        self.assertEqual(um._fold("".join(unit["text"] for unit in units)),
                         um._fold(sentence))
        for previous, current in zip(units, units[1:]):
            self.assertGreaterEqual(current["start"], previous["start"])
            self.assertLessEqual(current["end"], 30.0 + 1e-6)

    def test_group_units_respects_char_and_count_limits(self):
        units = [{"text": "x" * 100} for _ in range(15)]
        groups = um._group_units(units)
        self.assertEqual([len(group) for group in groups], [12, 3])
        self.assertTrue(all(sum(len(unit["text"]) for unit in group) <= um.CALL_MAX_CHARS
                            for group in groups))


class TestDegenerateWordTimes(unittest.TestCase):
    """对齐器把整段词压到同一时间戳时，字幕时长要按文本重新分配。"""

    def test_collapsed_word_times_are_redistributed_by_text(self):
        text = " ".join(f"Sentence number {index} is right here." for index in range(12))
        words = [{"word": token, "start": 100.0, "end": 100.0} for token in text.split()]
        utterance = {"id": 7, "text": text, "start": 100.0, "end": 160.0,
                     "words": words}
        units = um._utterance_units(utterance)
        self.assertEqual(len(units), 12)
        self.assertAlmostEqual(units[0]["start"], 100.0, places=3)
        self.assertAlmostEqual(units[-1]["end"], 160.0, places=3)
        durations = [unit["end"] - unit["start"] for unit in units]
        self.assertGreater(min(durations), 3.0)  # 60s / 12 句 ≈ 5s
        self.assertAlmostEqual(sum(durations), 60.0, places=2)
        for previous, current in zip(units, units[1:]):
            self.assertLessEqual(current["start"], current["end"])
            self.assertAlmostEqual(current["start"], previous["end"], places=3)

    def test_normal_word_times_are_not_retimed(self):
        text = "Hello world. Second sentence here."
        words = _words(text)
        utterance = {"id": 0, "text": text, "start": 10.0, "end": 11.0, "words": words}
        units = um._utterance_units(utterance)
        self.assertAlmostEqual(units[0]["start"], words[0]["start"])
        self.assertAlmostEqual(units[0]["end"], words[1]["end"])


class TestTranslateFallback(unittest.TestCase):
    def test_batch_failure_splits_recursively(self):
        units = [{"text": f"sentence {index}"} for index in range(4)]

        def fake_batch(group, previous, target_language, terminology):
            if len(group) > 1:
                raise RuntimeError("truncated")
            return [f"译:{group[0]['text']}"]

        with mock.patch.object(um, "_translate_batch", side_effect=fake_batch):
            translations = um._translate_group(units, None, "简体中文", "")
        self.assertEqual(translations,
                         [f"译:{unit['text']}" for unit in units])

    def test_single_unit_falls_back_to_plain_text(self):
        units = [{"text": "only one sentence"}]

        def fail_batch(*args, **kwargs):
            raise RuntimeError("json broken")

        with mock.patch.object(um, "_translate_batch", side_effect=fail_batch), \
                mock.patch.object(um, "_translate_plain", return_value="唯一的一句"):
            translations = um._translate_group(units, None, "简体中文", "")
        self.assertEqual(translations, ["唯一的一句"])

    def test_translate_one_attaches_units(self):
        utterance = {"id": 0, "text": "One. Two.", "start": 0.0, "end": 2.0,
                     "words": _words("One. Two.", start=0.0, step=0.5)}
        with mock.patch.object(um, "_translate_units", return_value=["一", "二"]):
            result = um._translate_one(utterance, "简体中文", "")
        self.assertEqual([unit["translation"] for unit in result["units"]], ["一", "二"])
        self.assertEqual(result["translation"], "一二")


class TestRows(unittest.TestCase):
    def test_build_rows_keeps_unit_time_range(self):
        units = [
            {"text": "First source sentence.", "translation": "第一句译文，比较长需要切分。",
             "start": 10.0, "end": 12.0},
            {"text": "Second source sentence.", "translation": "第二句。",
             "start": 13.0, "end": 14.5},
        ]
        rows = um._build_rows([{"units": units}], types.SimpleNamespace(tr_limit=6.0))
        self.assertGreater(len(rows), 2)
        self.assertGreaterEqual(rows[0]["start"], 10.0 - 1e-6)
        self.assertLessEqual(rows[-1]["end"], 14.5 + 1e-6)
        for previous, current in zip(rows, rows[1:]):
            self.assertGreaterEqual(current["start"], previous["end"] - 1e-6)
        self.assertTrue(all(row["end"] > row["start"] for row in rows))
        self.assertTrue(all(row["Source"] for row in rows))

    def test_legacy_utterance_translation_still_renders(self):
        utterance = {"id": 0, "text": "abcdef", "start": 0.0, "end": 3.0,
                     "translation": "旧版译文。"}
        rows = um._build_rows([utterance], types.SimpleNamespace(tr_limit=60.0))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Translation"], "旧版译文。")
        self.assertAlmostEqual(rows[0]["start"], 0.0)
        self.assertAlmostEqual(rows[0]["end"], 3.0)

    def test_deterministic_lines_respects_punctuation(self):
        lines = um._deterministic_lines("第一句。第二句。第三句。", 8.0)
        self.assertGreater(len(lines), 1)
        self.assertEqual("".join(lines), "第一句。第二句。第三句。")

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
