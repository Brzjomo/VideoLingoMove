"""配音流程的纯函数测试（不加载 TTS 模型）。"""

import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.dubbing import timeline  # noqa: E402


class TestDubbingHelpers(unittest.TestCase):
    def test_tts_text_adds_punctuation_and_keeps_existing(self):
        self.assertEqual(timeline._tts_text("谢谢轩"), "谢谢轩。")
        self.assertEqual(timeline._tts_text("你好。"), "你好。")
        self.assertEqual(timeline._tts_text("你好，"), "你好。")

    def test_preset_voice_reads_user_added_entry(self):
        import json
        import tempfile
        from pathlib import Path
        from core.dubbing import reference

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            preset_dir = repo / "data" / "voice_presets"
            audio_dir = preset_dir / "voice_audio"
            audio_dir.mkdir(parents=True)
            wav = audio_dir / "custom.wav"
            wav.write_bytes(b"RIFF")
            (preset_dir / "voice_prompts.json").write_text(
                json.dumps({"custom": {"text": "测试音色。", "audio": "voice_audio/custom.wav"}},
                           ensure_ascii=False), encoding="utf-8")
            path, text = reference.extract_reference(
                Path("unused.mp4"), repo / "out", repo=str(repo),
                voice_mode="preset", preset="custom")
            self.assertEqual(path, wav)
            self.assertEqual(text, "测试音色。")

    def test_studio_upload_is_listed_and_resolved(self):
        import json
        import tempfile
        from pathlib import Path
        from core.dubbing import reference

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            uploads = repo / "studio" / "data" / "uploads"
            uploads.mkdir(parents=True)
            wav = uploads / "up_test.wav"
            wav.write_bytes(b"RIFF")
            (uploads / "index.json").write_text(json.dumps([{
                "id": "up_test", "name": "臭企鹅", "file": "up_test.wav",
                "transcript": "异环被称为前瞻神游。",
            }], ensure_ascii=False), encoding="utf-8")
            presets = reference.list_voice_presets(str(repo))
            self.assertEqual(presets[0]["id"], "studio:up_test")
            self.assertEqual(presets[0]["name"], "臭企鹅（Studio）")
            path, text = reference.extract_reference(
                Path("unused.mp4"), repo / "out", repo=str(repo),
                voice_mode="preset", preset="studio:up_test")
            self.assertEqual(path, wav)
            self.assertEqual(text, "异环被称为前瞻神游。")

    def test_builtin_catalog_voices_are_loaded(self):
        import tempfile
        from pathlib import Path
        from core.dubbing import reference

        with tempfile.TemporaryDirectory() as tmp:
            studio = Path(tmp) / "studio"
            studio.mkdir()
            (studio / "catalog.py").write_text(
                "BUILTIN_VOICES = [{'id': '灵小柔', 'name': '灵小柔', 'en': 'Ling Xiaorou'}]\n",
                encoding="utf-8")
            voices = reference.list_builtin_voices(tmp)
            self.assertEqual(len(voices), 1)
            self.assertEqual(voices[0]["id"], "builtin:灵小柔")
            self.assertEqual(voices[0]["task"], "IP")
            self.assertEqual(voices[0]["ip"], "灵小柔")

    def test_group_rows_does_not_cross_long_group(self):
        rows = [
            {"Source": "a", "Translation": "第一句", "start": 0.0, "end": 1.0},
            {"Source": "b", "Translation": "第二句", "start": 1.1, "end": 2.0},
            {"Source": "c", "Translation": "第三句", "start": 9.0, "end": 10.0},
        ]
        groups = timeline._group_rows(rows, max_gap=0.35, max_seconds=12.0)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]["Translation"], "第一句，第二句")


if __name__ == "__main__":
    unittest.main()
