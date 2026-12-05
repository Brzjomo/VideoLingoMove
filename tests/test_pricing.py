"""计价引擎：峰谷时段、缓存命中/未命中/输出三类单价、台账汇总与报表。

价目口径来自用户确认的 DeepSeek 价目表（元 / 百万 tokens）：

    输入（缓存命中）   空闲 0.02   高峰 0.04
    输入（未命中）     空闲 1.00   高峰 2.00
    输出               空闲 4.00   高峰 8.00

时段口径（DeepSeek 规则，北京时间）：周一至周五 09:00–12:00、14:00–18:00 为高峰；
其余时段（含午休、夜间、周末、法定节假日全天、调休上班的周末）为空闲，空闲价为高峰半价。

全部离线：不联网、不读真实 config，价目表与时间都显式传入。
"""

import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import pricing  # noqa: E402

PEAK = dt.datetime(2026, 3, 4, 9, 0)     # 周三 09:00 → 高峰
OFF = dt.datetime(2026, 3, 4, 3, 0)      # 周三 03:00 → 空闲
WEEKEND = dt.datetime(2026, 3, 7, 10, 0)  # 周六 10:00 → 空闲
HOLIDAY = dt.datetime(2026, 10, 1, 10, 0)  # 国庆（周四）10:00 → 空闲
MAKEUP_WEEKEND = dt.datetime(2026, 1, 4, 10, 0)  # 调休上班的周日 → 仍空闲


class TestWindows(unittest.TestCase):
    def test_parse_window_ok(self):
        self.assertEqual(pricing.parse_window("09:00-12:00"), (540, 720))
        self.assertEqual(pricing.parse_window("00:00-00:00"), (0, 0))

    def test_parse_window_bad_format(self):
        for bad in ("09:00", "8:30-0:30-1:00", "aa:bb-01:00", "24:00-01:00", "08:60-09:00"):
            with self.assertRaises(ValueError):
                pricing.parse_window(bad)

    def test_window_contains_wraps_midnight(self):
        start, end = pricing.parse_window("18:00-02:00")
        self.assertTrue(pricing._window_contains(start, end, 23 * 60))
        self.assertTrue(pricing._window_contains(start, end, 60))
        self.assertFalse(pricing._window_contains(start, end, 3 * 60))

    def test_window_contains_same_start_end_is_all_day(self):
        self.assertTrue(pricing._window_contains(60, 60, 0))
        self.assertTrue(pricing._window_contains(60, 60, 23 * 60 + 59))

    def test_peak_intervals_accepts_string_and_list(self):
        self.assertEqual(pricing.peak_intervals({"peak": "09:00-12:00"}), [(540, 720)])
        self.assertEqual(
            pricing.peak_intervals({"peak": ["09:00-12:00", "14:00-18:00"]}),
            [(540, 720), (840, 1080)],
        )
        self.assertEqual(pricing.peak_intervals({}), [])


class TestHolidays(unittest.TestCase):
    def test_parse_single_and_range(self):
        self.assertEqual(
            pricing.parse_holiday("2026-10-01"),
            (dt.date(2026, 10, 1), dt.date(2026, 10, 1)),
        )
        self.assertEqual(
            pricing.parse_holiday("2026-10-01..2026-10-07"),
            (dt.date(2026, 10, 1), dt.date(2026, 10, 7)),
        )
        self.assertEqual(
            pricing.parse_holiday("2026-10-01~2026-10-07"),
            (dt.date(2026, 10, 1), dt.date(2026, 10, 7)),
        )

    def test_parse_bad(self):
        for bad in ("", "2026-13-01", "2026-10-07..2026-10-01", "20261001"):
            with self.assertRaises(ValueError):
                pricing.parse_holiday(bad)

    def test_is_holiday_inclusive_ends(self):
        holidays = ["2026-10-01..2026-10-07"]
        self.assertTrue(pricing.is_holiday(dt.date(2026, 10, 1), holidays))
        self.assertTrue(pricing.is_holiday(dt.date(2026, 10, 7), holidays))
        self.assertFalse(pricing.is_holiday(dt.date(2026, 10, 8), holidays))
        self.assertFalse(pricing.is_holiday(dt.date(2026, 10, 1), []))


