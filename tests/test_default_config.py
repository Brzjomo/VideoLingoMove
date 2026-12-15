"""出厂默认值：自动识别语言、LLM 断句、整段翻译、配音副音轨、纯译文字幕回拷、跳过已有字幕。"""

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
        # v4.3.24 起的出厂默认（与设置页截图一致）
        self.assertTrue(data["subtitle"]["copy_to_source_dir"])
        self.assertEqual(data["subtitle"]["copy_to_source_which"], "trans")
        self.assertTrue(data["subtitle"].get("skip_if_source_has_subtitle"))
        self.assertTrue(data["translation"]["utterance_mode"])
        self.assertEqual(data["api"]["on_insufficient_balance"], "pause")
        self.assertTrue(data["dubbing"]["enabled"])
        self.assertEqual(str(data["resolution"]), "0x0")


if __name__ == "__main__":
    unittest.main()
