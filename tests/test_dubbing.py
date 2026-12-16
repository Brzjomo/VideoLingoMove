"""配音流程的纯函数测试（不加载 TTS 模型）。"""

import os
import shutil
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

    def test_assemble_pads_trailing_silence_to_min_duration(self):
        import tempfile
        import numpy as np
        import soundfile as sf

        sr = 16000
        tone = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(sr * 0.5)) / sr)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = root / "clip.wav"
            out = root / "dub.wav"
            sf.write(str(clip), tone, sr)
            duration = timeline._assemble(
                [{"start": 0.0, "end": 0.5, "audio": str(clip)}],
                sr,
                out,
                min_duration=5.0,
            )
            data, read_sr = sf.read(str(out), dtype="float32")
            self.assertEqual(read_sr, sr)
            self.assertGreaterEqual(duration, 5.0)
            self.assertGreaterEqual(len(data) / sr, 5.0)
            self.assertTrue(np.all(data[int(1.0 * sr):] == 0.0))

    def test_assemble_does_not_truncate_when_speech_exceeds_min_duration(self):
        import tempfile
        import numpy as np
        import soundfile as sf

        sr = 16000
        tone = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(sr * 0.8)) / sr)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = root / "clip.wav"
            out = root / "dub.wav"
            sf.write(str(clip), tone, sr)
            duration = timeline._assemble(
                [{"start": 0.0, "end": 0.8, "audio": str(clip)}],
                sr,
                out,
                min_duration=0.3,
            )
            data, _ = sf.read(str(out), dtype="float32")
            self.assertGreaterEqual(duration, 1.0)
            self.assertGreaterEqual(len(data) / sr, 1.0)


