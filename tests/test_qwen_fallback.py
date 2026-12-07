"""Qwen 语言不符时自动改用 auto 重试（韩语音频误选中文的回归）。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import qwen_asr  # noqa: E402


class TestQwenLanguageFallback(unittest.TestCase):
    def test_mismatch_retries_once_with_auto_and_updates_config(self):
        error = ValueError("Qwen3-ASR output for 0-10s: the selected recognition language "
                           "(Chinese) may not match the audio (Hangul)")
        with mock.patch.object(qwen_asr, "load_key", return_value="zh"), \
                mock.patch.object(qwen_asr, "_transcribe_once",
                                  side_effect=[error, {"language": "ko", "segments": []}]) as once, \
                mock.patch("core.config_utils.update_key") as update:
            result = qwen_asr.transcribe_audio("raw", "vocal", 0, 10)
        self.assertEqual(result["language"], "ko")
        self.assertEqual(once.call_count, 2)
        self.assertEqual(once.call_args_list[1].args[-1], "auto")
        update.assert_called_once_with("whisper.language", "auto", add_missing=True)

    def test_other_errors_are_not_retried(self):
        with mock.patch.object(qwen_asr, "load_key", return_value="zh"), \
                mock.patch.object(qwen_asr, "_transcribe_once",
                                  side_effect=ValueError("boom")) as once, \
                mock.patch("core.config_utils.update_key") as update:
            with self.assertRaises(ValueError):
                qwen_asr.transcribe_audio("raw", "vocal", 0, 10)
        self.assertEqual(once.call_count, 1)
        update.assert_not_called()


class TestQwenRepetitionDetection(unittest.TestCase):
    """整块复读（同一批句子循环多遍）要被判为退化，触发 60s 窗口重试。"""

    BLOCK = [
        "So I'm also playing around this veins layer that's here.",
        "So I'm changing the scale and orientation of those.",
        "To get some free nicks in my wood, which I think is really cool.",
        "So that's an awesome thing that I just found in the smart material.",
        "All right, turn my wood rough back on, seeing how they play together.",
        "Creating a new fill layer inside my wood folder for the grout.",
        "So for this to show up inside of my wood folder, I add a color selection.",
        "Then I have to make sure that my grout within that folder is masked correctly.",
        "So to do that, I'll again add a black mask and a color selection.",
    ]

    def test_long_block_loop_is_flagged(self):
        text = " ".join(self.BLOCK * 7)
        self.assertGreaterEqual(qwen_asr.repeated_sentence_share(text), 0.5)
        self.assertTrue(qwen_asr.is_repetitive(text))
        reason = qwen_asr.degeneration(text)
        self.assertIsNotNone(reason)
        self.assertIn("repeats", reason)

    def test_normal_transcript_is_not_flagged(self):
        text = " ".join(
            f"This is sentence number {index} about texturing a character in Substance Painter."
            for index in range(60))
        self.assertEqual(qwen_asr.repeated_sentence_share(text), 0.0)
        self.assertFalse(qwen_asr.is_repetitive(text))
        self.assertIsNone(qwen_asr.degeneration(text))

    def test_sentence_repeated_twice_is_still_normal(self):
        text = ("This is a normal sentence about the material. "
                "It is repeated once more below. "
                "This is a normal sentence about the material. "
                "Then we continue with completely different content about painting.")
        self.assertLess(qwen_asr.repeated_sentence_share(text), 0.5)
        self.assertFalse(qwen_asr.is_repetitive(text))


if __name__ == "__main__":
    unittest.main()
