"""计价引擎：峰谷时段、缓存命中/未命中/输出三类单价、台账汇总与报表。

价目口径来自用户确认的 DeepSeek 价目表（元 / 百万 tokens）：

    输入（缓存命中）   空闲 0.02   高峰 0.04
    输入（未命中）     空闲 1.00   高峰 2.00
    输出               空闲 4.00   高峰 8.00

时段默认：高峰 08:30–00:30、空闲 00:30–08:30（Asia/Shanghai，跨零点）。

全部离线：不联网、不读真实 config，价目表与时间都显式传入。
"""

import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import pricing  # noqa: E402

PEAK = dt.datetime(2026, 1, 2, 9, 0)    # 09:00 → 高峰
OFF = dt.datetime(2026, 1, 2, 3, 0)     # 03:00 → 空闲


class TestWindows(unittest.TestCase):
    def test_parse_window_ok(self):
        self.assertEqual(pricing.parse_window("08:30-00:30"), (510, 30))
        self.assertEqual(pricing.parse_window("00:00-00:00"), (0, 0))

    def test_parse_window_bad_format(self):
        for bad in ("08:30", "8:30-0:30-1:00", "aa:bb-01:00", "24:00-01:00", "08:60-09:00"):
            with self.assertRaises(ValueError):
                pricing.parse_window(bad)

    def test_window_contains_wraps_midnight(self):
        start, end = pricing.parse_window("08:30-00:30")
        self.assertTrue(pricing._window_contains(start, end, 9 * 60))
        self.assertTrue(pricing._window_contains(start, end, 23 * 60 + 59))
        self.assertTrue(pricing._window_contains(start, end, 29))
        self.assertFalse(pricing._window_contains(start, end, 30))
        self.assertFalse(pricing._window_contains(start, end, 8 * 60 + 29))

    def test_window_contains_same_start_end_is_all_day(self):
        self.assertTrue(pricing._window_contains(60, 60, 0))
        self.assertTrue(pricing._window_contains(60, 60, 23 * 60 + 59))


class TestTier(unittest.TestCase):
    def tier(self, hour, minute=0):
        when = dt.datetime(2026, 1, 2, hour, minute)
        return pricing.tier_at(when, timezone="Asia/Shanghai")

    def test_boundaries(self):
        self.assertEqual(self.tier(8, 29), "off_peak")
        self.assertEqual(self.tier(8, 30), "peak")
        self.assertEqual(self.tier(12, 0), "peak")
        self.assertEqual(self.tier(0, 29), "peak")
        self.assertEqual(self.tier(0, 30), "off_peak")
        self.assertEqual(self.tier(7, 0), "off_peak")

    def test_gap_between_windows_counts_as_peak(self):
        # 只配了空闲窗口、且当前时间不在其中 → 按高峰（宁高勿低）
        tier = pricing.tier_at(
            dt.datetime(2026, 1, 2, 12, 0),
            windows={"off_peak": "00:30-08:30"},
            timezone="Asia/Shanghai",
        )
        self.assertEqual(tier, "peak")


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
        self.assertEqual(entry["model"], "deepseek-chat")


class TestPriceTable(unittest.TestCase):
    def test_partial_override_keeps_other_fields(self):
        merged = pricing.merge_pricing(
            {"models": {"deepseek-chat": {"output": {"peak": 9.0}}}}
        )
        models = merged["models"]["deepseek-chat"]
        self.assertEqual(models["output"]["peak"], 9.0)
        self.assertEqual(models["output"]["off_peak"], 4.0)      # 默认值保留
        self.assertEqual(models["input_cache_hit"]["peak"], 0.04)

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
        self.assertEqual(pricing.resolve_model(merged, "deepseek-reasoner"), "deepseek-chat")

    def test_prefix_match(self):
        merged = pricing.merge_pricing({"models": {"deepseek-chat": {}, "other": {}}})
        self.assertEqual(pricing.resolve_model(merged, "deepseek-chat-0324"), "deepseek-chat")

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


if __name__ == "__main__":
    unittest.main()