class TestLoudnessNormalization(unittest.TestCase):
    """标准响度：默认不参考原音轨；短句不能被 ebur128 的绝对门限抬到 +15dB。"""

    def test_mode_mapping_and_legacy_switch(self):
        self.assertEqual(timeline._resolve_loudness_mode("standard", None), "standard")
        self.assertEqual(timeline._resolve_loudness_mode("source", None), "source")
        self.assertEqual(timeline._resolve_loudness_mode("match_source", None), "source")
        self.assertEqual(timeline._resolve_loudness_mode("OFF", None), "off")
        # 旧配置只有 normalize_loudness：true→standard、false→off
        self.assertEqual(timeline._resolve_loudness_mode("", True), "standard")
        self.assertEqual(timeline._resolve_loudness_mode(None, False), "off")
        # 新键优先于旧键；新键非法时也按旧键映射
        self.assertEqual(timeline._resolve_loudness_mode("off", True), "off")
        self.assertEqual(timeline._resolve_loudness_mode("nonsense", True), "standard")
        self.assertEqual(timeline._resolve_loudness_mode(None, None), "standard")

    def test_target_is_clamped_and_garbage_returns_none(self):
        self.assertEqual(timeline._clamp_loudness_target("-16"), -16.0)
        self.assertEqual(timeline._clamp_loudness_target(-40), -30.0)
        self.assertEqual(timeline._clamp_loudness_target(-5), -14.0)
        self.assertIsNone(timeline._clamp_loudness_target(None))
        self.assertIsNone(timeline._clamp_loudness_target("auto"))
        self.assertIsNone(timeline._clamp_loudness_target(float("nan")))

    def test_loudness_target_by_mode(self):
        # standard：只看配置值，默认 -16，绝不参考原音轨
        self.assertEqual(timeline._loudness_target("standard", None, -10.0), -16.0)
        self.assertEqual(timeline._loudness_target("standard", -20.0, -10.0), -20.0)
        # source：用原音轨测量值；配置值被忽略（设置页此时禁用了目标响度）
        self.assertEqual(timeline._loudness_target("source", -20.0, -22.4), -22.4)
        # 原音轨测不到（None）或读到绝对门限：退回标准响度
        self.assertEqual(timeline._loudness_target("source", -20.0, None), -16.0)
        self.assertEqual(timeline._loudness_target("source", None, -70.0), -16.0)
        self.assertIsNone(timeline._loudness_target("off", -20.0, -22.0))

    def test_default_standard_target_is_minus_16_lufs(self):
        self.assertEqual(timeline.STANDARD_LUFS, -16.0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg 测响度")
    def test_short_clip_is_loop_measured_instead_of_absolute_gate(self):
        """0.2s 片段直接测会得到 -70 LUFS（绝对门限）；循环补齐后应测到真实电平。"""
        import tempfile

        import numpy as np
        import soundfile as sf

        sample_rate = 16000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tone = (0.3 * np.sin(2 * np.pi * 440
                                 * np.arange(2 * sample_rate) / sample_rate)).astype(np.float32)
            long_clip = root / "long.wav"
            short_clip = root / "short.wav"
            sf.write(str(long_clip), tone, sample_rate)
            sf.write(str(short_clip), tone[:int(0.2 * sample_rate)], sample_rate)
            # 前提：短片段直接测确实是绝对门限，说明测试覆盖到了真实 bug
            self.assertLessEqual(timeline._measure_loudness(short_clip), -69.0)
            measured_long = timeline._measure_loudness(long_clip)
            measured_short = timeline._measure_clip_loudness(short_clip)
            self.assertIsNotNone(measured_long)
            self.assertIsNotNone(measured_short)
            self.assertAlmostEqual(measured_short, measured_long, delta=1.0)
            # 也就不会再算出 +15dB 的离谱增益
            gain = timeline._loudness_gain(measured_short, timeline.STANDARD_LUFS)
            self.assertLess(gain, 15.0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg 测响度")
    def test_silent_clip_gets_no_gain(self):
        import tempfile

        import numpy as np
        import soundfile as sf

        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "silence.wav"
            sf.write(str(clip), np.zeros(16000, dtype=np.float32), 16000)
            self.assertIsNone(timeline._measure_clip_loudness(clip))
            self.assertEqual(timeline._loudness_gain(None, timeline.STANDARD_LUFS), 0.0)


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

    def _build(self, tracks, mode="auto", replace_track=2, copy_audio=True,
               dub_min_duration=0.0):
        plan = timeline._plan_track_layout(len(tracks), mode, replace_track)
        return timeline._mux_command(Path("in.mp4"), Path("dub.wav"),
                                     Path("out.mp4"), tracks, plan, copy_audio,
                                     dub_min_duration=dub_min_duration)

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

    def test_dub_min_duration_adds_apad_and_faststart_while_copying_original(self):
        tracks = [timeline.AudioTrack(number=1, codec="aac", default=True)]
        cmd = self._build(tracks, dub_min_duration=2400.316)
        self.assertEqual(cmd[cmd.index("-c:a:0") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a:1") + 1], "aac")
        self.assertEqual(cmd[cmd.index("-filter:a:1") + 1], "apad=whole_dur=2400.316")
        faststart_idx = cmd.index("-movflags")
        self.assertEqual(cmd[faststart_idx + 1], "+faststart")

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "需要 ffmpeg/ffprobe",
    )
    def test_mux_pads_short_dub_wav_to_video_duration(self):
        import json
        import subprocess
        import tempfile
        import numpy as np
        import soundfile as sf

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_mp4 = root / "src.mp4"
            dub_wav = root / "dub.wav"
            out_mp4 = root / "out.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=160x90:r=30:d=3.0",
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=3.0",
                    "-c:v", "libx264", "-t", "3.0",
                    "-c:a", "aac", "-t", "3.0",
                    str(src_mp4),
                ],
                check=True,
                capture_output=True,
            )
            sr = 44100
            tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(sr) / sr)).astype(np.float32)
            sf.write(str(dub_wav), tone, sr)

            tracks = timeline._probe_audio_tracks(src_mp4)
            plan = timeline._plan_track_layout(len(tracks), "auto", 2)
            timeline._mux(src_mp4, dub_wav, out_mp4, tracks, plan)

            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-select_streams", "a:1",
                    "-show_entries", "stream=duration", "-of", "json",
                    str(out_mp4),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            streams = json.loads(probe.stdout)["streams"]
            self.assertEqual(len(streams), 1)
            self.assertGreaterEqual(float(streams[0]["duration"]), 2.95)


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
            # 原子写不应留下临时文件
            self.assertFalse((root / "manifest.json.tmp").exists())