class TestTier(unittest.TestCase):
    def tier(self, when):
        return pricing.tier_at(when, timezone="Asia/Shanghai")

    def at(self, hour, minute=0):
        return self.tier(dt.datetime(2026, 3, 4, hour, minute))  # 周三

    def test_morning_boundaries(self):
        self.assertEqual(self.at(8, 59), "off_peak")
        self.assertEqual(self.at(9, 0), "peak")
        self.assertEqual(self.at(11, 59), "peak")
        self.assertEqual(self.at(12, 0), "off_peak")  # 午休
        self.assertEqual(self.at(13, 59), "off_peak")
        self.assertEqual(self.at(14, 0), "peak")
        self.assertEqual(self.at(17, 59), "peak")
        self.assertEqual(self.at(18, 0), "off_peak")
        self.assertEqual(self.at(23, 0), "off_peak")

    def test_weekend_is_off_peak(self):
        self.assertEqual(self.tier(WEEKEND), "off_peak")

    def test_holiday_weekday_is_off_peak(self):
        self.assertEqual(self.tier(HOLIDAY), "off_peak")

    def test_makeup_workday_on_weekend_is_still_off_peak(self):
        # 2026-01-04（周日）国务院规定上班，但 DeepSeek 按"周末全天空闲"计
        self.assertEqual(self.tier(MAKEUP_WEEKEND), "off_peak")

    def test_day_after_spring_festival_is_peak(self):
        self.assertEqual(self.tier(dt.datetime(2026, 2, 24, 10, 0)), "peak")

    def test_spring_festival_is_off_peak(self):
        self.assertEqual(self.tier(dt.datetime(2026, 2, 16, 10, 0)), "off_peak")

    def test_custom_weekdays(self):
        tier = pricing.tier_at(
            dt.datetime(2026, 3, 7, 10, 0),  # 周六
            windows={"peak": ["09:00-12:00"], "weekdays": [5, 6], "holidays": []},
        )
        self.assertEqual(tier, "peak")

    def test_missing_peak_intervals_raises(self):
        with self.assertRaises(ValueError):
            pricing.tier_at(
                dt.datetime(2026, 3, 4, 10, 0),
                windows={"weekdays": [0, 1, 2, 3, 4], "holidays": []},
            )


class TestCost(unittest.TestCase):
    def test_one_million_each_at_peak(self):
        entry = pricing.cost(1_000_000, 1_000_000, 1_000_000, at=PEAK)
        self.assertEqual(entry["tier"], "peak")
        self.assertAlmostEqual(entry["amount"], 0.04 + 2.00 + 8.00, places=6)
        self.assertAlmostEqual(entry["breakdown"]["input_cache_hit"], 0.04, places=6)
        self.assertAlmostEqual(entry["breakdown"]["output"], 8.00, places=6)

    def test_one_million_each_at_off_peak(self):
        entry = pricing.cost(1_000_000, 1_000_000, 1_000_000, at=OFF)
        self.assertEqual(entry["tier"], "off_peak")
        self.assertAlmostEqual(entry["amount"], 0.02 + 1.00 + 4.00, places=6)

    def test_weekend_call_is_half_price(self):
        weekend = pricing.cost(1_000_000, 0, 0, at=WEEKEND)
        weekday = pricing.cost(1_000_000, 0, 0, at=PEAK)
        self.assertEqual(weekend["tier"], "off_peak")
        self.assertAlmostEqual(weekend["amount"], weekday["amount"] / 2, places=9)

    def test_explicit_tier_wins_over_clock(self):
        entry = pricing.cost(1_000_000, 0, 0, at=PEAK, tier="off_peak")
        self.assertEqual(entry["tier"], "off_peak")
        self.assertAlmostEqual(entry["amount"], 0.02, places=6)

    def test_realistic_mixed_call(self):
        # 一次翻译调用：8k 命中 + 2k 未命中 + 1.5k 输出，高峰
        entry = pricing.cost(8_000, 2_000, 1_500, at=PEAK)
        expected = 8_000 / 1e6 * 0.04 + 2_000 / 1e6 * 2.0 + 1_500 / 1e6 * 8.0
        self.assertAlmostEqual(entry["amount"], expected, places=9)

    def test_negative_or_none_tokens_are_zero(self):
        entry = pricing.cost(None, None, None, at=PEAK)
        self.assertEqual(entry["amount"], 0.0)
        self.assertEqual(entry["tokens"]["output"], 0)

    def test_currency_and_model_recorded(self):
        entry = pricing.cost(0, 0, 0, at=PEAK)
        self.assertEqual(entry["currency"], "CNY")
        self.assertEqual(entry["model"], "deepseek-flash")


