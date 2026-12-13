"""时长估算：SRT 字数、历史拟合、设置差异、归档补录。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import duration_estimate as estimate  # noqa: E402

SRT = """1
00:00:00,000 --> 00:00:05,000
你好，世界

2
00:00:05,000 --> 00:00:10,000
This is a test.
"""


class TestSrtChars(unittest.TestCase):
    def test_counts_text_and_ignores_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.srt"
            path.write_text(SRT, encoding="utf-8")
            # 你好，世界 = 5；This is a test. 去空白 = 12；合计 17
            self.assertEqual(estimate.srt_text_chars(path), 17)
            self.assertEqual(estimate.srt_end_seconds(path), 10.0)

    def test_missing_file_is_zero(self):
        self.assertEqual(estimate.srt_text_chars("nope.srt"), 0)
        self.assertEqual(estimate.srt_end_seconds("nope.srt"), 0)


class TestCalibration(unittest.TestCase):
    def _records(self):
        records = []
        for index in range(1, 5):
            duration = 100.0 * index
            chars = 1000 * index
            base = 0.10 * duration + 0.03 * chars + 45.0
            dubbing = 0.16 * chars
            records.append(estimate.HistoryRecord(
                at="", source=f"v{index}.mp4", video=f"v{index}.mp4",
                seconds=base + dubbing, duration=duration, chars=chars,
                dubbing=True, dubbing_seconds=dubbing,
                profile={"dubbing": True}, result_dir="", origin="test"))
            records.append(estimate.HistoryRecord(
                at="", source=f"n{index}.mp4", video=f"n{index}.mp4",
                seconds=base, duration=duration, chars=chars,
                dubbing=False, dubbing_seconds=0.0,
                profile={"dubbing": False}, result_dir="", origin="test"))
        return records

    def test_learns_dubbing_rate_and_base(self):
        model = estimate.calibrate(self._records())
        self.assertEqual(model.samples, 8)
        self.assertAlmostEqual(model.dubbing_per_char, 0.16, delta=0.03)
        self.assertGreater(model.base_per_second, 0.03)
        self.assertGreater(model.base_per_char, 0.005)

    def test_dubbing_on_is_clearly_slower_than_off(self):
        model = estimate.calibrate(self._records())
        on = estimate.estimate_values(600, 6000, {"dubbing": True}, model)
        off = estimate.estimate_values(600, 6000, {"dubbing": False}, model)
        self.assertGreater(on["seconds"], off["seconds"] * 1.5)
        self.assertGreater(on["dubbing"], 0)
        self.assertEqual(off["dubbing"], 0)
        self.assertGreater(on["low"], 0)
        self.assertGreater(on["high"], on["seconds"])

    def test_transcription_only_is_cheaper(self):
        model = estimate.calibrate(self._records())
        full = estimate.estimate_values(600, 6000, {"dubbing": False}, model)
        only = estimate.estimate_values(
            600, 6000, {"dubbing": False, "transcription_only": True}, model)
        self.assertLess(only["seconds"], full["seconds"])

    def test_empty_history_uses_defaults(self):
        model = estimate.calibrate([])
        self.assertEqual(model.samples, 0)
        self.assertEqual(model.source, "default")
        self.assertGreater(model.dubbing_per_char, 0)


class TestEstimatePath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"not-a-real-video")
        self.model = estimate.DurationModel(
            samples=10, base_per_second=0.1, base_per_char=0.03,
            overhead=45, dubbing_per_char=0.16, chars_per_second=13,
            source="history")

    def tearDown(self):
        self.tmp.cleanup()

    def test_adjacent_subtitle_is_ignored_for_initial_estimate(self):
        """视频旁的 .srt 可能是复制回去的译文，不能当原文文本量。"""
        self.video.with_suffix(".srt").write_text(SRT, encoding="utf-8")
        with mock.patch.object(estimate, "probe_media_duration", return_value=120.0):
            info = estimate.estimate_path(
                self.video, model=self.model, profile={"dubbing": False})
        self.assertEqual(info["duration"], 120.0)
        self.assertEqual(info["chars"], 1560)  # 120s × 13 字/秒
        self.assertEqual(info["chars_source"], "duration")
        self.assertGreater(info["estimate"], 0)

    def test_archived_source_subtitle_is_used(self):
        archived = self.root / "src.srt"
        archived.write_text(SRT, encoding="utf-8")
        with mock.patch.object(estimate, "_find_archive_text", return_value=archived), \
                mock.patch.object(estimate, "probe_media_duration", return_value=120.0):
            info = estimate.estimate_path(
                self.video, model=self.model, profile={"dubbing": False})
        self.assertEqual(info["chars"], 17)
        self.assertEqual(info["chars_source"], "archive")

    def test_without_subtitle_estimates_chars_from_duration(self):
        with mock.patch.object(estimate, "probe_media_duration", return_value=100.0):
            chars, source = estimate.resolve_chars(
                self.video, 100.0, self.model)
        self.assertEqual(source, "duration")
        self.assertEqual(chars, 1300)

    def test_known_chars_win(self):
        with mock.patch.object(estimate, "probe_media_duration", return_value=100.0):
            info = estimate.estimate_path(
                self.video, model=self.model, profile={"dubbing": False},
                known_duration=100.0, known_chars=500)
        self.assertEqual(info["chars"], 500)
        self.assertEqual(info["chars_source"], "known")


class TestHistoryPersistence(unittest.TestCase):
    def setUp(self):
        # Windows 上偶发“目录不是空的”清理竞态（与业务无关），这里容忍它。
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / "state" / "estimate_history.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_roundtrip_and_dedupe(self):
        estimate.record_completion(
            "C:/v/a.mp4", 100.0, 50.0, 700, dubbing_seconds=40,
            profile={"dubbing": True}, result_dir="C:/r/a", history=self.path)
        estimate.record_completion(
            "C:/v/a.mp4", 100.0, 50.0, 700, dubbing_seconds=40,
            profile={"dubbing": True}, result_dir="C:/r/a", history=self.path)
        records = estimate.load_history(self.path)
        self.assertEqual(len(records), 1, "同一结果重复记录应去重")
        self.assertEqual(records[0].chars, 700)
        self.assertTrue(records[0].dubbing)
        self.assertEqual(records[0].dubbing_seconds, 40)

    def test_corrupt_history_is_empty(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(estimate.load_history(self.path), [])


class TestBackfill(unittest.TestCase):
    def test_reads_task_json_srt_and_dubbing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "results"
            archive = root / "demo"
            details = archive / "details"
            details.mkdir(parents=True)
            (details / "src.srt").write_text(SRT, encoding="utf-8")
            (details / "trans.srt").write_text("你好，世界。\n", encoding="utf-8")
            (details / "dubbing" / "clips").mkdir(parents=True)
            (details / "dubbing" / "clips" / "a.wav").write_bytes(b"x")
            (details / "dubbing" / "dubbing.json").write_text(json.dumps({
                "groups": 10,
                "execution_mode": "hybrid",
                "colab_model": "0.5b",
                "tts_cache": {"hits": 2, "groups": 10},
                "telemetry": {"local_synth_chars": 100, "local_synth_seconds": 40.0},
            }, ensure_ascii=False), encoding="utf-8")
            (details / "task.json").write_text(json.dumps({
                "source": "L:/v/demo.mp4",
                "video": "demo.mp4",
                "ok": True,
                "seconds": 300.0,
                "duration": 120.0,
                "chars": 18,
                "dubbing_seconds": 40.0,
                "step_seconds": {"转录（ASR）": 0.5, "配音（副音轨）": 40.0},
            }, ensure_ascii=False), encoding="utf-8")
            history_path = Path(tmp) / "state" / "history.json"
            added = estimate.backfill_from_results(
                results_root=root, path=history_path)
            self.assertEqual(added, 1)
            records = estimate.load_history(history_path)
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record.duration, 120.0)
            self.assertEqual(record.chars, 18)
            self.assertEqual(record.trans_chars, 6)
            self.assertEqual(record.groups, 10)
            self.assertEqual(record.tts_cache_hits, 2)
            self.assertTrue(record.asr_cache_hit)
            self.assertEqual(record.profile.get("dubbing_execution_mode"), "hybrid")
            self.assertEqual(record.dubbing_telemetry.get("local_synth_chars"), 100)
            self.assertTrue(record.dubbing)
            self.assertEqual(record.dubbing_seconds, 40.0)
            self.assertEqual(record.origin, "archive")


class TestParallelColabAndStageModel(unittest.TestCase):
    def test_solve_parallel_makespan_exact(self):
        # 单机 (boot=45, rate=2.0) 做 1000 字 -> 45 + 500 = 545s
        t1 = estimate.solve_parallel_makespan(1000.0, [(45.0, 2.0)])
        self.assertAlmostEqual(t1, 545.0, places=4)
        # hybrid 冷启动: local (45, 2.0) + colab (220, 2.0)
        # 到 t=220 时 local 完成 2.0*(220-45)=350 字，剩余 650 字以 4.0 字/秒完成 -> 220 + 162.5 = 382.5s
        t2 = estimate.solve_parallel_makespan(1000.0, [(45.0, 2.0), (220.0, 2.0)])
        self.assertAlmostEqual(t2, 382.5, places=4)
        # 小任务在 Colab 启动前已被 local 独自做完 (200字 -> 45+100 = 145 < 220)
        t3 = estimate.solve_parallel_makespan(200.0, [(45.0, 2.0), (220.0, 2.0)])
        self.assertAlmostEqual(t3, 145.0, places=4)
        # 热复用: colab 已就绪 (boot=0, rate=2.0) + local (45, 2.0)
        # 到 t=45 时 colab 已做 90 字，剩余 910 字以 4.0 字/秒 -> 45 + 227.5 = 272.5s
        t4 = estimate.solve_parallel_makespan(1000.0, [(45.0, 2.0), (0.0, 2.0)])
        self.assertAlmostEqual(t4, 272.5, places=4)

    def test_colab_modes_scaling_and_warm_vs_cold(self):
        model = estimate.DurationModel()
        local = estimate.estimate_values(600, 8000, {
            "dubbing": True, "dubbing_execution_mode": "local",
        }, model, warm_colab_slots=0)
        hyb_1_cold = estimate.estimate_values(600, 8000, {
            "dubbing": True, "dubbing_execution_mode": "hybrid",
            "colab_instance_count": 1, "colab_accelerator": "L4",
        }, model, warm_colab_slots=0)
        hyb_1_warm = estimate.estimate_values(600, 8000, {
            "dubbing": True, "dubbing_execution_mode": "hybrid",
            "colab_instance_count": 1, "colab_accelerator": "L4",
        }, model, warm_colab_slots=1)
        hyb_2_cold = estimate.estimate_values(600, 8000, {
            "dubbing": True, "dubbing_execution_mode": "hybrid",
            "colab_instance_count": 2, "colab_accelerator": "L4",
        }, model, warm_colab_slots=0)
        colab_t4 = estimate.estimate_values(600, 8000, {
            "dubbing": True, "dubbing_execution_mode": "colab_only",
            "colab_instance_count": 1, "colab_accelerator": "T4",
        }, model, warm_colab_slots=0)
        colab_a100 = estimate.estimate_values(600, 8000, {
            "dubbing": True, "dubbing_execution_mode": "colab_only",
            "colab_instance_count": 1, "colab_accelerator": "A100",
        }, model, warm_colab_slots=0)

        self.assertLess(hyb_1_cold["seconds"], local["seconds"])
        self.assertLess(hyb_1_warm["seconds"], hyb_1_cold["seconds"])
        self.assertLess(hyb_2_cold["seconds"], hyb_1_cold["seconds"])
        self.assertLess(colab_a100["seconds"], colab_t4["seconds"])
        self.assertGreater(hyb_1_cold["stages"]["dubbing_speedup"], 1.1)

    def test_cross_language_and_explicit_trans_chars(self):
        model = estimate.DurationModel()
        en = estimate.estimate_values(300, 4000, {
            "dubbing": True, "source_language": "en",
        }, model)
        ja = estimate.estimate_values(300, 4000, {
            "dubbing": True, "source_language": "ja",
        }, model)
        self.assertGreater(ja["stages"]["trans_chars"], en["stages"]["trans_chars"])
        self.assertGreater(ja["dubbing"], en["dubbing"])
        explicit = estimate.estimate_values(300, 4000, {
            "dubbing": True, "source_language": "en",
        }, model, trans_chars=3000)
        self.assertEqual(explicit["stages"]["trans_chars"], 3000)

    def test_stage_calibration_ignores_asr_cache_and_learns_telemetry(self):
        records = []
        for i in range(4):
            dur = 400.0 + i * 200.0
            src_ch = int(dur * 14)
            tr_ch = int(dur * 5.6)
            asr_s = 0.35 * dur + 60.0
            tr_s = 0.002 * src_ch + 20.0
            dub_s = 40.0 + tr_ch / 2.5 + (0.06 * dur + 10.0)
            records.append(estimate.HistoryRecord(
                at=f"2026-12-0{i + 1}T10:00:00",
                source=f"ok{i}.mp4", video=f"ok{i}.mp4",
                seconds=asr_s + tr_s + dub_s, duration=dur, chars=src_ch,
                trans_chars=tr_ch, dubbing=True, dubbing_seconds=dub_s,
                profile={"dubbing": True, "dubbing_execution_mode": "local"},
                step_seconds={"转录（ASR）": asr_s, "整段翻译": tr_s, "配音（副音轨）": dub_s},
            ))
        # 混入一条 ASR 缓存命中 + hybrid + 高 TTS 缓存命中的记录，不应拉低纯本地 ASR 与本地配音速率
        records.append(estimate.HistoryRecord(
            at="2026-12-09T10:00:00",
            source="cached.mp4", video="cached.mp4",
            seconds=120.0, duration=1000.0, chars=14000,
            trans_chars=5600, dubbing=True, dubbing_seconds=90.0,
            groups=100, tts_cache_hits=90, asr_cache_hit=True,
            profile={"dubbing": True, "dubbing_execution_mode": "hybrid"},
            step_seconds={"转录（ASR）": 0.4, "整段翻译": 25.0, "配音（副音轨）": 90.0},
            dubbing_telemetry={
                "execution_mode": "hybrid",
                "local_variant": "0.5b",
                "colab_variant": "0.5b",
                "local_boot_seconds": 30.0,
                "colab_boot_seconds": 180.0,
                "colab_cold_slots": 1,
                "local_synth_seconds": 100.0,
                "local_synth_chars": 250,
                "remote_gpu_stats": {"L4": {"seconds": 100.0, "chars": 300, "jobs": 10}},
                "post_seconds": 50.0,
            },
        ))
        model = estimate.calibrate(records)
        self.assertTrue(model.has_stage_model)
        self.assertEqual(model.stage_samples, 4)
        self.assertGreater(model.asr_per_second, 0.25)
        self.assertIn("L4:0.5b", model.colab_rate_by_gpu)
        self.assertGreater(model.colab_rate_by_gpu["L4:0.5b"], 2.0)
        self.assertAlmostEqual(model.colab_boot_by_variant.get("0.5b", 0.0), 180.0, delta=1.0)


if __name__ == "__main__":
    unittest.main()
