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


if __name__ == "__main__":
    unittest.main()