class TestMingRecovery(unittest.TestCase):
    """Ming worker 崩溃/外置盘掉线时的恢复逻辑（不加载真实模型）。"""

    def test_crashed_worker_is_restarted_and_sentence_retried(self):
        from core.dubbing.ming import MingProvider, TTSError

        class Flaky(MingProvider):
            def __init__(self, failures=1):
                super().__init__("repo", sys.executable, "model", retry_attempts=3,
                                 retry_delay=0)
                self.failures = failures
                self.calls = 0

            def synthesize(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls <= self.failures:
                    self._crashed = True
                    raise TTSError("配音引擎异常退出，退出码 3221225477（0xC0000005）：boom")
                return 1.25

            def close(self):
                pass

        provider = Flaky(failures=1)
        self.assertAlmostEqual(
            provider.synthesize_with_retry("你好", None, "", Path("out.wav")), 1.25)
        self.assertEqual(provider.calls, 2)

    def test_non_crash_error_is_not_retried(self):
        from core.dubbing.ming import MingProvider, TTSError

        class Failing(MingProvider):
            def __init__(self):
                super().__init__("repo", sys.executable, "model", retry_attempts=3,
                                 retry_delay=0)
                self.calls = 0

            def synthesize(self, *_args, **_kwargs):
                self.calls += 1
                raise TTSError("CUDA out of memory")

            def close(self):
                pass

        provider = Failing()
        with self.assertRaises(TTSError):
            provider.synthesize_with_retry("你好", None, "", Path("out.wav"))
        self.assertEqual(provider.calls, 1)

    def test_retry_gives_up_after_attempts(self):
        from core.dubbing.ming import MingProvider, TTSError

        class Always(MingProvider):
            def __init__(self):
                super().__init__("repo", sys.executable, "model", retry_attempts=2,
                                 retry_delay=0)
                self.calls = 0

            def synthesize(self, *_args, **_kwargs):
                self.calls += 1
                self._crashed = True
                raise TTSError("配音引擎异常退出")

            def close(self):
                pass

        provider = Always()
        with self.assertRaises(TTSError):
            provider.synthesize_with_retry("你好", None, "", Path("out.wav"))
        self.assertEqual(provider.calls, 2)

    def test_missing_repo_reports_drive_problem_not_voice_missing(self):
        import tempfile
        from core.dubbing import reference

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "Ming-3.0-tts"
            with self.assertRaises(RuntimeError) as context:
                reference.resolve_voice(Path("video.mkv"), str(missing), "preset",
                                        "builtin:灵小川")
            message = str(context.exception)
            self.assertIn("目录不存在", message)
            self.assertIn("磁盘", message)

    def test_wait_for_ming_returns_immediately_when_available(self):
        import tempfile
        from core.dubbing import reference

        with tempfile.TemporaryDirectory() as tmp:
            # 不应阻塞：目录存在即可
            reference.wait_for_ming(tmp, timeout=0)
            with self.assertRaises(RuntimeError):
                reference.wait_for_ming(str(Path(tmp) / "gone"), timeout=0)

    def test_tts_cache_merges_persistent_and_result_dirs(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / "primary"
            legacy = root / "legacy"
            for directory in (primary, legacy):
                (directory / "clips").mkdir(parents=True)
            key_a = timeline._tts_cache_key("甲", "voice")
            key_b = timeline._tts_cache_key("乙", "voice")
            (primary / "clips" / "a.wav").write_bytes(b"a")
            (legacy / "clips" / "b.wav").write_bytes(b"b")
            timeline._save_tts_manifest(primary, "voice", {
                key_a: {"key": key_a, "clip": "a.wav", "duration": 1.0}})
            timeline._save_tts_manifest(legacy, "voice", {
                key_b: {"key": key_b, "clip": "b.wav", "duration": 2.0}})
            merged = timeline._load_tts_cache(primary, legacy, "voice")
            self.assertEqual(merged[key_a][1], primary)
            self.assertEqual(merged[key_b][1], legacy)

    def test_store_cache_clip_does_not_overwrite(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src.wav"
            source.write_bytes(b"new")
            timeline._store_cache_clip(root, "key", source)
            target = root / "clips" / "key.wav"
            self.assertEqual(target.read_bytes(), b"new")
            source.write_bytes(b"changed")
            timeline._store_cache_clip(root, "key", source)
            self.assertEqual(target.read_bytes(), b"new")


class TestMingWorkerProcess(unittest.TestCase):
    """用假 worker 验证 stderr 留痕 + 崩溃后自动重启（不加载真实模型）。"""

    WORKER = r'''
import json
import sys

print(json.dumps({"ready": True, "sample_rate": 8000}), flush=True)
served = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    job = json.loads(line)
    if job.get("action") == "quit":
        break
    served += 1
    if served > 1:
        print("simulated CUDA crash", file=sys.stderr, flush=True)
        sys.exit(42)
    with open(job["output"], "wb") as handle:
        handle.write(b"RIFF")
    print(json.dumps({"id": job.get("id"), "duration": 0.5}), flush=True)
'''

    @staticmethod
    def _provider(script: Path, **kwargs):
        from core.dubbing.ming import MingProvider

        class Fake(MingProvider):
            @property
            def worker_script(self) -> Path:
                return script

        return Fake(str(script.parent), sys.executable, "model", **kwargs)

    def test_crash_is_reported_with_stderr_and_retried(self):
        import contextlib
        import io
        import os
        import tempfile

        original = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fake_worker.py"
            script.write_text(self.WORKER, encoding="utf-8")
            try:
                os.chdir(tmp)
                provider = self._provider(script, retry_attempts=2, retry_delay=0,
                                          log=lambda _msg: None)
                first = root / "a.wav"
                second = root / "b.wav"
                self.assertAlmostEqual(provider.synthesize("甲", None, "", first), 0.5)
                # 第 2 句会让 worker 崩溃：应自动重启，并在新 worker 上重试成功
                self.assertAlmostEqual(provider.synthesize_with_retry(
                    "乙", None, "", second), 0.5)
                log_path = Path("output/dubbing/ming_worker.stderr.log")
                self.assertTrue(log_path.is_file())
                self.assertIn("simulated CUDA crash",
                              log_path.read_text(encoding="utf-8", errors="replace"))
                provider.close()
            finally:
                os.chdir(original)

    def test_start_failure_names_missing_python(self):
        import tempfile
        from core.dubbing.ming import MingProvider, TTSError

        with tempfile.TemporaryDirectory() as tmp:
            provider = MingProvider(tmp, str(Path(tmp) / "nope.exe"), "model")
            with self.assertRaises(TTSError) as context:
                provider.start()
            message = str(context.exception)
            self.assertIn("配音 Python 不存在", message)
            self.assertIn("磁盘", message)

    def test_hung_worker_times_out_and_is_killed(self):
        import os
        import tempfile
        import time

        hang_worker = r'''
import json
import sys
import time

print(json.dumps({"ready": True, "sample_rate": 8000}), flush=True)
for line in sys.stdin:
    job = json.loads(line)
    if job.get("action") == "quit":
        break
    time.sleep(60)
'''
        original = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "hang_worker.py"
            script.write_text(hang_worker, encoding="utf-8")
            try:
                os.chdir(tmp)
                provider = self._provider(script, retry_attempts=1,
                                          request_timeout=1,
                                          log=lambda _msg: None)
                started = time.time()
                with self.assertRaises(Exception) as context:
                    provider.synthesize("甲", None, "", root / "a.wav")
                self.assertIn("无响应", str(context.exception))
                self.assertLess(time.time() - started, 20)
                provider.close()
            finally:
                os.chdir(original)

    def test_fatal_cuda_error_poisons_and_kills_worker_and_restarts(self):
        import os
        import tempfile

        fatal_once_worker = r'''
import json
import sys

print(json.dumps({"ready": True, "sample_rate": 8000}), flush=True)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    job = json.loads(line)
    if job.get("action") == "quit":
        break
    if job["text"] == "触发非法访存":
        print("RuntimeError: CUDA error: an illegal memory access was encountered", file=sys.stderr, flush=True)
        print(json.dumps({
            "id": job.get("id"),
            "error": "RuntimeError: CUDA error: an illegal memory access was encountered",
            "fatal_cuda": True,
            "cuda_oom": False,
        }), flush=True)
        sys.exit(2)
    with open(job["output"], "wb") as handle:
        handle.write(b"RIFF")
    print(json.dumps({"id": job.get("id"), "duration": 0.6}), flush=True)
'''
        original = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fatal_worker.py"
            script.write_text(fatal_once_worker, encoding="utf-8")
            try:
                os.chdir(tmp)
                # 1) Direct synthesize(): marks _poisoned, kills subprocess, sets _crashed
                provider = self._provider(script, retry_attempts=2, retry_delay=0, log=lambda _m: None)
                provider.start()
                self.assertTrue(provider.is_healthy())
                with self.assertRaises(Exception):
                    provider.synthesize("触发非法访存", None, "", root / "bad.wav")
                self.assertTrue(provider._poisoned)  # noqa: SLF001
                self.assertFalse(provider.is_healthy())
                self.assertIsNone(provider.process)

                # 2) defer_cuda_error_recovery=True raises immediately without retrying
                provider.defer_cuda_error_recovery = True
                with self.assertRaises(Exception) as ctx:
                    provider.synthesize_with_retry("触发非法访存", None, "", root / "bad2.wav")
                self.assertIn("illegal memory access", str(ctx.exception))
                self.assertFalse(provider.is_healthy())

                # 3) defer_cuda_error_recovery=False restarts cleanly and succeeds on healthy sentence
                provider.defer_cuda_error_recovery = False
                dur = provider.synthesize_with_retry("正常句子", None, "", root / "ok.wav")
                self.assertAlmostEqual(dur, 0.6)
                self.assertTrue(provider.is_healthy())
                provider.close()
            finally:
                os.chdir(original)

    def test_ming_worker_fatal_cuda_exits_and_removes_partial_output(self):
        import json
        import subprocess
        import tempfile

        from core.dubbing import ming_worker

        self.assertTrue(ming_worker._is_fatal_cuda_error("CUDA error: an illegal memory access was encountered"))  # noqa: SLF001
        self.assertFalse(ming_worker._is_fatal_cuda_error("CUDA out of memory"))  # noqa: SLF001

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (repo_dir / "ming_tts.py").write_text(
                (
                    "from pathlib import Path\n"
                    "class MingTTS:\n"
                    "    sample_rate = 16000\n"
                    "    def __init__(self, *a, **kw): pass\n"
                    "    def synthesize(self, **kw):\n"
                    "        raise RuntimeError('CUDA error: an illegal memory access was encountered')\n"
                ),
                encoding="utf-8",
            )
            model_dir = root / "Ming-3.0-tts-0.5b"
            model_dir.mkdir()
            out_wav = root / "partial.wav"
            out_wav.write_bytes(b"STALE")

            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(ming_worker.__file__)),
                    "--repo", str(repo_dir),
                    "--model", str(model_dir),
                    "--device", "cpu",
                    "--no-cuda-graph",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            assert proc.stdin and proc.stdout
            ready = json.loads(proc.stdout.readline())
            self.assertTrue(ready["ready"])
            proc.stdin.write(json.dumps({
                "id": "1",
                "text": "测试",
                "output": str(out_wav),
                "task": "IP",
                "ip": "灵小川",
            }) + "\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            rc = proc.wait(timeout=10)
            stderr_text = proc.stderr.read() if proc.stderr else ""
            proc.stdin.close()
            proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

            self.assertEqual(rc, 2)
            self.assertTrue(resp["fatal_cuda"])
            self.assertFalse(resp["cuda_oom"])
            self.assertFalse(out_wav.exists())
            self.assertIn("主动退出进程以释放显存", stderr_text)


class TestDubbingCancelCheckpoints(unittest.TestCase):
    """配音长循环必须有 check_cancel() 检查点，否则暂停/停止要等整段跑完。"""

    def test_run_dubbing_checks_cancel_in_loops_and_before_mux(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(timeline.run_dubbing))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "check_cancel"
        ]
        self.assertGreaterEqual(len(calls), 5, "合成/对齐/拼轨/混流前后都该有检查点")

        def inside_for(node):
            for candidate in ast.walk(tree):
                if isinstance(candidate, ast.For) and any(
                        child is node for child in ast.walk(candidate)):
                    return True
            return False

        self.assertGreaterEqual(
            sum(1 for call in calls if inside_for(call)), 2,
            "逐句合成和逐段对齐的循环里必须有检查点")


if __name__ == "__main__":
    unittest.main()
