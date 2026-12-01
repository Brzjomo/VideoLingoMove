"""出厂默认值：识别语言 auto，只开 LLM 断句优化。"""

import os
import sys
import unittest
from pathlib import Path

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class TestDefaultConfig(unittest.TestCase):
    def test_example_defaults(self):
        data = YAML().load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(data["whisper"]["language"], "auto")
        self.assertEqual(data["whisper"].get("detected_language"), "")
        self.assertEqual(data["asr"]["backend"], "auto")
        self.assertFalse(data["transcription_only"])
        self.assertTrue(data["llm_sentence_split"])
        self.assertFalse(data["subtitle"]["polish_translation"])
        self.assertFalse(data["subtitle"]["copy_to_source_dir"])
        self.assertEqual(data["subtitle"]["copy_to_source_which"], "trans_src")
        self.assertEqual(str(data["resolution"]), "0x0")


if __name__ == "__main__":
    unittest.main()