class TestPriceTable(unittest.TestCase):
    def test_partial_override_keeps_other_fields(self):
        merged = pricing.merge_pricing(
            {"models": {"deepseek-flash": {"output": {"peak": 9.0}}}}
        )
        models = merged["models"]["deepseek-flash"]
        self.assertEqual(models["output"]["peak"], 9.0)
        self.assertEqual(models["output"]["off_peak"], 4.0)      # 默认值保留
        self.assertEqual(models["input_cache_hit"]["peak"], 0.04)

    def test_default_off_peak_is_half_of_peak(self):
        model = pricing.DEFAULT_PRICING["models"]["deepseek-flash"]
        for kind in pricing.KINDS:
            self.assertAlmostEqual(
                model[kind]["off_peak"] * 2, model[kind]["peak"], places=9
            )

    def test_custom_model_added(self):
        merged = pricing.merge_pricing(
            {
                "models": {
                    "my-local": {
                        "input_cache_hit": {"peak": 0, "off_peak": 0},
                        "input_cache_miss": {"peak": 0, "off_peak": 0},
                        "output": {"peak": 0, "off_peak": 0},
                    }
                }
            }
        )
        entry = pricing.cost(10_000_000, 0, 0, model="my-local", at=PEAK, pricing=merged)
        self.assertEqual(entry["model"], "my-local")
        self.assertEqual(entry["amount"], 0.0)

    def test_unknown_model_with_several_raises(self):
        merged = pricing.merge_pricing({"models": {"a": {}, "b": {}}})
        with self.assertRaises(KeyError):
            pricing.resolve_model(merged, "nope")

    def test_unknown_model_with_single_falls_back(self):
        merged = pricing.merge_pricing({})
        self.assertEqual(pricing.resolve_model(merged, "deepseek-reasoner"), "deepseek-flash")

    def test_prefix_match(self):
        merged = pricing.merge_pricing({"models": {"deepseek-flash": {}, "other": {}}})
        self.assertEqual(pricing.resolve_model(merged, "deepseek-flash-0324"), "deepseek-flash")

    def test_missing_kind_counts_as_zero(self):
        merged = pricing.merge_pricing({"models": {"x": {"output": {"peak": 1.0}}}})
        entry = pricing.cost(1_000_000, 0, 0, model="x", at=PEAK, pricing=merged)
        self.assertAlmostEqual(entry["amount"], 0.0, places=6)
        entry2 = pricing.cost(0, 0, 1_000_000, model="x", at=PEAK, pricing=merged)
        self.assertAlmostEqual(entry2["amount"], 1.0, places=6)


class TestLedger(unittest.TestCase):
    def ledger(self):
        return pricing.Ledger(video="demo.mp4")

    def test_stage_grouping_and_totals(self):
        ledger = self.ledger()
        ledger.add("翻译", cache_hit=8_000, cache_miss=2_000, output=1_500, at=PEAK)
        ledger.add("翻译", cache_hit=4_000, cache_miss=1_000, output=800, at=OFF)
        ledger.add("断句", cache_hit=0, cache_miss=3_000, output=400, at=OFF)

        summary = ledger.summary()
        self.assertEqual(summary["calls"], 3)
        self.assertEqual(len(summary["by_stage"]), 2)
        self.assertEqual(summary["by_stage"][0]["stage"], "翻译")
        self.assertEqual(summary["by_stage"][0]["calls"], 2)
        self.assertEqual(summary["by_stage"][1]["stage"], "断句")
        self.assertAlmostEqual(summary["amount"], ledger.amount, places=6)
        self.assertEqual(summary["tiers"], {"peak": 1, "off_peak": 2})

    def test_cache_hit_rate(self):
        ledger = self.ledger()
        ledger.add("翻译", cache_hit=75, cache_miss=25, output=10, at=PEAK)
        self.assertAlmostEqual(ledger.cache_hit_rate(), 0.75, places=6)

    def test_cache_hit_rate_without_input_tokens(self):
        ledger = self.ledger()
        ledger.add("翻译", cache_hit=0, cache_miss=0, output=10, at=PEAK)
        self.assertEqual(ledger.cache_hit_rate(), 0.0)

    def test_unlabelled_stage_gets_placeholder(self):
        ledger = self.ledger()
        ledger.add("", cache_hit=0, cache_miss=1, output=1, at=PEAK)
        self.assertEqual(ledger.by_stage()[0]["stage"], "(未标注)")

    def test_json_round_trip(self):
        ledger = self.ledger()
        ledger.add("翻译", cache_hit=1_000, cache_miss=2_000, output=300, at=PEAK)
        data = json.loads(ledger.to_json())
        self.assertEqual(data["summary"]["calls"], 1)
        self.assertEqual(len(data["entries"]), 1)
        self.assertEqual(data["entries"][0]["tokens"]["output"], 300)

    def test_save_writes_file(self):
        ledger = self.ledger()
        ledger.add("翻译", cache_hit=1, cache_miss=1, output=1, at=OFF)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "log", "cost_ledger.json")
            ledger.save(path)
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        self.assertEqual(data["summary"]["video"], "demo.mp4")
        self.assertEqual(data["summary"]["tiers"]["off_peak"], 1)

    def test_report_contains_totals(self):
        ledger = self.ledger()
        ledger.add("翻译", cache_hit=1_000_000, cache_miss=1_000_000, output=1_000_000, at=OFF)
        text = ledger.report(duration="12:34", local="ASR 4m12s")
        self.assertIn("视频：demo.mp4", text)
        self.assertIn("总费用：5.020 CNY", text)
        self.assertIn("缓存命中率 50.0%", text)
        self.assertIn("本地计算：ASR 4m12s（0 元）", text)
        self.assertIn("翻译", text)


