"""ask_gpt → 计价台账的端到端校验（本地假 OpenAI 服务，不联网）。

钉住三件事：
1. `usage` 里的 `prompt_cache_hit_tokens / prompt_cache_miss_tokens` 被正确读出；
2. 每次调用按 `log_title` 归到阶段，写进当前视频台账并落盘；
3. 金额与 `pricing.cost()` 的口径一致（峰谷按调用时刻）。
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import pricing  # noqa: E402

USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 20,
    "total_tokens": 1020,
    "prompt_cache_hit_tokens": 800,
    "prompt_cache_miss_tokens": 200,
}


class _Handler(BaseHTTPRequestHandler):
    finish_reason = "stop"

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        payload = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                         "finish_reason": type(self).finish_reason}],
            "usage": USAGE,
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestAskGptPricing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        pricing.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_path = os.path.join(self.tmp.name, "cost_ledger.json")
        import core.ask_gpt as ask_module

        self.ask_module = ask_module

        def fake_load(key):
            if key == "api":
                return {"key": "test-key",
                        "base_url": f"http://127.0.0.1:{self.port}/v1",
                        "model": "deepseek-flash"}
            if key == "llm_support_json":
                return []
            raise KeyError(key)

        self.patches = [
            mock.patch.object(pricing, "LEDGER_PATH", self.ledger_path),
            mock.patch.object(pricing, "REPORT_PATH", os.path.join(self.tmp.name, "cost_report.txt")),
            mock.patch.object(ask_module, "load_key", side_effect=fake_load),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        pricing.reset()
        self.tmp.cleanup()

    def test_usage_recorded_with_cache_split(self):
        import core.ask_gpt as ask_module

        pricing.start_video("demo.mp4")
        with mock.patch.object(ask_module, "LOG_FOLDER", self.tmp.name):
            text = ask_module.ask_gpt("ping", response_json=False, log_title="翻译")
        self.assertEqual(text, "OK")

        ledger = pricing.active_ledger()
        self.assertEqual(len(ledger.entries), 1)
        entry = ledger.entries[0]
        self.assertEqual(entry["stage"], "翻译")
        self.assertEqual(entry["tokens"], {"input_cache_hit": 800, "input_cache_miss": 200, "output": 20})
        self.assertEqual(entry["model"], "deepseek-flash")
        # 金额口径一致：同一组 tokens/时刻，cost() 算出来必须相等
        expected = pricing.cost(800, 200, 20, at=None, pricing=ledger.pricing)
        self.assertAlmostEqual(entry["amount"], expected["amount"], places=6)

        with open(self.ledger_path, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(data["summary"]["calls"], 1)
        self.assertEqual(data["summary"]["tokens"]["input_cache_hit"], 800)

    def test_multiple_calls_accumulate(self):
        import core.ask_gpt as ask_module

        pricing.start_video("demo.mp4")
        with mock.patch.object(ask_module, "LOG_FOLDER", self.tmp.name):
            ask_module.ask_gpt("a", response_json=False, log_title="翻译")
            ask_module.ask_gpt("b", response_json=False, log_title="润色")
        summary = pricing.active_ledger().summary()
        self.assertEqual(summary["calls"], 2)
        self.assertEqual({group["stage"] for group in summary["by_stage"]}, {"翻译", "润色"})


    def test_text_response_truncated_raises(self):
        """纯文本输出被 max_tokens 截断时不能静默返回半截。"""
        import core.ask_gpt as ask_module

        pricing.start_video("demo.mp4")
        _Handler.finish_reason = "length"
        try:
            with mock.patch.object(ask_module, "LOG_FOLDER", self.tmp.name):
                with self.assertRaises(Exception) as caught:
                    ask_module.ask_gpt("ping", response_json=False, log_title="utterance_translate")
            self.assertIn("截断", str(caught.exception))
        finally:
            _Handler.finish_reason = "stop"


if __name__ == "__main__":
    unittest.main()
