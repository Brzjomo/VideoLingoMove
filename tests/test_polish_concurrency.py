"""润色批次并发：顺序不丢、行不串、workers 生效。"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import step5_2_polish_subs as p5  # noqa: E402


def run_with(rows, workers):
    """跑一次 polish_lines，返回 (结果, 统计, 观测到的最大并发)。"""
    state = {"active": 0, "max": 0}
    lock = threading.Lock()

    def fake_ask(prompt, **kwargs):
        ids = [int(part) for part in prompt.split(":")[1].split(",")]
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)  # 让并发真的重叠
        with lock:
            state["active"] -= 1
        return {"lines": [{"id": i, "polished": f"P{i}", "changed": True} for i in ids]}

    sources = [f"s{i}" for i in range(rows)]
    translations = [f"t{i}" for i in range(rows)]
    with mock.patch.object(p5, "get_polish_prompt",
                           lambda batch, *a, **k: "P:" + ",".join(str(r[0]) for r in batch)), \
            mock.patch.object(p5, "ask_gpt", side_effect=fake_ask), \
            mock.patch.object(p5, "api_workers", return_value=workers), \
            mock.patch.object(p5.subtitle_split, "polish_ok", return_value=(True, "ok")), \
            mock.patch.object(p5, "_audit_info_changes", return_value=set()), \
            mock.patch.object(p5.eu, "check_cancel", lambda *a, **k: None):
        polished, stats = p5.polish_lines(sources, translations, use_thinking=True)
    return polished, stats, state["max"]


class TestPolishConcurrency(unittest.TestCase):
    def test_order_is_preserved_with_multiple_batches(self):
        rows = 45  # BATCH_SIZE=20 → 3 批
        polished, stats, _ = run_with(rows, workers=3)
        self.assertEqual(polished, [f"P{i}" for i in range(rows)])
        self.assertEqual(stats["batches"], 3)
        self.assertEqual(stats["changed"], rows)

    def test_workers_are_used(self):
        _, _, max_active = run_with(60, workers=3)
        self.assertLessEqual(max_active, 3)
        self.assertGreaterEqual(max_active, 2, "3 个 worker 至少应有两个批次重叠")

    def test_single_worker_is_sequential(self):
        _, _, max_active = run_with(45, workers=1)
        self.assertEqual(max_active, 1)


if __name__ == "__main__":
    unittest.main()
