"""`llm_sentence_split` 必须对所有模式生效（关闭=零 LLM 断句）。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import config_utils  # noqa: E402


class TestLlmSplitToggle(unittest.TestCase):
    def _resolve(self, value):
        with mock.patch.object(config_utils, "load_key", return_value=value):
            return config_utils.use_llm_sentence_split()

    def test_off_means_off_in_translation_mode(self):
        with mock.patch.object(config_utils, "load_key",
                               side_effect=lambda key: {"llm_sentence_split": False,
                                                        "transcription_only": False}[key]):
            self.assertFalse(config_utils.use_llm_sentence_split())

    def test_on_means_on(self):
        self.assertTrue(self._resolve(True))

    def test_missing_key_defaults_on(self):
        def missing(key):
            raise KeyError(key)

        with mock.patch.object(config_utils, "load_key", side_effect=missing):
            self.assertTrue(config_utils.use_llm_sentence_split())


if __name__ == "__main__":
    unittest.main()
