"""LLM 账户余额不足（HTTP 402 / insufficient_quota 等）全链路回归测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import duration_estimate, engine, task_queue  # noqa: E402
from core import ask_gpt as ask_module  # noqa: E402
from core.task_runner import InsufficientBalanceError, TaskRunner  # noqa: E402


class _FakeApiError(Exception):
    def __init__(self, message: str = "", *, status_code: int | None = None,
                 code: str | None = None, err_type: str | None = None,
                 body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.type = err_type
        self.body = body


class TestBalanceErrorDetection(unittest.TestCase):
    def test_positive_cases(self):
        deepseek_402 = _FakeApiError(
            "Error code: 402 - {'error': {'message': 'Insufficient Balance', 'type': 'insufficient_balance_error'}}",
            status_code=402,
            body={"error": {"message": "Insufficient Balance", "type": "insufficient_balance_error",
                            "code": "insufficient_balance_error"}},
        )
        openai_quota = _FakeApiError(
            "You exceeded your current quota, please check your plan and billing details.",
            status_code=429,
            code="insufficient_quota",
            body={"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}},
        )
        cn_overdue = _FakeApiError("请求失败：账户已欠费，请充值后再试", status_code=403)
        wrapped = RuntimeError("outer")
        wrapped.__cause__ = deepseek_402

        for err in (
            InsufficientBalanceError("余额不足"),
            deepseek_402,
            openai_quota,
            cn_overdue,
            wrapped,
        ):
            self.assertTrue(ask_module.is_insufficient_balance_error(err), repr(err))

        detail = ask_module.format_balance_error_detail(deepseek_402)
        self.assertIn("402", detail)
        self.assertIn("Insufficient Balance", detail)

    def test_negative_cases_not_misclassified(self):
        rate_limit = _FakeApiError(
            "Error code: 429 - Too Many Requests",
            status_code=429,
            code="rate_limit_exceeded",
            body={"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
        )
        auth_err = _FakeApiError("Incorrect API key provided", status_code=401, code="invalid_api_key")
        server_err = _FakeApiError("Internal Server Error", status_code=500)
        timeout_err = TimeoutError("timed out")

        for err in (rate_limit, auth_err, server_err, timeout_err):
            self.assertFalse(ask_module.is_insufficient_balance_error(err), repr(err))


class TestAskGptFastFailOn402(unittest.TestCase):
    def test_402_fails_fast_without_retry_or_sleep(self):
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                402,
                json={
                    "error": {
                        "message": "Insufficient Balance",
                        "type": "insufficient_balance_error",
                        "code": "insufficient_balance_error",
                    }
                },
            )

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        real_openai = ask_module.OpenAI

        def fake_openai(*args, **kwargs):
            kwargs.setdefault("http_client", http_client)
            return real_openai(*args, **kwargs)

        def fake_load(key):
            if key == "api":
                return {"key": "test-key", "base_url": "http://127.0.0.1/v1", "model": "deepseek-chat"}
            if key == "llm_support_json":
                return []
            raise KeyError(key)

        try:
            with mock.patch.object(ask_module, "load_key", side_effect=fake_load), \
                 mock.patch.object(ask_module, "OpenAI", side_effect=fake_openai), \
                 mock.patch.object(ask_module.time, "sleep") as sleep_mock:
                with self.assertRaises(InsufficientBalanceError):
                    ask_module.ask_gpt("hello", response_json=False, log_title=None, use_cache=False)
            self.assertEqual(calls, 1, "402 余额不足不应重试")
            sleep_mock.assert_not_called()
        finally:
            http_client.close()


class TestTaskRunnerBalanceAbort(unittest.TestCase):
    def test_runner_sets_insufficient_balance_state(self):
        runner = TaskRunner()
        runner.start([
            ("术语提取", lambda: (_ for _ in ()).throw(InsufficientBalanceError("HTTP 402: Insufficient Balance"))),
        ])
        self.assertTrue(runner.wait(2))
        self.assertEqual(runner.state, "insufficient_balance")
        self.assertTrue(runner.is_done)
        self.assertIn("402", runner.balance_error)

    def test_signal_balance_error_aborts_concurrent_checks(self):
        runner = TaskRunner()
        seen = {}

        def step():
            TaskRunner.signal_balance_error("余额已用尽")
            try:
                TaskRunner.check_balance_abort()
            except InsufficientBalanceError as err:
                seen["abort"] = str(err)
            try:
                TaskRunner.check_cancel()
            except InsufficientBalanceError as err:
                seen["cancel"] = str(err)
                raise

        runner.start([("翻译", step)])
        self.assertTrue(runner.wait(2))
        self.assertEqual(runner.state, "insufficient_balance")
        self.assertEqual(seen.get("abort"), "余额已用尽")
        self.assertEqual(seen.get("cancel"), "余额已用尽")


class TestCoreModulesPropagateBalanceError(unittest.TestCase):
    def test_utterance_translate_group_does_not_split_or_fallback(self):
        from core import utterance_mode

        with mock.patch.object(
            utterance_mode, "ask_gpt", side_effect=InsufficientBalanceError("402")
        ) as mocked:
            with self.assertRaises(InsufficientBalanceError):
                utterance_mode._translate_group(
                    [{"text": "first sentence"}, {"text": "second sentence"}],
                    None, "简体中文", "",
                )
        self.assertEqual(mocked.call_count, 1)

    def test_step4_2_translate_lines_resilient_propagates(self):
        from core import step4_2_translate_all

        with mock.patch.object(
            step4_2_translate_all, "translate_lines",
            side_effect=InsufficientBalanceError("402"),
        ) as mocked:
            with self.assertRaises(InsufficientBalanceError):
                step4_2_translate_all._translate_lines_resilient(
                    "line1\nline2", None, None, None, None, 0
                )
        self.assertEqual(mocked.call_count, 1)

    def test_step5_2_polish_propagates(self):
        from core import step5_2_polish_subs

        with mock.patch.object(
            step5_2_polish_subs, "ask_gpt", side_effect=InsufficientBalanceError("402")
        ):
            with self.assertRaises(InsufficientBalanceError):
                step5_2_polish_subs._audit_info_changes([(0, "src", "tr")], {
                    "audit_calls": 0, "audit_flagged": 0, "audit_failed": 0,
                })
            with self.assertRaises(InsufficientBalanceError):
                step5_2_polish_subs._process_polish_batch(
                    1, [0], ["src"], ["tr"], None, 0.7, None
                )

    def test_step5_splitforsub_propagates(self):
        from core import step5_splitforsub, subtitle_limits

        limits = subtitle_limits.SubtitleLimits(
            src_limit=10, tr_limit=10, src_unit="width", label="test"
        )
        with mock.patch.object(
            step5_splitforsub, "translation_first_enabled", return_value=False
        ), mock.patch.object(
            step5_splitforsub, "use_llm_sentence_split", return_value=True
        ), mock.patch.object(
            step5_splitforsub, "split_sentence", return_value="part1\npart2"
        ), mock.patch.object(
            step5_splitforsub, "ask_gpt", side_effect=InsufficientBalanceError("402")
        ), mock.patch.object(
            step5_splitforsub, "load_key_or",
            side_effect=lambda k, default=None: default,
        ):
            with self.assertRaises(InsufficientBalanceError):
                step5_splitforsub.split_align_subs(
                    ["a very long source sentence that must split"],
                    ["一条很长很长一定要切分的译文句子"],
                    limits=limits,
                    translation_first=False,
                )

    def test_subtitle_trim_propagates(self):
        from core import subtitle_trim

        with mock.patch.object(subtitle_trim, "ESTIMATOR", object()), \
             mock.patch.object(subtitle_trim, "estimate_duration", return_value=10.0), \
             mock.patch.object(subtitle_trim, "load_key", return_value={"max": 1.0}), \
             mock.patch.object(subtitle_trim, "get_subtitle_trim_prompt", return_value="trim"), \
             mock.patch.object(subtitle_trim, "ask_gpt", side_effect=InsufficientBalanceError("402")):
            with self.assertRaises(InsufficientBalanceError):
                subtitle_trim.check_len_then_trim("这是一句超时字幕", 1.0)


class TestEngineAndArchiveAsrBehavior(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "output"
        self.results = self.root / "results"
        self.video = self.root / "episode 1.mp4"
        self.video.write_bytes(b"video")

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_task_402_after_asr_archives_to_asr_not_failed(self):
        def fake_asr():
            (self.workspace / "src.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")

        def fake_summary():
            raise InsufficientBalanceError("LLM API 账户余额不足（HTTP 402: Insufficient Balance）")

        with mock.patch.object(engine, "results_root", return_value=self.results), \
             mock.patch.object(engine, "load_key_or", side_effect=lambda k, d=None: d), \
             mock.patch.object(engine, "build_steps", return_value=[
                 ("转录（ASR）", fake_asr),
                 ("术语提取", fake_summary),
             ]):
            res = engine.run_task(self.video, workspace=str(self.workspace), log=lambda _m: None)

        self.assertTrue(res.insufficient_balance)
        self.assertTrue(res.asr_completed)
        self.assertFalse(res.ok)
        self.assertTrue(Path(res.result_dir).name.endswith("_asr"), res.result_dir)
        self.assertFalse((self.results / "episode 1_failed").exists())
        meta = json.loads((Path(res.result_dir) / "details" / "task.json").read_text(encoding="utf-8"))
        self.assertTrue(meta["insufficient_balance"])
        self.assertTrue(meta["asr_completed"])

    def test_run_task_asr_only_runs_single_step_and_cleans_on_full_success(self):
        calls = []

        def fake_asr():
            calls.append("asr")
            (self.workspace / "src.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")

        def fake_translate():
            calls.append("translate")
            (self.workspace / "trans.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")

        with mock.patch.object(engine, "results_root", return_value=self.results), \
             mock.patch.object(engine, "load_key_or", side_effect=lambda k, d=None: d), \
             mock.patch("core.step2_asr.transcribe", side_effect=fake_asr):
            res_asr = engine.run_task(
                self.video, workspace=str(self.workspace), log=lambda _m: None, asr_only=True
            )

        self.assertEqual(calls, ["asr"])
        self.assertTrue(res_asr.asr_only)
        self.assertTrue(res_asr.asr_completed)
        self.assertFalse(res_asr.ok)
        self.assertTrue(Path(res_asr.result_dir).name.endswith("_asr"))

        # duration_estimate 不应把 _asr / _skipped 当成完整历史样本
        (Path(res_asr.result_dir) / "details" / "task.json").write_text(
            json.dumps({
                "source": str(self.video),
                "ok": False,
                "asr_only": True,
                "duration": 100.0,
                "seconds": 12.0,
            }),
            encoding="utf-8",
        )
        added = duration_estimate.backfill_from_results(
            self.results, path=self.root / "est_history.json"
        )
        self.assertEqual(added, 0)

        # 随后完整成功：不复用 _asr 目录，并清理旧 _asr 目录
        with mock.patch.object(engine, "results_root", return_value=self.results), \
             mock.patch.object(engine, "load_key_or", side_effect=lambda k, d=None: d), \
             mock.patch.object(engine, "build_steps", return_value=[
                 ("转录（ASR）", fake_asr),
                 ("翻译", fake_translate),
             ]):
            res_ok = engine.run_task(self.video, workspace=str(self.workspace), log=lambda _m: None)

        self.assertTrue(res_ok.ok)
        self.assertEqual(Path(res_ok.result_dir).name, "episode 1")
        self.assertFalse((self.results / "episode 1_asr").exists())


class TestQueueBalanceAndAsrOnlyStates(unittest.TestCase):
    def test_statuses_persist_and_legacy_402_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.json"
            task_queue.save_queue([
                task_queue.QueueItem(path="a.mp4", status=task_queue.WAITING_BALANCE, error="402"),
                task_queue.QueueItem(path="b.mp4", status=task_queue.ASR_ONLY, error="仅完成ASR"),
            ], path)
            loaded = task_queue.load_queue(path)
            self.assertEqual(loaded[0].status, task_queue.WAITING_BALANCE)
            self.assertEqual(loaded[1].status, task_queue.ASR_ONLY)

            # 旧版本记成 failed 的 402 自动迁移，普通 failed 不迁移
            path.write_text(
                json.dumps({
                    "items": [
                        {
                            "path": "old_402.mp4",
                            "status": "failed",
                            "error": "Exception: Error code: 402 - insufficient_balance_error",
                        },
                        {
                            "path": "old_boom.mp4",
                            "status": "failed",
                            "error": "RuntimeError: boom",
                        },
                    ]
                }),
                encoding="utf-8",
            )
            migrated = task_queue.load_queue(path)
            self.assertEqual(migrated[0].status, task_queue.WAITING_BALANCE)
            self.assertEqual(migrated[1].status, task_queue.FAILED)


if __name__ == "__main__":
    unittest.main()