class TestDefaultTableMatchesUserTable(unittest.TestCase):
    """把用户给的价目表钉死在用例里，防止有人手滑改错。"""

    def test_numbers(self):
        model = pricing.DEFAULT_PRICING["models"]["deepseek-flash"]
        self.assertEqual(model["input_cache_hit"], {"peak": 0.04, "off_peak": 0.02})
        self.assertEqual(model["input_cache_miss"], {"peak": 2.0, "off_peak": 1.0})
        self.assertEqual(model["output"], {"peak": 8.0, "off_peak": 4.0})

    def test_windows(self):
        windows = pricing.DEFAULT_PRICING["windows"]
        self.assertEqual(windows["peak"], ["09:00-12:00", "14:00-18:00"])
        self.assertEqual(windows["weekdays"], [0, 1, 2, 3, 4])
        self.assertIn("2026-10-01..2026-10-07", windows["holidays"])


if __name__ == "__main__":
    unittest.main()


class TestUsageExtraction(unittest.TestCase):
    """从 API usage 里取缓存命中/未命中/输出：兼容 DeepSeek 与 OpenAI 两种字段。"""

    def test_deepseek_shape(self):
        usage = SimpleNamespace(
            prompt_tokens=1000, completion_tokens=200,
            prompt_cache_hit_tokens=900, prompt_cache_miss_tokens=100,
        )
        self.assertEqual(
            pricing.extract_usage(usage),
            {"cache_hit": 900, "cache_miss": 100, "output": 200},
        )

    def test_openai_details_shape(self):
        usage = SimpleNamespace(
            prompt_tokens=1000, completion_tokens=50,
            prompt_tokens_details=SimpleNamespace(cached_tokens=400),
        )
        self.assertEqual(
            pricing.extract_usage(usage),
            {"cache_hit": 400, "cache_miss": 600, "output": 50},
        )

    def test_dict_shape(self):
        usage = {"prompt_tokens": 10, "completion_tokens": 2,
                 "prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 4}
        self.assertEqual(
            pricing.extract_usage(usage),
            {"cache_hit": 6, "cache_miss": 4, "output": 2},
        )

    def test_missing_fields_fall_back_to_assumed_rate(self):
        usage = {"prompt_tokens": 1000, "completion_tokens": 10}
        result = pricing.extract_usage(usage, assumed_cache_hit_rate=0.5)
        self.assertEqual(result["cache_hit"], 500)
        self.assertEqual(result["cache_miss"], 500)

    def test_none_usage_is_zero(self):
        self.assertEqual(
            pricing.extract_usage(None),
            {"cache_hit": 0, "cache_miss": 0, "output": 0},
        )


class TestLedgerRuntime(unittest.TestCase):
    """每个视频一份台账：start_video → 逐次记账 → 落盘 → 报表。"""

    def setUp(self):
        pricing.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_path = os.path.join(self.tmp.name, "log", "cost_ledger.json")
        self.report_path = os.path.join(self.tmp.name, "log", "cost_report.txt")
        self._patches = [
            mock.patch.object(pricing, "LEDGER_PATH", self.ledger_path),
            mock.patch.object(pricing, "REPORT_PATH", self.report_path),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()
        pricing.reset()
        self.tmp.cleanup()

    def test_start_video_resets_entries(self):
        ledger = pricing.start_video("a.mp4")
        ledger.add("翻译", cache_hit=1, cache_miss=1, output=1, at=PEAK)
        new_ledger = pricing.start_video("b.mp4")
        self.assertEqual(new_ledger.video, "b.mp4")
        self.assertEqual(new_ledger.entries, [])

    def test_record_response_usage_adds_entry_and_saves(self):
        pricing.start_video("demo.mp4")
        usage = SimpleNamespace(
            prompt_tokens=1000, completion_tokens=200,
            prompt_cache_hit_tokens=900, prompt_cache_miss_tokens=100,
        )
        entry = pricing.record_response_usage("翻译", usage, model="deepseek-flash", at=PEAK)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["tokens"]["input_cache_hit"], 900)
        self.assertEqual(entry["stage"], "翻译")
        with open(self.ledger_path, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(data["summary"]["calls"], 1)
        self.assertEqual(data["summary"]["video"], "demo.mp4")
        self.assertGreater(data["summary"]["amount"], 0)

    def test_record_usage_never_raises(self):
        pricing.start_video("demo.mp4")
        self.assertIsNotNone(pricing.record_response_usage("翻译", None))
        entry = pricing.record_response_usage("翻译", None)
        self.assertEqual(entry["amount"], 0.0)

    def test_write_report(self):
        pricing.start_video("demo.mp4")
        pricing.record_response_usage(
            "翻译",
            SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=1_000_000,
                            prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000),
            at=OFF,
        )
        text = pricing.write_report(video="demo.mp4", duration="12:34")
        self.assertIn("总费用：5.000 CNY", text)
        self.assertTrue(os.path.isfile(self.report_path))

    def test_write_report_without_entries_is_empty(self):
        pricing.start_video("empty.mp4")
        self.assertEqual(pricing.write_report(), "")
        self.assertFalse(os.path.exists(self.report_path))

    def test_active_ledger_autocreates(self):
        self.assertIsNotNone(pricing.active_ledger())
        pricing.reset()
        self.assertIsNone(pricing.active_ledger(create=False))
class TestArchivedCost(unittest.TestCase):
    """回读 results/<名>/details 里归档的费用：台账优先，旧结果退回 task.json。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "results" / "demo"
        self.details = self.root / "details"
        self.details.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _ledger(self, entries):
        ledger = pricing.Ledger(video="demo.mp4")
        for entry in entries:
            ledger.entries.append(entry)
        return ledger

    def test_reads_archived_ledger(self):
        ledger = self._ledger([
            pricing.cost(cache_hit=1_000, cache_miss=2_000, output=300,
                         at=OFF, tier="off_peak", stage="summary"),
            pricing.cost(cache_hit=500, cache_miss=4_000, output=700,
                         at=PEAK, tier="peak", stage="translate"),
        ])
        (self.details / "cost_ledger.json").write_text(ledger.to_json(), encoding="utf-8")
        (self.details / "task.json").write_text(
            json.dumps({"video": "demo.mp4", "amount": 9.9, "seconds": 123.0}),
            encoding="utf-8")

        report = pricing.read_archived_cost(self.root, video="ignored.mp4", amount=8.8)
        self.assertEqual(report["source"], "ledger")
        self.assertEqual(report["video"], "demo.mp4")
        self.assertEqual(report["calls"], 2)
        self.assertEqual(report["tiers"], {"peak": 1, "off_peak": 1})
        self.assertEqual([group["stage"] for group in report["by_stage"]],
                         ["summary", "translate"])
        self.assertAlmostEqual(report["amount"], ledger.amount, places=6)
        self.assertAlmostEqual(report["seconds"], 123.0, places=3)
        self.assertTrue(report["ledger_path"].endswith("cost_ledger.json"))
        self.assertEqual(report["notes"], [])

    def test_ledger_under_log_subdir_is_found(self):
        ledger = self._ledger([
            pricing.cost(cache_hit=1, cache_miss=2, output=3, at=OFF, tier="off_peak"),
        ])
        (self.details / "log").mkdir()
        (self.details / "log" / "cost_ledger.json").write_text(
            ledger.to_json(), encoding="utf-8")
        report = pricing.read_archived_cost(self.root)
        self.assertEqual(report["source"], "ledger")
        self.assertEqual(report["calls"], 1)

    def test_falls_back_to_task_json(self):
        (self.details / "task.json").write_text(
            json.dumps({"video": "demo.mp4", "amount": 0.0123, "seconds": 60.0}),
            encoding="utf-8")
        report = pricing.read_archived_cost(self.root, video="demo.mp4", amount=9.9)
        self.assertEqual(report["source"], "task")
        self.assertAlmostEqual(report["amount"], 0.0123, places=6)
        self.assertEqual(report["calls"], 0)
        self.assertTrue(any("task.json" in note for note in report["notes"]))

    def test_corrupt_ledger_falls_back_and_explains(self):
        (self.details / "cost_ledger.json").write_text("{not json", encoding="utf-8")
        (self.details / "task.json").write_text(
            json.dumps({"amount": 0.5}), encoding="utf-8")
        report = pricing.read_archived_cost(self.root)
        self.assertEqual(report["source"], "task")
        self.assertAlmostEqual(report["amount"], 0.5, places=6)
        self.assertTrue(any("无法解析" in note for note in report["notes"]))

    def test_empty_ledger_reports_zero(self):
        (self.details / "cost_ledger.json").write_text(
            json.dumps({"summary": {"video": "demo.mp4"}, "entries": []}),
            encoding="utf-8")
        (self.details / "task.json").write_text(
            json.dumps({"amount": 0.5}), encoding="utf-8")
        report = pricing.read_archived_cost(self.root)
        self.assertEqual(report["source"], "ledger")
        self.assertEqual(report["amount"], 0.0)
        self.assertTrue(any("没有调用记录" in note for note in report["notes"]))

    def test_without_result_dir_uses_queue_amount(self):
        report = pricing.read_archived_cost(None, video="x.mp4", amount=0.25)
        self.assertEqual(report["source"], "queue")
        self.assertAlmostEqual(report["amount"], 0.25, places=6)
        self.assertTrue(any("归档" in note for note in report["notes"]))

    def test_report_file_is_preferred_verbatim(self):
        ledger = self._ledger([
            pricing.cost(cache_hit=1, cache_miss=2, output=3, at=OFF, tier="off_peak"),
        ])
        (self.details / "cost_ledger.json").write_text(ledger.to_json(), encoding="utf-8")
        (self.details / "cost_report.txt").write_text("原始报表内容", encoding="utf-8")
        report = pricing.read_archived_cost(self.root)
        self.assertEqual(report["report_text"], "原始报表内容")
        self.assertTrue(report["report_path"].endswith("cost_report.txt"))

    def test_report_is_rebuilt_when_missing(self):
        ledger = self._ledger([
            pricing.cost(cache_hit=1_000_000, cache_miss=1_000_000, output=1_000_000,
                         at=OFF, tier="off_peak", stage="翻译"),
        ])
        (self.details / "cost_ledger.json").write_text(ledger.to_json(), encoding="utf-8")
        report = pricing.read_archived_cost(self.root, seconds=90.0)
        self.assertIn("视频：", report["report_text"])
        self.assertIn("总费用：", report["report_text"])
        self.assertIn("1分30秒", report["report_text"])


class TestLedgerFileParsing(unittest.TestCase):
    def test_load_ledger_data_rejects_garbage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cost_ledger.json"
            path.write_text("{oops", encoding="utf-8")
            self.assertIsNone(pricing.load_ledger_data(path))
            path.write_text(json.dumps({"entries": "nope"}), encoding="utf-8")
            self.assertIsNone(pricing.load_ledger_data(path))
            path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
            self.assertIsNone(pricing.load_ledger_data(path))
            self.assertIsNone(pricing.load_ledger_data(Path(tmp) / "missing.json"))

    def test_load_ledger_data_accepts_missing_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cost_ledger.json"
            path.write_text(json.dumps({"entries": []}), encoding="utf-8")
            data = pricing.load_ledger_data(path)
            self.assertIsNotNone(data)
            self.assertEqual(data["entries"], [])
            self.assertEqual(data["summary"], {})

    def test_summarize_entries_tolerates_missing_fields(self):
        summary = pricing.summarize_entries([
            {},
            {"tokens": {"output": 10}, "amount": 0.01, "stage": "", "tier": "peak"},
            "not-a-dict",
            {"tokens": {"input_cache_hit": 30, "input_cache_miss": 70}},
        ])
        self.assertEqual(summary["calls"], 3)
        self.assertEqual(summary["tokens"]["output"], 10)
        self.assertEqual(summary["tokens"]["input_cache_hit"], 30)
        self.assertEqual(summary["tiers"]["peak"], 1)
        self.assertEqual(summary["by_stage"][0]["stage"], "(未标注)")
        self.assertAlmostEqual(summary["cache_hit_rate"], 0.3, places=6)
        self.assertAlmostEqual(summary["amount"], 0.01, places=6)
