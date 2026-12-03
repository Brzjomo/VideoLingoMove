"""配音流程的纯函数测试（不加载 TTS 模型）。"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.dubbing import timeline  # noqa: E402


class TestDubbingHelpers(unittest.TestCase):
    def test_tts_text_adds_punctuation_and_keeps_existing(self):
        self.assertEqual(timeline._tts_text("谢谢轩"), "谢谢轩。")
        self.assertEqual(timeline._tts_text("你好。"), "你好。")
        self.assertEqual(timeline._tts_text("你好，"), "你好。")

    def test_trim_edges_removes_tts_padding(self):
        import tempfile
        import numpy as np
        import soundfile as sf

        sr = 16000
        pad = np.zeros(int(sr * 0.4), dtype=np.float32)
        tone = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(sr * 0.5)) / sr)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw.wav"
            out = Path(tmp) / "trim.wav"
            sf.write(str(raw), np.concatenate([pad, tone, pad]), sr)
            duration = timeline._trim_edges(raw, out, 0.05, 0.08)
            data, _ = sf.read(str(out), dtype="float32")
            self.assertAlmostEqual(duration, 0.5 + 0.05 + 0.08, delta=0.06)
            self.assertAlmostEqual(len(data) / sr, duration, delta=0.02)
            # 开头保留的余量不应再是 0.4s 静音
            self.assertLess(abs(float(data[:int(0.02 * sr)].mean())), 0.01)

    def test_schedule_timing_fits_before_next_subtitle(self):
        groups = [
            {"start": 0.0, "end": 2.0},
            {"start": 2.0, "end": 4.2},
            {"start": 4.2, "end": 5.2},
        ]
        scheduled = timeline._schedule_timing(groups, [1.8, 2.5, 1.0], 1.15, 6.0)
        self.assertEqual(len(scheduled), 3)
        self.assertAlmostEqual(scheduled[0]["start"], 0.0)
        self.assertAlmostEqual(scheduled[1]["start"], 2.0)
        # 第 2 句必须在第 3 句字幕出现前说完，而不是把误差推到后面
        self.assertLessEqual(scheduled[1]["end"], 4.2 + 1e-6)
        self.assertLessEqual(scheduled[1]["ratio"], 1.15)
        self.assertGreater(scheduled[1]["ratio"], 1.0)
        self.assertAlmostEqual(scheduled[2]["start"], scheduled[1]["end"])
        self.assertLessEqual(scheduled[-1]["end"], 6.0 + 1e-6)

    def test_schedule_timing_has_no_fixed_inter_group_gap(self):
        groups = [{"start": float(i), "end": float(i + 1)} for i in range(3)]
        scheduled = timeline._schedule_timing(groups, [1.0, 1.0, 1.0], 1.15, 5.0)
        for previous, current in zip(scheduled, scheduled[1:]):
            self.assertAlmostEqual(current["start"], previous["end"])

    def test_loudness_gain_matches_target_and_clamps(self):
        self.assertAlmostEqual(timeline._loudness_gain(-26.7, -20.9), 5.8, places=3)
        self.assertEqual(timeline._loudness_gain(None, -20.0), 0.0)
        self.assertEqual(timeline._loudness_gain(-40.0, -20.0, max_gain=10.0), 10.0)
        self.assertEqual(timeline._loudness_gain(-10.0, -20.0, max_gain=10.0), -10.0)

    def test_fit_filter_orders_tempo_gain_and_limiter(self):
        chain = timeline._fit_filter(1.1, 4.0)
        self.assertIn("atempo=1.1000", chain)
        self.assertIn("volume=4.00dB", chain)
        self.assertIn("alimiter=", chain)
        self.assertLess(chain.index("atempo"), chain.index("volume"))
        self.assertLess(chain.index("volume"), chain.index("alimiter"))
        self.assertEqual(timeline._fit_filter(1.0, 0.0), "")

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


class TestTrackLayout(unittest.TestCase):
    """配音落位：默认从第 2 轨起找空位，允许替换指定音轨。"""

    def test_auto_appends_after_existing_tracks(self):
        for count, slot in ((0, 1), (1, 2), (2, 3), (3, 4)):
            plan = timeline._plan_track_layout(count, "auto", 2)
            self.assertEqual(plan["slot"], slot, f"{count} 条音轨")
            self.assertFalse(plan["replaces"], f"{count} 条音轨")
            self.assertEqual(plan["mode"], "auto")

    def test_replace_uses_configured_track(self):
        plan = timeline._plan_track_layout(3, "replace", 2)
        self.assertEqual(plan["slot"], 2)
        self.assertTrue(plan["replaces"])
        self.assertEqual(plan["dropped_track"], 2)

    def test_replace_beyond_track_count_appends_with_note(self):
        plan = timeline._plan_track_layout(2, "replace", 5)
        self.assertEqual(plan["slot"], 3)
        self.assertFalse(plan["replaces"])
        self.assertIn("第 5", plan["note"])

    def test_invalid_settings_fall_back(self):
        # 未知模式按自动插入；非法音轨号回退到第 2 轨
        self.assertEqual(timeline._plan_track_layout(2, "nonsense", 2)["slot"], 3)
        self.assertEqual(timeline._plan_track_layout(2, "replace", 0)["slot"], 2)
        self.assertEqual(timeline._plan_track_layout(2, "replace", "x")["slot"], 2)
        self.assertEqual(timeline._plan_track_layout(3, "replace", "2.0")["slot"], 2)
        self.assertEqual(timeline._plan_track_layout(3, "replace", -1)["slot"], 2)
        self.assertTrue(timeline._plan_track_layout(3, "replace", "3")["replaces"])

    def test_stream_order_keeps_originals_in_order(self):
        tracks = [timeline.AudioTrack(number=1), timeline.AudioTrack(number=2)]
        order = timeline._plan_stream_order(tracks, {"slot": 3, "replaces": False})
        self.assertEqual([item["source"] for item in order],
                         ["original", "original", "dub"])
        self.assertEqual([item["track"].number for item in order if item["track"]],
                         [1, 2])

    def test_stream_order_replaces_middle_track(self):
        tracks = [timeline.AudioTrack(number=number) for number in (1, 2, 3)]
        order = timeline._plan_stream_order(tracks, {"slot": 2, "replaces": True})
        self.assertEqual([item["source"] for item in order],
                         ["original", "dub", "original"])
        self.assertEqual([item["track"].number for item in order if item["track"]],
                         [1, 3])


class TestMuxCommand(unittest.TestCase):
    """混流命令：配音标记落在真正的配音输出轨上，原音轨元数据不串轨。"""

    @staticmethod
    def _maps(cmd):
        return [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "-map"]

    def _build(self, tracks, mode="auto", replace_track=2, copy_audio=True):
        plan = timeline._plan_track_layout(len(tracks), mode, replace_track)
        return timeline._mux_command(Path("in.mp4"), Path("dub.wav"),
                                     Path("out.mp4"), tracks, plan, copy_audio)

    def test_maps_append_dub_after_two_originals(self):
        tracks = [
            timeline.AudioTrack(number=1, codec="aac", language="jpn", default=True),
            timeline.AudioTrack(number=2, codec="aac", language="eng"),
        ]
        cmd = self._build(tracks)
        self.assertEqual(self._maps(cmd),
                         ["0:v:0?", "0:a:0", "0:a:1", "1:a:0"])
        # 第 3 条输出音轨是配音：AAC + 名字 + 非默认
        self.assertEqual(cmd[cmd.index("-c:a:2") + 1], "aac")
        self.assertIn("handler_name=中文配音", cmd)
        self.assertIn("language=zho", cmd)
        self.assertEqual(cmd[cmd.index("-disposition:a:2") + 1], "0")
        # 原第 2 轨仍是 eng，不能被写成配音
        self.assertEqual(cmd[cmd.index("-metadata:s:a:1") + 1], "language=eng")
        self.assertEqual(cmd[cmd.index("-disposition:a:1") + 1], "0")
        # 原音为 AAC 时直接 copy，不二次损失
        self.assertEqual(cmd[cmd.index("-c:a:0") + 1], "copy")

    def test_replace_middle_track_drops_only_that_track(self):
        tracks = [timeline.AudioTrack(number=1, codec="aac", language="jpn", default=True),
                  timeline.AudioTrack(number=2, codec="aac", language="eng"),
                  timeline.AudioTrack(number=3, codec="aac", language="kor")]
        cmd = self._build(tracks, "replace", 2)
        self.assertEqual(self._maps(cmd),
                         ["0:v:0?", "0:a:0", "1:a:0", "0:a:2"])
        self.assertEqual(cmd[cmd.index("-disposition:a:1") + 1], "0")
        self.assertEqual(cmd[cmd.index("-metadata:s:a:2") + 1], "language=kor")

    def test_pcm_original_is_reencoded_to_aac(self):
        tracks = [timeline.AudioTrack(number=1, codec="pcm_s16le", default=True)]
        cmd = self._build(tracks)
        self.assertEqual(cmd[cmd.index("-c:a:0") + 1], "aac")

    def test_replace_first_track_makes_dub_default(self):
        tracks = [timeline.AudioTrack(number=1, codec="aac", default=True)]
        cmd = self._build(tracks, "replace", 1)
        self.assertEqual(self._maps(cmd), ["0:v:0?", "1:a:0"])
        self.assertEqual(cmd[cmd.index("-disposition:a:0") + 1], "default")
        self.assertIn("handler_name=中文配音", cmd)


class TestSubtitleInput(unittest.TestCase):
    def _write(self, path, body):
        path.write_text(f"1\n00:00:01,000 --> 00:00:02,500\n{body}\n", encoding="utf-8")

    def test_srt_layouts(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trans = root / "details" / "trans.srt"
            trans_src = root / "details" / "trans_src.srt"
            src_trans = root / "details" / "src_trans.srt"
            for path in (trans, trans_src, src_trans):
                path.parent.mkdir(parents=True, exist_ok=True)
            self._write(trans, "你好")
            self._write(trans_src, "你好\nHello")
            self._write(src_trans, "Hello\n你好")
            self.assertEqual(timeline.load_subtitle_rows(trans)[0]["Translation"], "你好")
            self.assertEqual(timeline.load_subtitle_rows(trans_src)[0]["Source"], "Hello")
            self.assertEqual(timeline.load_subtitle_rows(trans_src)[0]["Translation"], "你好")
            self.assertEqual(timeline.load_subtitle_rows(src_trans)[0]["Source"], "Hello")
            self.assertEqual(timeline.load_subtitle_rows(src_trans)[0]["Translation"], "你好")

    def test_archived_top_level_srt_is_bilingual(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "result"
            root.mkdir()
            top = root / "视频名.srt"
            self._write(top, "译文\nSource")
            rows = timeline.load_subtitle_rows(top)
            self.assertEqual(rows[0]["Translation"], "译文")
            self.assertEqual(rows[0]["Source"], "Source")

    def test_table_roundtrip(self):
        import tempfile

        rows = [{"Source": "Hi", "Translation": "你好",
                 "start": 1.0, "end": 2.5}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "table.xlsx"
            timeline.write_subtitle_table(rows, path)
            loaded = timeline.load_subtitle_rows(path)
            self.assertEqual(loaded[0]["Translation"], "你好")
            self.assertAlmostEqual(loaded[0]["start"], 1.0)

    def test_candidates_prefer_newest(self):
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "result"
            details = root / "details"
            details.mkdir(parents=True)
            old = details / "trans.srt"
            new = root / "视频名.srt"
            self._write(old, "旧")
            time.sleep(0.02)
            self._write(new, "新\nNew")
            candidates = timeline.subtitle_candidates(root)
            self.assertEqual(candidates[0]["path"], new)
            self.assertEqual(candidates[0]["layout"], "trans_src")

    def test_default_subtitle_prefers_trans_srt(self):
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "result"
            details = root / "details"
            details.mkdir(parents=True)
            trans = details / "trans.srt"
            self._write(trans, "默认译文")
            time.sleep(0.02)
            (root / "视频名.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\n更新译文\nNew\n", encoding="utf-8")
            default = timeline.default_subtitle(root)
            self.assertEqual(default["path"], trans)
            self.assertEqual(default["layout"], "trans")

    def test_tts_manifest_roundtrip_and_voice_guard(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clips").mkdir()
            (root / "clips" / "abc.wav").write_bytes(b"wav")
            key = timeline._tts_cache_key("你好", "voice")
            entry = {"key": key, "text": "你好", "clip": "abc.wav", "duration": 1.2}
            timeline._save_tts_manifest(root, "voice", {key: entry})
            loaded = timeline._load_tts_manifest(root, "voice")
            self.assertEqual(loaded[key]["clip"], "abc.wav")
            self.assertEqual(timeline._load_tts_manifest(root, "other-voice"), {})


if __name__ == "__main__":
    unittest.main()
