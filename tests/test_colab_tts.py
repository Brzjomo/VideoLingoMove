"""Unit tests for Google Colab TTS integration (all mocked, no network/GPU required)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.dubbing import colab_api, colab_auth, colab_pool, colab_worker, reference, scheduler  # noqa: E402
from core.task_runner import StopTask  # noqa: E402


class TestColabAuth(unittest.TestCase):
    def test_extract_auth_code_from_raw_and_url(self):
        self.assertEqual(colab_auth.extract_auth_code("4/0AeanS0x"), "4/0AeanS0x")
        self.assertEqual(
            colab_auth.extract_auth_code("http://localhost/?state=abc&code=4/0Axyz&scope=openid"),
            "4/0Axyz",
        )
        with self.assertRaises(colab_auth.ColabAuthError):
            colab_auth.extract_auth_code("   ")
        with self.assertRaises(colab_auth.ColabAuthError):
            colab_auth.extract_auth_code("http://localhost/?error=access_denied")

    def test_proxy_session_and_websocket_kwargs(self):
        sess = colab_auth.build_requests_session("http://127.0.0.1:7890")
        self.assertEqual(sess.proxies["http"], "http://127.0.0.1:7890")
        self.assertEqual(sess.proxies["https"], "http://127.0.0.1:7890")

        ws_http = colab_auth.parse_websocket_proxy("http://user:pw@127.0.0.1:7890")
        self.assertEqual(ws_http["http_proxy_host"], "127.0.0.1")
        self.assertEqual(ws_http["http_proxy_port"], 7890)
        self.assertEqual(ws_http["proxy_type"], "http")
        self.assertEqual(ws_http["http_proxy_auth"], ("user", "pw"))

        ws_socks = colab_auth.parse_websocket_proxy("socks5://127.0.0.1:1080")
        self.assertEqual(ws_socks["proxy_type"], "socks5")

    def test_begin_oauth_and_file_token_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = Path(tmp) / "creds.json"
            mgr = colab_auth.ColabAuthManager(
                auth_mode="oauth2",
                credentials_path=cred_path,
                use_keyring=False,
            )
            self.assertFalse(mgr.status()["signed_in"])
            oauth_sess = mgr.begin_oauth_login()
            self.assertIn("accounts.google.com", oauth_sess.auth_url)
            self.assertEqual(oauth_sess.redirect_uri, colab_auth.REMOTE_REDIRECT_URI)

            # Persist valid fake credentials & read back + logout
            payload = {
                "token": "ya29.fake-token",
                "refresh_token": "1//fake-refresh",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "cid",
                "client_secret": "csec",
                "expiry": "2099-01-01T00:00:00Z",
            }
            mgr._save_stored_token_json(json.dumps(payload))  # noqa: SLF001
            self.assertTrue(mgr.status()["signed_in"])
            self.assertEqual(mgr.get_access_token(), "ya29.fake-token")
            mgr.logout()
            self.assertFalse(mgr.status()["signed_in"])
            self.assertFalse(cred_path.exists())


class TestColabApi(unittest.TestCase):
    def test_strip_xssi_and_default_gpu_selection(self):
        self.assertEqual(colab_api.strip_xssi_prefix(")]}'\n{\"a\":1}"), '{"a":1}')
        self.assertEqual(
            colab_api.choose_default_accelerator(["T4", "L4", "A100"], model_variant="0.5b"),
            "L4",
        )
        self.assertEqual(
            colab_api.choose_default_accelerator(["T4", "A100"], model_variant="tiny"),
            "L4" if False else "A100",
        )
        self.assertEqual(
            colab_api.choose_default_accelerator(["T4"], model_variant="0.5b"),
            "T4",
        )

    def test_account_info_and_runtime_assign_unassign_handshake(self):
        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        fake_auth.status.return_value = {"signed_in": True, "email": "user@example.com"}

        client = colab_api.ColabClient(fake_auth)
        calls = []

        def fake_request(method, url, headers=None, params=None, data=None, json=None, timeout=None):
            calls.append((method, url, dict(headers or {}), dict(params or {})))
            resp = mock.MagicMock()
            resp.ok = True
            resp.status_code = 200
            resp.reason = "OK"
            if url.endswith("/tun/m/ccu-info"):
                resp.text = ")]}'\n" + json_dumps({
                    "currentBalance": 98.5,
                    "consumptionRateHourly": 1.9,
                    "assignmentsCount": 1,
                })
            elif url.endswith("/v1/user-info"):
                resp.text = ")]}'\n" + json_dumps({
                    "subscriptionTier": "SUBSCRIPTION_TIER_PRO",
                    "eligibleGpus": ["T4", "L4", "A100"],
                    "ineligibleGpus": ["H100"],
                })
            elif url.endswith("/tun/m/assign") and method == "GET":
                resp.text = ")]}'\n" + json_dumps({
                    "acc": "L4",
                    "nbh": params["nbh"],
                    "token": "xsrf-123",
                    "variant": "GPU",
                })
            elif url.endswith("/tun/m/assign") and method == "POST":
                self.assertEqual(headers.get("X-Goog-Colab-Token"), "xsrf-123")
                resp.text = ")]}'\n" + json_dumps({
                    "accelerator": "L4",
                    "endpoint": "ep-abc123",
                    "variant": 1,
                    "runtimeProxyInfo": {
                        "token": "proxy-tok-1",
                        "tokenExpiresInSeconds": 3600,
                        "url": "https://ep-abc123.colab.example",
                    },
                })
            elif url.endswith("/tun/m/assignments"):
                resp.text = ")]}'\n" + json_dumps({
                    "assignments": [{
                        "endpoint": "ep-abc123",
                        "runtimeProxyInfo": {
                            "token": "proxy-tok-2",
                            "tokenExpiresInSeconds": 3600,
                            "url": "https://ep-abc123.colab.example",
                        },
                    }]
                })
            elif "/tun/m/unassign/ep-abc123" in url and method == "GET":
                resp.text = ")]}'\n" + json_dumps({"token": "unassign-xsrf"})
            elif "/tun/m/unassign/ep-abc123" in url and method == "POST":
                self.assertEqual(headers.get("X-Goog-Colab-Token"), "unassign-xsrf")
                resp.text = ""
            else:
                resp.text = "{}"
            return resp

        json_dumps = json.dumps
        fake_session = mock.MagicMock()
        fake_session.request.side_effect = fake_request
        with mock.patch.object(client, "_session", return_value=fake_session):
            info = client.get_account_info(model_variant="0.5b")
            self.assertEqual(info.email, "user@example.com")
            self.assertAlmostEqual(info.current_balance, 98.5)
            self.assertEqual(info.eligible_gpus, ["T4", "L4", "A100"])
            self.assertEqual(info.specs[0].name, "L4")

            rt1 = client.assign_runtime(accelerator="L4")
            rt2 = client.assign_runtime(accelerator="L4")
            self.assertNotEqual(rt1.nbh, rt2.nbh)
            self.assertEqual(rt1.proxy_token, "proxy-tok-1")

            client.refresh_runtime_token(rt1)
            self.assertEqual(rt1.proxy_token, "proxy-tok-2")

            client.unassign_runtime(rt1)
            unassign_posts = [c for c in calls if c[0] == "POST" and "unassign" in c[1]]
            self.assertEqual(len(unassign_posts), 1)


class TestColabWorkerAndPool(unittest.TestCase):
    def test_model_variant_inference(self):
        self.assertEqual(reference.infer_local_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b"), "0.5b")
        self.assertEqual(reference.infer_local_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-tiny"), "tiny")
        self.assertEqual(reference.resolve_colab_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-tiny", "follow_local"), "tiny")
        self.assertEqual(reference.resolve_colab_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b", "tiny"), "tiny")

    def test_voice_sync_deduplicates_by_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "custom_voice.wav"
            wav.write_bytes(b"RIFF-fake-wav-payload")
            fake_client = mock.MagicMock()
            fake_client.execute_code.return_value = colab_api.ExecResult(
                ok=True,
                stdout='__MING_COLAB_JSON__: {"ok": true}\n',
            )
            slot = colab_worker.ColabWorkerSlot("colab-1", fake_client)
            slot.runtime = colab_api.ColabRuntime(
                runtime_id="ep1",
                endpoint="ep1",
                nbh="n1",
                accelerator="L4",
                shape="standard",
                variant="GPU",
                proxy_url="https://example",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
                kernel_id="k1",
            )
            voice = {"id": "studio:v1", "name": "自建音色", "audio": str(wav), "text": "你好世界"}
            h1 = slot.sync_voice(voice)
            h2 = slot.sync_voice(voice)
            self.assertEqual(h1, h2)
            self.assertEqual(fake_client.upload_bytes.call_count, 1)

    def test_pool_multi_instance_reuse_and_idle_release(self):
        pool = colab_pool.ColabRuntimePool()

        def fake_start(self_slot, cancel_check=None):
            self_slot.runtime = colab_api.ColabRuntime(
                runtime_id=self_slot.slot_id,
                endpoint=f"ep-{self_slot.slot_id}",
                nbh=self_slot.slot_id,
                accelerator=self_slot.accelerator,
                shape=self_slot.shape,
                variant="GPU",
                proxy_url="https://example",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
                kernel_id="k1",
            )
            self_slot.status = "ready"
            self_slot._script_loaded = True  # noqa: SLF001

        released_ids = []

        def fake_release(self_slot):
            if self_slot.runtime is not None:
                released_ids.append(self_slot.slot_id)
            self_slot.runtime = None
            self_slot.status = "released"

        with (
            mock.patch.object(colab_pool, "load_key_or", return_value=""),
            mock.patch.object(colab_worker.ColabWorkerSlot, "start", fake_start),
            mock.patch.object(colab_worker.ColabWorkerSlot, "release", fake_release),
        ):
            pool.mark_busy()
            slots = pool.acquire_workers(count=2, model_variant="0.5b", accelerator="L4")
            self.assertEqual(len(slots), 2)
            # Re-acquiring with same config reuses warm instances
            slots2 = pool.acquire_workers(count=2, model_variant="0.5b", accelerator="L4")
            self.assertEqual([s.slot_id for s in slots2], [s.slot_id for s in slots])
            self.assertEqual(released_ids, [])

            # Idle 0 minutes releases immediately after mark_idle
            pool.mark_idle(idle_minutes=0.0)
            self.assertEqual(len(released_ids), 2)
            self.assertEqual(pool.snapshot(), [])


class TestTTSScheduler(unittest.TestCase):
    def test_needs_remote_text_norm(self):
        self.assertTrue(scheduler.needs_remote_text_norm("增长了 25% 呢。"))
        self.assertTrue(scheduler.needs_remote_text_norm("总共花了 $100 美元。"))
        self.assertTrue(scheduler.needs_remote_text_norm("今天气温 36.5℃。"))
        self.assertTrue(scheduler.needs_remote_text_norm("第 １ 步。"))
        self.assertFalse(scheduler.needs_remote_text_norm("今天天气真不错，我们一起去散步吧。"))

    def test_zero_duplicate_assignment_and_numeric_priority(self):
        jobs = [
            scheduler.TTSJob(0, "普通句子一。", 2.0, "k0", Path("0.wav"), prefer_remote=False),
            scheduler.TTSJob(1, "增长了 50%。", 2.0, "k1", Path("1.wav"), prefer_remote=True),
            scheduler.TTSJob(2, "普通句子二。", 2.0, "k2", Path("2.wav"), prefer_remote=False),
            scheduler.TTSJob(3, "价格 ￥299 元。", 2.0, "k3", Path("3.wav"), prefer_remote=True),
            scheduler.TTSJob(4, "普通句子三。", 2.0, "k4", Path("4.wav"), prefer_remote=False),
        ]
        sched = scheduler.TTSScheduler(jobs, prefer_numeric_remote=True)
        sched.register_worker("local", "local", "READY")
        sched.register_worker("colab-1", "remote", "READY")
        sched.register_worker("colab-2", "remote", "READY")

        exec_counts = {j.index: 0 for j in jobs}
        lock = threading.Lock()

        def worker_fn(wid: str, kind: str, delay: float):
            while True:
                job = sched.claim_next(wid, kind)
                if job is None:
                    break
                with lock:
                    exec_counts[job.index] += 1
                time.sleep(delay)
                sched.report_success(wid, job.index, 1.0)

        threads = [
            threading.Thread(target=worker_fn, args=("local", "local", 0.02)),
            threading.Thread(target=worker_fn, args=("colab-1", "remote", 0.01)),
            threading.Thread(target=worker_fn, args=("colab-2", "remote", 0.01)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        self.assertTrue(all(count == 1 for count in exec_counts.values()), exec_counts)
        self.assertIn(jobs[1].worker_label, ("colab-1", "colab-2"))
        self.assertIn(jobs[3].worker_label, ("colab-1", "colab-2"))

    def test_failed_job_reassigned_to_healthy_worker_without_retrying_done(self):
        jobs = [
            scheduler.TTSJob(0, "句子零。", 2.0, "k0", Path("0.wav"), prefer_remote=False),
            scheduler.TTSJob(1, "增长 12%。", 2.0, "k1", Path("1.wav"), prefer_remote=True),
        ]
        sched = scheduler.TTSScheduler(jobs, prefer_numeric_remote=True)
        sched.register_worker("colab-1", "remote", "READY")
        sched.register_worker("colab-2", "remote", "READY")

        j = sched.claim_next("colab-1", "remote")
        self.assertEqual(j.index, 1)
        requeued = sched.report_failure("colab-1", 1, "disconnect", retryable=True)
        self.assertTrue(requeued)
        sched.set_worker_state("colab-1", "DEAD")

        j2 = sched.claim_next("colab-2", "remote")
        self.assertEqual(j2.index, 1)
        sched.report_success("colab-2", 1, 1.5)
        j3 = sched.claim_next("colab-2", "remote")
        self.assertEqual(j3.index, 0)
        sched.report_success("colab-2", 0, 1.2)
        self.assertIsNone(sched.claim_next("colab-2", "remote"))

    def test_local_waits_for_starting_remote_then_falls_back_only_when_dead(self):
        jobs = [
            scheduler.TTSJob(0, "普通句。", 2.0, "k0", Path("0.wav"), prefer_remote=False),
            scheduler.TTSJob(1, "数值 99%。", 2.0, "k1", Path("1.wav"), prefer_remote=True),
        ]
        logs = []
        sched = scheduler.TTSScheduler(jobs, prefer_numeric_remote=True, log=logs.append)
        sched.register_worker("local", "local", "READY")
        sched.register_worker("colab-1", "remote", "STARTING")

        # Local takes non-numeric job first
        j0 = sched.claim_next("local", "local")
        self.assertEqual(j0.index, 0)
        sched.report_success("local", 0, 1.0)

        # While colab-1 is STARTING, local must wait and only take job 1 after colab-1 becomes DEAD
        claimed = []

        def local_wait_and_claim():
            claimed.append(sched.claim_next("local", "local"))

        t = threading.Thread(target=local_wait_and_claim)
        t.start()
        time.sleep(0.15)
        self.assertEqual(claimed, [])  # still waiting for remote!
        sched.set_worker_state("colab-1", "DEAD")
        t.join(timeout=3)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].index, 1)
        self.assertTrue(any("本地兜底" in msg for msg in logs))

    def test_cancel_check_raises_stop_task(self):
        jobs = [
            scheduler.TTSJob(0, "数值 10%。", 2.0, "k0", Path("0.wav"), prefer_remote=True),
        ]
        sched = scheduler.TTSScheduler(jobs, prefer_numeric_remote=True)
        sched.register_worker("local", "local", "READY")
        sched.register_worker("colab-1", "remote", "STARTING")

        def stop_now():
            raise StopTask()

        with self.assertRaises(StopTask):
            sched.claim_next("local", "local", cancel_check=stop_now)


if __name__ == "__main__":
    unittest.main()
