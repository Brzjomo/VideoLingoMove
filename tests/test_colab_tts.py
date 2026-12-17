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

from core.dubbing import colab_api, colab_auth, colab_pool, colab_worker, reference, scheduler, timeline  # noqa: E402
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

    def test_ssl_context_and_requests_session_adapter(self):
        import ssl

        ctx = colab_auth.build_colab_ssl_context()
        if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
            self.assertTrue(ctx.options & ssl.OP_IGNORE_UNEXPECTED_EOF)
        sess = colab_auth.build_requests_session("")
        adapter = sess.get_adapter("https://8080-test.prod.r.colab.dev")
        self.assertIsInstance(adapter, colab_auth._ColabHTTPAdapter)  # noqa: SLF001
        sess.close()

    def test_parse_websocket_proxy_falls_back_to_system_proxies(self):
        import urllib.request

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                urllib.request,
                "getproxies",
                return_value={"https": "http://127.0.0.1:7892"},
            ),
        ):
            ws_sys = colab_auth.parse_websocket_proxy("")
        self.assertEqual(ws_sys["http_proxy_host"], "127.0.0.1")
        self.assertEqual(ws_sys["http_proxy_port"], 7892)
        self.assertEqual(ws_sys["proxy_type"], "http")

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

    def test_refresh_creds_retries_transient_ssl_and_does_not_retry_refresh_error(self):
        import requests
        from google.auth.exceptions import RefreshError

        with tempfile.TemporaryDirectory() as tmp:
            mgr = colab_auth.ColabAuthManager(
                auth_mode="oauth2",
                credentials_path=Path(tmp) / "creds.json",
                use_keyring=False,
            )
            creds = mock.MagicMock()
            creds.refresh.side_effect = [
                requests.exceptions.SSLError("TLS/SSL connection has been closed (EOF)"),
                requests.exceptions.ConnectionError("reset"),
                None,
            ]
            with mock.patch.object(colab_auth.time, "sleep") as sleep_mock:
                out = mgr._refresh_creds(creds)  # noqa: SLF001
            self.assertIs(out, creds)
            self.assertEqual(creds.refresh.call_count, 3)
            self.assertEqual(sleep_mock.call_count, 2)

            bad_creds = mock.MagicMock()
            bad_creds.refresh.side_effect = RefreshError("invalid_grant")
            with mock.patch.object(colab_auth.time, "sleep") as sleep_mock:
                with self.assertRaises(colab_auth.ColabAuthError):
                    mgr._refresh_creds(bad_creds)  # noqa: SLF001
            self.assertEqual(bad_creds.refresh.call_count, 1)
            self.assertEqual(sleep_mock.call_count, 0)


class TestColabApi(unittest.TestCase):
    def test_strip_xssi_and_default_gpu_selection(self):
        self.assertEqual(colab_api.strip_xssi_prefix(")]}'\n{\"a\":1}"), '{"a":1}')
        self.assertEqual(
            colab_api.choose_default_accelerator(["T4", "L4", "A100"], model_variant="0.5b"),
            "T4",
        )
        self.assertEqual(
            colab_api.choose_default_accelerator(["T4", "A100"], model_variant="tiny"),
            "L4" if False else "A100",
        )
        self.assertEqual(
            colab_api.choose_default_accelerator(["T4"], model_variant="0.5b"),
            "T4",
        )
        self.assertEqual(
            colab_api.ordered_accelerators(["T4", "L4", "A100"], model_variant="0.5b"),
            ["T4", "L4", "A100"],
        )
        self.assertEqual(
            colab_api.ordered_accelerators(["T4", "L4", "A100"], model_variant="tiny"),
            ["L4", "A100", "T4"],
        )
        self.assertNotIn("3080", colab_api.GPU_CATALOG["L4"]["note"])
        self.assertIn("G4", colab_api.HIGH_MEM_ONLY_ACCELERATORS)
        self.assertIn("L4", colab_api.HIGH_MEM_ONLY_ACCELERATORS)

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
            self.assertEqual(info.specs[0].name, "T4")

            rt1 = client.assign_runtime(accelerator="L4")
            rt2 = client.assign_runtime(accelerator="L4")
            self.assertNotEqual(rt1.nbh, rt2.nbh)
            self.assertEqual(rt1.proxy_token, "proxy-tok-1")

            client.refresh_runtime_token(rt1)
            self.assertEqual(rt1.proxy_token, "proxy-tok-2")

            client.unassign_runtime(rt1)
            unassign_posts = [c for c in calls if c[0] == "POST" and "unassign" in c[1]]
            self.assertEqual(len(unassign_posts), 1)

    def test_create_kernel_retries_on_transient_ssl_eof(self):
        import requests

        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="secret-jwt",
            token_expires_at=time.time() + 3600,
        )

        attempts = {"n": 0}

        def fake_request(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise requests.exceptions.SSLError(
                    "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"
                )
            resp = mock.MagicMock()
            resp.ok = True
            resp.status_code = 200
            resp.json.return_value = {"id": "k-123"}
            return resp

        fake_session = mock.MagicMock()
        fake_session.request.side_effect = fake_request
        with (
            mock.patch.object(client, "_session", return_value=fake_session),
            mock.patch.object(colab_api.time, "sleep") as sleep_mock,
        ):
            kid = client.create_kernel(rt)

        self.assertEqual(kid, "k-123")
        self.assertEqual(rt.kernel_id, "k-123")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_proxy_request_redacts_token_and_adds_colab_dev_hint(self):
        import requests

        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="secret-jwt",
            token_expires_at=time.time() + 3600,
        )

        fake_session = mock.MagicMock()
        fake_session.request.side_effect = requests.exceptions.SSLError(
            "Max retries exceeded with url: /api/kernels?authuser=0&colab-runtime-proxy-token=secret-jwt "
            "(Caused by SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]')))"
        )
        with (
            mock.patch.object(client, "_session", return_value=fake_session),
            mock.patch.object(colab_api.time, "sleep"),
        ):
            with self.assertRaises(colab_api.ColabApiError) as ctx:
                client._proxy_request(rt, "POST", "/api/kernels", retries=1)  # noqa: SLF001

        msg = str(ctx.exception)
        self.assertNotIn("secret-jwt", msg)
        self.assertIn("colab-runtime-proxy-token=***", msg)
        self.assertIn("DOMAIN-SUFFIX,colab.dev", msg)

    def test_create_kernel_waits_for_starting_kernel_to_become_idle(self):
        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok",
            token_expires_at=time.time() + 3600,
        )

        responses = [
            {"id": "k-1", "execution_state": "starting"},
            {"id": "k-1", "execution_state": "starting"},
            {"id": "k-1", "execution_state": "idle"},
        ]
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append((method, url))
            resp = mock.MagicMock()
            resp.ok = True
            resp.status_code = 200
            resp.json.return_value = responses[len(calls) - 1]
            return resp

        fake_session = mock.MagicMock()
        fake_session.request.side_effect = fake_request
        with (
            mock.patch.object(client, "_session", return_value=fake_session),
            mock.patch.object(colab_api.time, "sleep") as sleep_mock,
        ):
            kid = client.create_kernel(rt)

        self.assertEqual(kid, "k-1")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[1][0], "GET")
        self.assertEqual(calls[2][0], "GET")
        self.assertEqual(sleep_mock.call_count, 2)

    def test_execute_code_sends_matching_session_id_and_handles_binary_and_grace(self):
        import struct
        import websocket

        # 1) Binary frame decoding
        parts = [
            json.dumps({"msg_type": "stream"}).encode("utf-8"),
            json.dumps({"msg_id": "m1"}).encode("utf-8"),
            json.dumps({}).encode("utf-8"),
            json.dumps({"name": "stdout", "text": "bin\n"}).encode("utf-8"),
        ]
        offset = 4 + 4 * len(parts)
        offsets = []
        for p in parts:
            offsets.append(offset)
            offset += len(p)
        binary_frame = struct.pack(f"!I{len(parts)}I", len(parts), *offsets) + b"".join(parts)
        decoded = colab_api._decode_jupyter_ws_message(binary_frame)  # noqa: SLF001
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded["content"]["text"], "bin\n")

        # 2) Matching session_id + date header + normal completion
        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok",
            token_expires_at=time.time() + 3600,
            kernel_id="k-1",
        )

        captured = {}

        class FakeWS:
            def __init__(self, mode="normal"):
                self.mode = mode
                self.sent = []
                self.recv_idx = 0

            def settimeout(self, t):
                pass

            def send(self, payload):
                self.sent.append(json.loads(payload))

            def recv(self):
                msg_id = self.sent[0]["header"]["msg_id"]
                if self.mode == "normal":
                    frames = [
                        json.dumps({
                            "header": {"msg_type": "stream"},
                            "parent_header": {"msg_id": msg_id},
                            "content": {"name": "stdout", "text": "hello\n"},
                        }),
                        json.dumps({
                            "header": {"msg_type": "execute_reply"},
                            "parent_header": {"msg_id": msg_id},
                            "content": {"status": "ok"},
                        }),
                        json.dumps({
                            "header": {"msg_type": "status"},
                            "parent_header": {"msg_id": msg_id},
                            "content": {"execution_state": "idle"},
                        }),
                    ]
                else:
                    frames = [
                        json.dumps({
                            "header": {"msg_type": "execute_reply"},
                            "parent_header": {"msg_id": msg_id},
                            "content": {"status": "ok"},
                        }),
                    ]
                if self.recv_idx < len(frames):
                    frame = frames[self.recv_idx]
                    self.recv_idx += 1
                    return frame
                raise websocket.WebSocketTimeoutException("timeout")

            def close(self):
                pass

        def fake_create_conn(url, **kwargs):
            captured["url"] = url
            ws = FakeWS("normal")
            captured["ws"] = ws
            return ws

        with mock.patch("websocket.create_connection", side_effect=fake_create_conn):
            res = client.execute_code(rt, "print('hello')", timeout=60.0)

        self.assertTrue(res.ok)
        self.assertEqual(res.stdout, "hello\n")
        sent_header = captured["ws"].sent[0]["header"]
        self.assertIn("date", sent_header)
        self.assertIn(f"session_id={sent_header['session']}", captured["url"])

        # 3) Grace period exit when execute_reply arrives without status: idle
        clock = {"t": 100.0}

        def fake_monotonic():
            clock["t"] += 0.6
            return clock["t"]

        with (
            mock.patch("websocket.create_connection", return_value=FakeWS("no_idle")),
            mock.patch.object(colab_api.time, "monotonic", side_effect=fake_monotonic),
        ):
            res2 = client.execute_code(rt, "x = 1", timeout=60.0)
        self.assertTrue(res2.ok)
        self.assertLess(clock["t"], 110.0)

    def test_execute_code_reuses_persistent_websocket_and_reconnects_on_stale(self):
        import websocket

        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok",
            token_expires_at=time.time() + 3600,
            kernel_id="k-1",
        )

        class PersistentFakeWS:
            def __init__(self, fail_first_send: bool = False):
                self.fail_first_send = fail_first_send
                self.sent = []
                self.queue = []
                self.closed = False
                self.connected = True

            def settimeout(self, t):
                pass

            def send(self, payload):
                if self.fail_first_send:
                    raise RuntimeError("broken pipe")
                req = json.loads(payload)
                self.sent.append(req)
                msg_id = req["header"]["msg_id"]
                self.queue.extend([
                    json.dumps({
                        "header": {"msg_type": "stream"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"name": "stdout", "text": f"call-{len(self.sent)}\n"},
                    }),
                    json.dumps({
                        "header": {"msg_type": "execute_reply"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"status": "ok"},
                    }),
                    json.dumps({
                        "header": {"msg_type": "status"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"execution_state": "idle"},
                    }),
                ])

            def recv(self):
                if self.queue:
                    return self.queue.pop(0)
                raise websocket.WebSocketTimeoutException("timeout")

            def close(self):
                self.closed = True
                self.connected = False

        created = []

        def fake_create_conn(url, **kwargs):
            ws = PersistentFakeWS()
            created.append((url, ws))
            return ws

        with mock.patch("websocket.create_connection", side_effect=fake_create_conn):
            r1 = client.execute_code(rt, "print(1)", reuse_connection=True)
            r2 = client.execute_code(rt, "print(2)", reuse_connection=True)

        self.assertTrue(r1.ok)
        self.assertTrue(r2.ok)
        self.assertEqual(r1.stdout, "call-1\n")
        self.assertEqual(r2.stdout, "call-2\n")
        self.assertEqual(len(created), 1)
        ws1 = created[0][1]
        self.assertFalse(ws1.closed)
        self.assertEqual(
            ws1.sent[0]["header"]["session"],
            ws1.sent[1]["header"]["session"],
        )

        # Simulate stale cached WS failing on send -> transparent reconnect once
        ws1.fail_first_send = True
        with mock.patch("websocket.create_connection", side_effect=fake_create_conn):
            r3 = client.execute_code(rt, "print(3)", reuse_connection=True)
        self.assertTrue(r3.ok)
        self.assertEqual(r3.stdout, "call-1\n")
        self.assertTrue(ws1.closed)
        self.assertEqual(len(created), 2)

        client.close_kernel_channel(rt)
        self.assertTrue(created[1][1].closed)

    def test_download_bytes_remembers_files_404_without_refreshing_token(self):
        import base64

        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep-404",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok",
            token_expires_at=time.time() + 3600,
        )

        requested_urls = []
        payload_bytes = b"RIFF-audio-data"

        def fake_request(method, url, **kwargs):
            requested_urls.append(url)
            resp = mock.MagicMock()
            if "/files/" in url:
                resp.ok = False
                resp.status_code = 404
                resp.text = "Not Found"
                return resp
            resp.ok = True
            resp.status_code = 200
            resp.json.return_value = {
                "format": "base64",
                "content": base64.b64encode(payload_bytes).decode("ascii"),
            }
            return resp

        fake_session = mock.MagicMock()
        fake_session.request.side_effect = fake_request
        with (
            mock.patch.object(client, "_session", return_value=fake_session),
            mock.patch.object(client, "refresh_runtime_token") as refresh_mock,
        ):
            out1 = client.download_bytes(rt, "videolingo_colab/out/a.wav")
            out2 = client.download_bytes(rt, "videolingo_colab/out/b.wav")

        self.assertEqual(out1, payload_bytes)
        self.assertEqual(out2, payload_bytes)
        refresh_mock.assert_not_called()
        files_hits = [u for u in requested_urls if "/files/" in u]
        contents_hits = [u for u in requested_urls if "/api/contents/" in u]
        self.assertEqual(len(files_hits), 1)
        self.assertEqual(len(contents_hits), 2)

    def test_token_refresh_defers_closing_inflight_websocket_until_after_use(self):
        import websocket

        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok-old",
            token_expires_at=time.time() + 3600,
            kernel_id="k-1",
        )

        in_recv = threading.Event()
        allow_finish = threading.Event()
        created = []

        class BlockingFakeWS:
            def __init__(self, idx: int):
                self.idx = idx
                self.closed = False
                self.connected = True
                self.queue = []
                self.block_on_recv = (idx == 1)

            def settimeout(self, t):
                pass

            def send(self, payload):
                req = json.loads(payload)
                msg_id = req["header"]["msg_id"]
                if self.block_on_recv:
                    self.queue.append(
                        json.dumps({
                            "header": {"msg_type": "status"},
                            "parent_header": {"msg_id": msg_id},
                            "content": {"execution_state": "busy"},
                        })
                    )
                self.queue.extend([
                    json.dumps({
                        "header": {"msg_type": "stream"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"name": "stdout", "text": f"ws-{self.idx}\n"},
                    }),
                    json.dumps({
                        "header": {"msg_type": "execute_reply"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"status": "ok"},
                    }),
                    json.dumps({
                        "header": {"msg_type": "status"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"execution_state": "idle"},
                    }),
                ])

            def recv(self):
                if self.closed:
                    raise OSError(10038, "在一个非套接字上尝试了一个操作。")
                if self.queue:
                    item = self.queue.pop(0)
                    if self.block_on_recv and '"busy"' in item:
                        return item
                    if self.block_on_recv:
                        in_recv.set()
                        allow_finish.wait(timeout=3.0)
                        self.block_on_recv = False
                        if self.closed:
                            raise OSError(10038, "在一个非套接字上尝试了一个操作。")
                    return item
                raise websocket.WebSocketTimeoutException("timeout")

            def close(self):
                self.closed = True
                self.connected = False

        def fake_create_conn(url, **kwargs):
            ws = BlockingFakeWS(len(created) + 1)
            created.append((url, ws))
            return ws

        client.list_assignments = mock.MagicMock(return_value=[{
            "endpoint": "ep1",
            "runtimeProxyInfo": {
                "url": "https://8080-test.prod.r.colab.dev",
                "token": "tok-new",
                "tokenExpiresInSeconds": 3600,
            },
        }])

        results = []
        errors = []

        def run_exec():
            try:
                results.append(client.execute_code(rt, "print(1)", reuse_connection=True))
            except BaseException as exc:
                errors.append(exc)

        with mock.patch("websocket.create_connection", side_effect=fake_create_conn):
            t = threading.Thread(target=run_exec, daemon=True)
            t.start()
            self.assertTrue(in_recv.wait(timeout=2.0))

            # Trigger keepalive-style token refresh while execute_code is mid-recv()
            rt.token_expires_at = time.time() - 1.0
            client.ensure_fresh_token(rt)
            self.assertEqual(rt.proxy_token, "tok-new")
            self.assertFalse(created[0][1].closed)

            allow_finish.set()
            t.join(timeout=2.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok)
            self.assertEqual(results[0].stdout, "ws-1\n")
            self.assertTrue(created[0][1].closed)

            r2 = client.execute_code(rt, "print(2)", reuse_connection=True)
            self.assertTrue(r2.ok)
            self.assertEqual(r2.stdout, "ws-2\n")
            self.assertEqual(len(created), 2)
            self.assertIn("tok-new", created[1][0])

    def test_token_refresh_closes_idle_ws_and_stale_settimeout_reconnects(self):
        import websocket

        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok-1",
            token_expires_at=time.time() + 3600,
            kernel_id="k-1",
        )

        class FakeWS:
            def __init__(self, idx: int):
                self.idx = idx
                self.closed = False
                self.connected = True
                self.fail_settimeout = False
                self.queue = []

            def settimeout(self, t):
                if self.fail_settimeout:
                    raise OSError(10038, "在一个非套接字上尝试了一个操作。")

            def send(self, payload):
                req = json.loads(payload)
                msg_id = req["header"]["msg_id"]
                self.queue.extend([
                    json.dumps({
                        "header": {"msg_type": "stream"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"name": "stdout", "text": f"ok-{self.idx}\n"},
                    }),
                    json.dumps({
                        "header": {"msg_type": "execute_reply"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"status": "ok"},
                    }),
                    json.dumps({
                        "header": {"msg_type": "status"},
                        "parent_header": {"msg_id": msg_id},
                        "content": {"execution_state": "idle"},
                    }),
                ])

            def recv(self):
                if self.queue:
                    return self.queue.pop(0)
                raise websocket.WebSocketTimeoutException("timeout")

            def close(self):
                self.closed = True
                self.connected = False

        created = []

        def fake_create_conn(url, **kwargs):
            ws = FakeWS(len(created) + 1)
            created.append(ws)
            return ws

        with mock.patch("websocket.create_connection", side_effect=fake_create_conn):
            r1 = client.execute_code(rt, "print(1)", reuse_connection=True)
            self.assertEqual(r1.stdout, "ok-1\n")

            # Unchanged token should keep idle WS open
            client.list_assignments = mock.MagicMock(return_value=[{
                "endpoint": "ep1",
                "runtimeProxyInfo": {
                    "url": "https://8080-test.prod.r.colab.dev",
                    "token": "tok-1",
                    "tokenExpiresInSeconds": 3600,
                },
            }])
            client.refresh_runtime_token(rt)
            self.assertFalse(created[0].closed)

            # Changed token should close idle WS immediately
            client.list_assignments.return_value = [{
                "endpoint": "ep1",
                "runtimeProxyInfo": {
                    "url": "https://8080-test.prod.r.colab.dev",
                    "token": "tok-2",
                    "tokenExpiresInSeconds": 3600,
                },
            }]
            client.refresh_runtime_token(rt)
            self.assertTrue(created[0].closed)

            r2 = client.execute_code(rt, "print(2)", reuse_connection=True)
            self.assertEqual(r2.stdout, "ok-2\n")

            # Cached WS failing inside settimeout() (e.g. WinError 10038) reconnects transparently
            created[1].fail_settimeout = True
            r3 = client.execute_code(rt, "print(3)", reuse_connection=True)
            self.assertEqual(r3.stdout, "ok-3\n")
            self.assertTrue(created[1].closed)
            self.assertEqual(len(created), 3)

    def test_open_kernel_ws_refreshes_token_once_on_401(self):
        fake_auth = mock.MagicMock()
        fake_auth.proxy = ""
        fake_auth.get_access_token.return_value = "ya29.test"
        client = colab_api.ColabClient(fake_auth)
        rt = colab_api.ColabRuntime(
            runtime_id="ep1",
            endpoint="ep1",
            nbh="n1",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://8080-test.prod.r.colab.dev",
            proxy_token="tok-expired",
            token_expires_at=time.time() + 3600,
            kernel_id="k-1",
        )

        client.list_assignments = mock.MagicMock(return_value=[{
            "endpoint": "ep1",
            "runtimeProxyInfo": {
                "url": "https://8080-test.prod.r.colab.dev",
                "token": "tok-refreshed",
                "tokenExpiresInSeconds": 3600,
            },
        }])

        seen_urls = []
        fake_ws = mock.MagicMock()

        def fake_create_conn(url, **kwargs):
            seen_urls.append(url)
            if len(seen_urls) == 1:
                raise RuntimeError("Handshake status 401 Unauthorized")
            return fake_ws

        with mock.patch("websocket.create_connection", side_effect=fake_create_conn):
            ws, _sid = client._open_kernel_ws(rt, "k-1")  # noqa: SLF001

        self.assertIs(ws, fake_ws)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("tok-expired", seen_urls[0])
        self.assertIn("tok-refreshed", seen_urls[1])


class TestColabWorkerAndPool(unittest.TestCase):
    def test_model_variant_inference(self):
        self.assertEqual(reference.infer_local_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b"), "0.5b")
        self.assertEqual(reference.infer_local_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-tiny"), "tiny")
        self.assertEqual(reference.resolve_colab_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-tiny", "follow_local"), "tiny")
        self.assertEqual(reference.resolve_colab_model_variant(r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b", "tiny"), "tiny")

    def test_runtime_script_avoids_preimport_and_tracks_l4_rate_and_ansi_strip(self):
        import ast

        ast.parse(colab_worker.COLAB_MING_RUNTIME_PY)
        self.assertNotIn("import transformers", colab_worker.COLAB_MING_RUNTIME_PY)
        self.assertIn("importlib.metadata", colab_worker.COLAB_MING_RUNTIME_PY)
        self.assertIn("_purge_modules", colab_worker.COLAB_MING_RUNTIME_PY)
        self.assertIn(".flac", colab_worker.COLAB_MING_RUNTIME_PY)
        self.assertNotIn("audio_b64", colab_worker.COLAB_MING_RUNTIME_PY)
        self.assertEqual(colab_api.GPU_CATALOG["L4"]["approx_cu_rate"], 2.73)
        self.assertEqual(colab_api.GPU_CATALOG["T4"]["approx_cu_rate"], 1.32)
        self.assertEqual(
            colab_worker._strip_ansi("\x1b[0;31mImportError\x1b[0m: boom"),  # noqa: SLF001
            "ImportError: boom",
        )

    def test_no_bcomplex32_promotes_complex_bf16_without_touching_plain_bf16(self):
        import ast
        import contextlib
        import torch

        self.assertNotIn("TorchFunctionMode", colab_worker.COLAB_MING_RUNTIME_PY)
        tree = ast.parse(colab_worker.COLAB_MING_RUNTIME_PY)
        fn_node = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_no_bcomplex32"
        )
        mod_ast = ast.Module(body=[fn_node], type_ignores=[])
        ast.fix_missing_locations(mod_ast)
        ns = {"contextlib": contextlib}
        exec(compile(mod_ast, "<colab_runtime>", "exec"), ns)

        orig_polar = torch.polar
        orig_mul = torch.Tensor.__mul__
        bf16 = torch.tensor([1.0, 2.0], dtype=torch.bfloat16)
        with ns["_no_bcomplex32"](force=True):
            self.assertEqual((1j * bf16).dtype, torch.complex64)
            self.assertEqual((bf16 * 1j).dtype, torch.complex64)
            self.assertEqual((1j + bf16).dtype, torch.complex64)
            self.assertEqual(torch.mul(bf16, 1j).dtype, torch.complex64)
            self.assertEqual(torch.polar(bf16, bf16).dtype, torch.complex64)
            self.assertEqual(torch.complex(bf16, bf16).dtype, torch.complex64)
            self.assertEqual((bf16 * bf16).dtype, torch.bfloat16)
        self.assertIs(torch.polar, orig_polar)
        self.assertIs(torch.Tensor.__mul__, orig_mul)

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
        with tempfile.TemporaryDirectory() as tmp:
            pool = colab_pool.ColabRuntimePool(account_cache_path=Path(tmp) / "cache.json")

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

    def test_pool_account_cache_persistence_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "colab_account_cache.json"
            pool1 = colab_pool.ColabRuntimePool(account_cache_path=cache_path)
            fake_info = colab_api.ColabAccountInfo(
                email="user@example.com",
                subscription_tier="Colab Pro",
                current_balance=98.5,
                consumption_rate_hourly=1.9,
                active_assignments=0,
                eligible_gpus=["T4", "L4", "A100"],
                ineligible_gpus=["H100"],
                eligible_tpus=[],
                specs=colab_api.build_gpu_specs(["T4", "L4", "A100"], ["H100"], model_variant="0.5b"),
            )
            with mock.patch.object(pool1.client, "get_account_info", return_value=fake_info):
                fetched = pool1.fetch_account_info(model_variant="0.5b")
            self.assertEqual(fetched.eligible_gpus, ["T4", "L4", "A100"])
            self.assertTrue(cache_path.is_file())

            pool2 = colab_pool.ColabRuntimePool(account_cache_path=cache_path)
            cached = pool2.get_cached_account_info(model_variant="tiny")
            self.assertIsNotNone(cached)
            cached_info, updated_at = cached
            self.assertGreater(updated_at, 0.0)
            self.assertEqual(cached_info.email, "user@example.com")
            self.assertEqual(cached_info.eligible_gpus, ["T4", "L4", "A100"])
            self.assertIn("tiny", next(s.note for s in cached_info.specs if s.name == "T4"))

            pool2.clear_account_cache()
            self.assertFalse(cache_path.is_file())
            self.assertIsNone(pool2.get_cached_account_info(model_variant="0.5b"))

    def test_worker_slot_falls_back_on_503_in_auto_mode(self):
        assigned = []

        def fake_assign_runtime(accelerator="L4", shape="standard"):
            assigned.append(accelerator)
            if accelerator == "L4":
                raise colab_api.ColabApiError("503 unavailable", status_code=503, body="busy")
            return colab_api.ColabRuntime(
                runtime_id="ep-t4",
                endpoint="ep-t4",
                nbh="n1",
                accelerator=accelerator,
                shape=shape,
                variant="GPU",
                proxy_url="https://example",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
            )

        fake_client = mock.MagicMock()
        fake_client.assign_runtime.side_effect = fake_assign_runtime
        fake_client.execute_code.side_effect = [
            colab_api.ExecResult(ok=True),
            colab_api.ExecResult(
                ok=True,
                stdout='__MING_COLAB_JSON__: {"ok": true, "sample_rate": 44100, "fst_normalization": true, "gpu": "Tesla T4"}\n',
            ),
        ]
        logs = []
        slot = colab_worker.ColabWorkerSlot(
            "colab-1",
            fake_client,
            accelerator="L4",
            fallback_accelerators=["T4"],
            log=logs.append,
        )
        slot.start()
        self.assertEqual(assigned, ["L4", "T4"])
        self.assertEqual(slot.accelerator, "T4")
        self.assertEqual(slot.status, "ready")
        self.assertTrue(any("自动尝试下一档可用 GPU：T4" in msg for msg in logs))

    def test_worker_slot_synthesize_inline_flac_skips_http_download_and_cleanup(self):
        import base64
        import io
        import numpy as np
        import soundfile as sf

        samples = (np.sin(np.linspace(0, 20.0, 2400)) * 0.25).astype(np.float32)
        flac_buf = io.BytesIO()
        sf.write(flac_buf, samples, 24000, format="FLAC", subtype="PCM_16")
        flac_b64 = base64.b64encode(flac_buf.getvalue()).decode("ascii")

        fake_client = mock.MagicMock()
        fake_client.execute_code.return_value = colab_api.ExecResult(
            ok=True,
            stdout="__MING_COLAB_JSON__: " + json.dumps({
                "ok": True,
                "id": "job_1",
                "rel_wav": "",
                "audio_b64": flac_b64,
                "audio_format": "flac",
                "duration": 0.1,
                "sample_rate": 24000,
                "infer_seconds": 1.25,
            }) + "\n",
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
        slot.status = "ready"
        slot._script_loaded = True  # noqa: SLF001

        with tempfile.TemporaryDirectory() as tmp:
            out_wav = Path(tmp) / "out.wav"
            dur = slot.synthesize("测试句子。", {"task": "IP", "ip": "灵小川", "text": ""}, out_wav)
            self.assertAlmostEqual(dur, 0.1)
            self.assertTrue(out_wav.is_file())
            decoded, sr = sf.read(str(out_wav), dtype="float32")
            self.assertEqual(sr, 24000)
            self.assertEqual(len(decoded), 2400)

        fake_client.download_bytes.assert_not_called()
        self.assertEqual(fake_client.execute_code.call_count, 1)
        self.assertTrue(fake_client.execute_code.call_args.kwargs.get("reuse_connection"))
        self.assertAlmostEqual(slot.last_infer_seconds, 1.25)

    def test_worker_slot_synthesize_fallback_download_defers_cleanup(self):
        fake_client = mock.MagicMock()
        fake_client.execute_code.return_value = colab_api.ExecResult(
            ok=True,
            stdout="__MING_COLAB_JSON__: " + json.dumps({
                "ok": True,
                "id": "job_1",
                "rel_wav": "videolingo_colab/out/job_1.wav",
                "audio_b64": "",
                "audio_format": "wav",
                "duration": 1.5,
                "sample_rate": 24000,
                "infer_seconds": 2.0,
            }) + "\n",
        )
        fake_client.download_bytes.return_value = b"RIFF" + b"\x00" * 100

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
        slot.status = "ready"
        slot._script_loaded = True  # noqa: SLF001

        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "out1.wav"
            out2 = Path(tmp) / "out2.wav"
            slot.synthesize("第一句。", {"task": "IP", "ip": "灵小川", "text": ""}, out1)
            self.assertEqual(fake_client.download_bytes.call_count, 1)
            self.assertEqual(fake_client.execute_code.call_count, 1)

            slot.synthesize("第二句。", {"task": "IP", "ip": "灵小川", "text": ""}, out2)
            second_code = fake_client.execute_code.call_args_list[1].args[1]
            self.assertIn("cleanup_rel_wavs", second_code)
            self.assertIn("videolingo_colab/out/job_1.wav", second_code)

    def test_worker_slot_synthesize_downloads_flac_and_defers_cleanup(self):
        import io
        import numpy as np
        import soundfile as sf

        samples = (np.sin(np.linspace(0, 20.0, 2400)) * 0.25).astype(np.float32)
        flac_buf = io.BytesIO()
        sf.write(flac_buf, samples, 24000, format="FLAC", subtype="PCM_16")

        fake_client = mock.MagicMock()
        fake_client.execute_code.return_value = colab_api.ExecResult(
            ok=True,
            stdout="__MING_COLAB_JSON__: " + json.dumps({
                "ok": True,
                "id": "job_flac",
                "rel_wav": "videolingo_colab/out/job_flac.flac",
                "audio_format": "flac",
                "duration": 0.1,
                "sample_rate": 24000,
                "infer_seconds": 1.45,
            }) + "\n",
        )
        fake_client.download_bytes.return_value = flac_buf.getvalue()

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
        slot.status = "ready"
        slot._script_loaded = True  # noqa: SLF001

        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "out1.wav"
            out2 = Path(tmp) / "out2.wav"
            dur = slot.synthesize("第一句。", {"task": "IP", "ip": "灵小川", "text": ""}, out1)
            self.assertAlmostEqual(dur, 0.1)
            self.assertTrue(out1.is_file())
            decoded, sr = sf.read(str(out1), dtype="float32")
            self.assertEqual(sr, 24000)
            self.assertEqual(len(decoded), 2400)
            self.assertEqual(fake_client.download_bytes.call_count, 1)
            self.assertEqual(fake_client.execute_code.call_count, 1)
            self.assertTrue(fake_client.execute_code.call_args.kwargs.get("reuse_connection"))
            self.assertAlmostEqual(slot.last_infer_seconds, 1.45)

            slot.synthesize("第二句。", {"task": "IP", "ip": "灵小川", "text": ""}, out2)
            second_code = fake_client.execute_code.call_args_list[1].args[1]
            self.assertIn("cleanup_rel_wavs", second_code)
            self.assertIn("videolingo_colab/out/job_flac.flac", second_code)

    def test_pool_cleans_up_failed_slots_and_reacquires(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = colab_pool.ColabRuntimePool(account_cache_path=Path(tmp) / "cache.json")
            attempts = {"n": 0}

            def fake_start(self_slot, cancel_check=None):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("network error")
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

            def fake_release(self_slot):
                self_slot.runtime = None
                self_slot.status = "released"

            with (
                mock.patch.object(colab_pool, "load_key_or", return_value=""),
                mock.patch.object(colab_worker.ColabWorkerSlot, "start", fake_start),
                mock.patch.object(colab_worker.ColabWorkerSlot, "release", fake_release),
            ):
                pool.mark_busy()
                with self.assertRaises(RuntimeError):
                    pool.acquire_workers(count=1, model_variant="0.5b", accelerator="L4")
                self.assertEqual(pool.snapshot(), [])

                slots = pool.acquire_workers(count=1, model_variant="0.5b", accelerator="L4")
                self.assertEqual(len(slots), 1)
                self.assertEqual(len(pool.snapshot()), 1)
                self.assertEqual(pool.snapshot()[0]["status"], "ready")
                pool.mark_idle(idle_minutes=0.0)

    def test_worker_slot_reconnects_once_on_ws_disconnect_and_respects_release(self):
        import base64
        import io
        import numpy as np
        import soundfile as sf

        buf = io.BytesIO()
        sf.write(buf, np.zeros(2400, dtype=np.float32), 24000, format="FLAC", subtype="PCM_16")
        flac_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        fake_client = mock.MagicMock()
        ok_exec = colab_api.ExecResult(
            ok=True,
            stdout='__MING_COLAB_JSON__:{"ok": true, "duration": 0.1, "sample_rate": 24000, '
                   f'"audio_format": "flac", "audio_b64": "{flac_b64}", "infer_seconds": 0.5}}\n',
        )
        fake_client.execute_code.side_effect = [
            colab_api.ColabWsDisconnectedError("Colab Kernel 连接中断：[WinError 10038]"),
            ok_exec,
        ]

        logs = []
        slot = colab_worker.ColabWorkerSlot("colab-1", fake_client, log=logs.append)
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
            kernel_id="k-1",
        )
        slot.status = "ready"
        slot._script_loaded = True  # noqa: SLF001

        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "out1.wav"
            dur = slot.synthesize("测试重连。", {"task": "IP", "ip": "灵小川", "text": ""}, out1)
            self.assertAlmostEqual(dur, 0.1)
            self.assertTrue(out1.is_file())
            self.assertEqual(slot.status, "ready")
            self.assertEqual(slot.runtime.kernel_id, "k-1")
            self.assertEqual(fake_client.execute_code.call_count, 2)
            fake_client.close_kernel_channel.assert_called_once_with(slot.runtime)
            self.assertTrue(any("尝试重连当前 Kernel 重试本句" in msg for msg in logs))

            # Genuine session loss (404) must NOT retry
            fake_client.reset_mock()
            fake_client.execute_code.side_effect = colab_api.ColabSessionLostError("404", status_code=404)
            with self.assertRaises(colab_worker.TTSError):
                slot.synthesize("远端已释放。", {"task": "IP", "ip": "灵小川", "text": ""}, Path(tmp) / "out2.wav")
            self.assertEqual(fake_client.execute_code.call_count, 1)
            self.assertEqual(slot.status, "error")
            self.assertEqual(slot.runtime.kernel_id, "")

            # Releasing slot must NOT retry on ColabWsDisconnectedError
            fake_client.reset_mock()
            slot.status = "ready"
            slot._script_loaded = True  # noqa: SLF001
            slot._releasing = True  # noqa: SLF001
            slot.runtime.kernel_id = "k-1"
            fake_client.execute_code.side_effect = colab_api.ColabWsDisconnectedError("interrupted")
            with self.assertRaises(colab_worker.TTSError):
                slot.synthesize("正在释放。", {"task": "IP", "ip": "灵小川", "text": ""}, Path(tmp) / "out3.wav")
            self.assertEqual(fake_client.execute_code.call_count, 1)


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


class TestHybridDubbingIntegration(unittest.TestCase):
    def test_run_dubbing_hybrid_local_and_colab_parallel(self):
        import numpy as np
        import soundfile as sf

        def write_wav(path: Path, seconds: float = 0.8, sr: int = 24000) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            samples = np.zeros(int(sr * seconds), dtype=np.float32)
            sf.write(str(path), samples, sr)

        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "1.Overview.mp4"
            media.write_bytes(b"mp4")
            table = root / "output" / "log" / "translation_results_for_subtitles.xlsx"
            table.parent.mkdir(parents=True, exist_ok=True)
            table.write_bytes(b"xlsx")
            dub_dir = root / "output" / "dubbing"
            cache_root = root / ".cache" / "tts"

            cfg = {
                "dubbing.enabled": True,
                "dubbing.execution_mode": "hybrid",
                "dubbing.colab.instance_count": 1,
                "dubbing.colab.prefer_numeric_remote": True,
                "dubbing.loudness_mode": "off",
                "dubbing.overwrite_source": False,
                "dubbing.model": r"M:\Ming-3.0-tts\Ming-3.0-tts-0.5b",
                "dubbing.colab.model_variant": "follow_local",
                "dubbing.colab.accelerator": "auto",
                "dubbing.colab.shape": "standard",
                "dubbing.voice_mode": "preset",
                "dubbing.voice_preset": "builtin:灵小川",
                "dubbing.track_mode": "auto",
                "dubbing.replace_track": 2,
                "dubbing.merge_max_gap": 0.35,
                "dubbing.trim_lead": 0.05,
                "dubbing.trim_trail": 0.08,
                "dubbing.max_speedup": 1.15,
                "dubbing.drive_wait_seconds": 0,
                "dubbing.tts_retry_attempts": 1,
                "dubbing.start_timeout_seconds": 10,
                "dubbing.tts_timeout_seconds": 10,
                "dubbing.colab.startup_timeout_seconds": 10,
                "dubbing.colab.request_timeout_seconds": 10,
            }

            rows = [
                {"Source": "Hello", "Translation": "大家好，欢迎观看。", "start": 0.0, "end": 1.0},
                {"Source": "Growth", "Translation": "同比增长了 25%。", "start": 2.0, "end": 3.0},
                {"Source": "Next", "Translation": "接下来看功能介绍。", "start": 4.0, "end": 5.0},
                {"Source": "Price", "Translation": "价格只需 ￥100 元。", "start": 6.0, "end": 7.0},
            ]

            class FakeMingProvider:
                def __init__(self, *args, **kwargs):
                    self.sample_rate = 24000

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    time.sleep(0.02)
                    write_wav(Path(output_path), seconds=0.8, sr=24000)
                    return 0.8

                def close(self):
                    return None

            class FakeColabSlot:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    time.sleep(0.02)
                    write_wav(Path(output_path), seconds=0.8, sr=24000)
                    return 0.8

            class FakePool:
                def __init__(self):
                    self.busy_calls = 0
                    self.idle_calls = 0

                def mark_busy(self):
                    self.busy_calls += 1

                def mark_idle(self, log=print):
                    self.idle_calls += 1

                def acquire_workers(self, **kwargs):
                    on_ready = kwargs.get("on_worker_ready")
                    slot = FakeColabSlot()
                    if on_ready is not None:
                        on_ready(slot)
                    return [slot]

            fake_pool = FakePool()
            logs = []

            def fake_trim(raw, trimmed, lead, trail):
                Path(trimmed).write_bytes(Path(raw).read_bytes())
                return 0.8

            def fake_fit(trimmed, fitted, ratio, gain):
                Path(fitted).write_bytes(Path(trimmed).read_bytes())

            def fake_assemble(scheduled, sample_rate, dub_wav, min_duration=0.0):
                write_wav(Path(dub_wav), seconds=8.0, sr=sample_rate)
                return 8.0

            def fake_mux(final_video, dub_wav, output, tracks, plan, dub_min_duration=0.0):
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"muxed-mp4")

            try:
                os.chdir(root)
                with (
                    mock.patch.object(timeline, "TABLE", table),
                    mock.patch.object(timeline, "DUB_DIR", dub_dir),
                    mock.patch.object(timeline, "TTS_CACHE_ROOT", cache_root),
                    mock.patch.object(timeline, "load_key_or", side_effect=lambda k, d=None: cfg.get(k, d)),
                    mock.patch.object(timeline, "wait_for_ming"),
                    mock.patch.object(
                        timeline,
                        "resolve_voice",
                        return_value={"task": "IP", "ip": "灵小川", "text": "测试参考"},
                    ),
                    mock.patch.object(timeline, "_media_duration", return_value=10.0),
                    mock.patch.object(
                        timeline,
                        "_probe_audio_tracks",
                        return_value=[timeline.AudioTrack(number=1, codec="aac", default=True)],
                    ),
                    mock.patch.object(timeline, "_load_rows", return_value=rows),
                    mock.patch.object(timeline, "MingProvider", FakeMingProvider),
                    mock.patch.object(colab_pool, "get_colab_pool", return_value=fake_pool),
                    mock.patch.object(timeline, "_trim_edges", side_effect=fake_trim),
                    mock.patch.object(timeline, "_fit_audio", side_effect=fake_fit),
                    mock.patch.object(timeline, "_assemble", side_effect=fake_assemble),
                    mock.patch.object(timeline, "_mux", side_effect=fake_mux),
                ):
                    result = timeline.run_dubbing(media, log=logs.append)
                    self.assertIsNotNone(result)
                    self.assertTrue(result.is_file())
            finally:
                os.chdir(orig_cwd)

            self.assertEqual(fake_pool.busy_calls, 1)
            self.assertEqual(fake_pool.idle_calls, 1)

            meta = json.loads((dub_dir / "dubbing.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["execution_mode"], "hybrid")
            self.assertEqual(meta["numeric_remote_count"], 2)
            self.assertEqual(sum(meta["worker_stats"].values()), 4)
            self.assertGreaterEqual(meta["worker_stats"].get("colab-1", 0), 2)
            self.assertTrue((dub_dir / "manifest.json").is_file())
            manifests = list(cache_root.glob("*/manifest.json"))
            self.assertEqual(len(manifests), 1)

    def test_synthesize_distributed_raises_when_both_local_and_colab_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = [
                scheduler.TTSJob(0, "普通句子。", 2.0, "k0", Path(tmp) / "0.wav", prefer_remote=False),
            ]

            class FailingProvider:
                sample_rate = 24000

                def start(self):
                    raise RuntimeError("local boom")

                def close(self):
                    return None

            class FailingPool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    raise RuntimeError("colab boom")

            with mock.patch.object(colab_pool, "get_colab_pool", return_value=FailingPool()):
                with self.assertRaises(RuntimeError) as ctx:
                    timeline._synthesize_distributed(  # noqa: SLF001
                        jobs=jobs,
                        voice={"task": "IP", "ip": "灵小川", "text": ""},
                        reference_text="",
                        use_local=True,
                        local_provider=FailingProvider(),
                        colab_count=1,
                        colab_variant="0.5b",
                        colab_accelerator="auto",
                        colab_shape="standard",
                        colab_git_url="https://example.invalid/ming.git",
                        colab_startup_timeout=10.0,
                        colab_request_timeout=10.0,
                        prefer_numeric_remote=True,
                        total_groups=1,
                        initial_done=0,
                        on_job_done=lambda _job: None,
                        log=lambda _msg: None,
                    )
            self.assertIn("失败", str(ctx.exception))

    def test_remote_worker_circuit_breaks_after_three_failures_and_local_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(i, f"第{i}句。", 2.0, f"k{i}", root / f"{i}.wav", prefer_remote=(i == 0))
                for i in range(5)
            ]

            class LocalOkProvider:
                sample_rate = 24000

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    time.sleep(0.02)
                    Path(output_path).write_bytes(b"RIFF-local")
                    return 1.0

                def close(self):
                    return None

            colab_calls = {"n": 0}

            class FailingSlot:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    colab_calls["n"] += 1
                    raise colab_worker.TTSError("NotImplementedError: mul_cuda BComplex32")

            class PoolWithFailingSlot:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    on_ready = kwargs.get("on_worker_ready")
                    slot = FailingSlot()
                    if on_ready is not None:
                        on_ready(slot)
                    return [slot]

            logs = []
            with mock.patch.object(colab_pool, "get_colab_pool", return_value=PoolWithFailingSlot()):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=LocalOkProvider(),
                    colab_count=1,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=5,
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=logs.append,
                )

            self.assertEqual(sr, 24000)
            self.assertEqual(colab_calls["n"], 3)
            self.assertEqual(stats, {"local": 5})
            self.assertTrue(any("连续 3 句合成失败" in msg for msg in logs))

    def test_local_processes_jobs_while_colab_deploying_and_logs_every_sentence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(0, "普通句一。", 2.0, "k0", root / "0.wav", prefer_remote=False, group_number=1),
                scheduler.TTSJob(1, "普通句二。", 2.0, "k1", root / "1.wav", prefer_remote=False, group_number=2),
                scheduler.TTSJob(2, "增长 88%。", 2.0, "k2", root / "2.wav", prefer_remote=True, group_number=3),
            ]
            local_did_work = threading.Event()
            colab_waited_ok = {"ok": False}

            class LocalParallelProvider:
                sample_rate = 24000

                def __init__(self):
                    self.count = 0

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    Path(output_path).write_bytes(b"RIFF-local")
                    self.count += 1
                    if self.count >= 2:
                        local_did_work.set()
                    return 1.1

                def close(self):
                    return None

            class ReadyColabSlot:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    Path(output_path).write_bytes(b"RIFF-colab")
                    return 1.2

            class SlowDeployPool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    colab_waited_ok["ok"] = local_did_work.wait(timeout=5.0)
                    on_ready = kwargs.get("on_worker_ready")
                    slot = ReadyColabSlot()
                    if on_ready is not None:
                        on_ready(slot)
                    return [slot]

            logs = []
            with mock.patch.object(colab_pool, "get_colab_pool", return_value=SlowDeployPool()):
                sr, stats = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=LocalParallelProvider(),
                    colab_count=1,
                    colab_variant="0.5b",
                    colab_accelerator="auto",
                    colab_shape="standard",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=3,
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=logs.append,
                )

            self.assertEqual(sr, 24000)
            self.assertTrue(colab_waited_ok["ok"])
            self.assertEqual(stats, {"local": 2, "colab-1": 1})
            self.assertTrue(any("[本地] 本地算力就绪" in msg for msg in logs))
            local_done_logs = [m for m in logs if m.startswith("[本地] 完成第 ") and "剩余 " in m]
            self.assertEqual(len(local_done_logs), 2)
            self.assertTrue(any("[本地] 普通句已全部完成" in msg for msg in logs))
            self.assertTrue(
                any(m.startswith("[colab-1] 完成第 3 组配音") and "剩余 0 句" in m for m in logs)
            )

    def test_resume_reacquires_colab_after_initial_startup_failure(self):
        from core.task_runner import TaskRunner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(0, "普通句零。", 2.0, "k0", root / "0.wav", prefer_remote=False, group_number=1),
                scheduler.TTSJob(1, "普通句一。", 2.0, "k1", root / "1.wav", prefer_remote=False, group_number=2),
                scheduler.TTSJob(2, "普通句二。", 2.0, "k2", root / "2.wav", prefer_remote=False, group_number=3),
                scheduler.TTSJob(3, "增长 25%。", 2.0, "k3", root / "3.wav", prefer_remote=True, group_number=4),
                scheduler.TTSJob(4, "价格 ￥99。", 2.0, "k4", root / "4.wav", prefer_remote=True, group_number=5),
            ]
            first_local_done = threading.Event()
            resume_triggered = threading.Event()
            acquire_calls = {"n": 0}

            class LocalSlowProvider:
                sample_rate = 24000

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    if not first_local_done.is_set():
                        Path(output_path).write_bytes(b"RIFF-local")
                        first_local_done.set()
                        return 1.0
                    resume_triggered.wait(5.0)
                    time.sleep(0.03)
                    Path(output_path).write_bytes(b"RIFF-local")
                    return 1.0

                def close(self):
                    return None

            class ReadyColabSlot:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    Path(output_path).write_bytes(b"RIFF-colab")
                    return 1.0

            class RecoveringPool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    acquire_calls["n"] += 1
                    if acquire_calls["n"] == 1:
                        raise colab_auth.ColabAuthError("刷新 Google 授权 Token 失败")
                    slot = ReadyColabSlot()
                    on_ready = kwargs.get("on_worker_ready")
                    if on_ready is not None:
                        on_ready(slot)
                    return [slot]

            logs = []
            result_box = {}

            def step():
                result_box["res"] = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=LocalSlowProvider(),
                    colab_count=1,
                    colab_variant="0.5b",
                    colab_accelerator="L4",
                    colab_shape="highmem",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=logs.append,
                )

            runner = TaskRunner()
            with mock.patch.object(colab_pool, "get_colab_pool", return_value=RecoveringPool()):
                runner.start([("配音", step)])
                try:
                    self.assertTrue(first_local_done.wait(5.0))
                    # Wait until initial acquire failed and was logged
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and not any("Colab 启动失败" in m for m in logs):
                        time.sleep(0.02)
                    runner.pause()
                    time.sleep(0.15)
                    resume_triggered.set()
                    runner.resume()
                    self.assertTrue(runner.wait(8.0))
                finally:
                    resume_triggered.set()
                    runner.stop()
                    runner.wait(2.0)

            self.assertEqual(runner.state, "completed", runner.error_msg)
            self.assertEqual(acquire_calls["n"], 2)
            _sr, stats = result_box["res"]
            self.assertGreaterEqual(stats.get("colab-1", 0), 2)
            self.assertTrue(any("正在按设置重新拉起" in m for m in logs))

    def test_resume_replaces_colab_that_died_mid_run_and_clears_failures(self):
        from core.task_runner import TaskRunner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(0, "普通句零。", 2.0, "k0", root / "0.wav", prefer_remote=False, group_number=1),
                scheduler.TTSJob(1, "普通句一。", 2.0, "k1", root / "1.wav", prefer_remote=False, group_number=2),
                scheduler.TTSJob(2, "数值 88%。", 2.0, "k2", root / "2.wav", prefer_remote=True, group_number=3),
            ]
            colab_died = threading.Event()
            allow_local_finish = threading.Event()
            acquire_calls = {"n": 0}

            class LocalHeldProvider:
                sample_rate = 24000

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    allow_local_finish.wait(5.0)
                    Path(output_path).write_bytes(b"RIFF-local")
                    return 1.0

                def close(self):
                    return None

            class FailingSlot:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    self.status = "error"
                    colab_died.set()
                    raise colab_worker.TTSError("session lost")

            class HealthySlot:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    Path(output_path).write_bytes(b"RIFF-colab")
                    return 1.0

            class MidRunRecoverPool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    acquire_calls["n"] += 1
                    slot = FailingSlot() if acquire_calls["n"] == 1 else HealthySlot()
                    on_ready = kwargs.get("on_worker_ready")
                    if on_ready is not None:
                        on_ready(slot)
                    return [slot]

            logs = []
            result_box = {}

            def step():
                result_box["res"] = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=LocalHeldProvider(),
                    colab_count=1,
                    colab_variant="0.5b",
                    colab_accelerator="L4",
                    colab_shape="highmem",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=logs.append,
                )

            runner = TaskRunner()
            with mock.patch.object(colab_pool, "get_colab_pool", return_value=MidRunRecoverPool()):
                runner.start([("配音", step)])
                try:
                    self.assertTrue(colab_died.wait(5.0))
                    # Wait for job 2 to be returned to PENDING with failed_workers={"colab-1"}
                    time.sleep(0.1)
                    runner.pause()
                    time.sleep(0.15)
                    allow_local_finish.set()
                    runner.resume()
                    self.assertTrue(runner.wait(8.0))
                finally:
                    allow_local_finish.set()
                    runner.stop()
                    runner.wait(2.0)

            self.assertEqual(runner.state, "completed", runner.error_msg)
            self.assertEqual(acquire_calls["n"], 2)
            _sr, stats = result_box["res"]
            self.assertEqual(stats.get("colab-1"), 1)
            self.assertEqual(jobs[2].worker_label, "colab-1")

    def test_resume_fills_partial_colab_count_without_duplicating_live_slot(self):
        from core.task_runner import TaskRunner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(i, f"数值 {i}%。", 2.0, f"k{i}", root / f"{i}.wav", prefer_remote=True, group_number=i + 1)
                for i in range(4)
            ]
            slot1_first_done = threading.Event()
            allow_slot1_continue = threading.Event()
            acquire_calls = {"n": 0}
            slot1_active_threads = {"cur": 0, "max": 0}
            slot1_lock = threading.Lock()

            class LiveSlot1:
                slot_id = "colab-1"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    with slot1_lock:
                        slot1_active_threads["cur"] += 1
                        slot1_active_threads["max"] = max(
                            slot1_active_threads["max"], slot1_active_threads["cur"]
                        )
                    try:
                        if not slot1_first_done.is_set():
                            Path(output_path).write_bytes(b"RIFF-c1")
                            slot1_first_done.set()
                            return 1.0
                        allow_slot1_continue.wait(5.0)
                        time.sleep(0.05)
                        Path(output_path).write_bytes(b"RIFF-c1")
                        return 1.0
                    finally:
                        with slot1_lock:
                            slot1_active_threads["cur"] -= 1

            class NewSlot2:
                slot_id = "colab-2"
                sample_rate = 24000
                status = "ready"

                def synthesize(self, text, voice, output_path, cancel_check=None):
                    time.sleep(0.02)
                    Path(output_path).write_bytes(b"RIFF-c2")
                    return 1.0

            slot1 = LiveSlot1()
            slot2 = NewSlot2()

            class PartialPool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    acquire_calls["n"] += 1
                    on_ready = kwargs.get("on_worker_ready")
                    on_failed = kwargs.get("on_worker_failed")
                    if acquire_calls["n"] == 1:
                        if on_ready is not None:
                            on_ready(slot1)
                        if on_failed is not None:
                            on_failed("colab-2", RuntimeError("503"))
                        return [slot1]
                    if on_ready is not None:
                        on_ready(slot1)
                        on_ready(slot2)
                    return [slot1, slot2]

            logs = []
            result_box = {}

            def step():
                result_box["res"] = timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=False,
                    local_provider=None,
                    colab_count=2,
                    colab_variant="0.5b",
                    colab_accelerator="L4",
                    colab_shape="highmem",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=logs.append,
                )

            runner = TaskRunner()
            with mock.patch.object(colab_pool, "get_colab_pool", return_value=PartialPool()):
                runner.start([("配音", step)])
                try:
                    self.assertTrue(slot1_first_done.wait(5.0))
                    runner.pause()
                    time.sleep(0.15)
                    allow_slot1_continue.set()
                    runner.resume()
                    self.assertTrue(runner.wait(8.0))
                finally:
                    allow_slot1_continue.set()
                    runner.stop()
                    runner.wait(2.0)

            self.assertEqual(runner.state, "completed", runner.error_msg)
            self.assertEqual(acquire_calls["n"], 2)
            self.assertEqual(slot1_active_threads["max"], 1)
            _sr, stats = result_box["res"]
            self.assertGreaterEqual(stats.get("colab-2", 0), 1)
            self.assertTrue(any("补齐缺失实例" in m for m in logs))

    def test_resume_respects_colab_config_loader_switched_to_local(self):
        from core.task_runner import TaskRunner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                scheduler.TTSJob(0, "普通句。", 2.0, "k0", root / "0.wav", prefer_remote=False, group_number=1),
                scheduler.TTSJob(1, "数值 10%。", 2.0, "k1", root / "1.wav", prefer_remote=True, group_number=2),
            ]
            first_local_done = threading.Event()
            allow_rest = threading.Event()
            acquire_calls = {"n": 0}

            class LocalProvider:
                sample_rate = 24000

                def start(self):
                    return None

                def synthesize_with_retry(self, text, audio, ref_text, output_path, **kwargs):
                    if not first_local_done.is_set():
                        Path(output_path).write_bytes(b"RIFF-local")
                        first_local_done.set()
                        return 1.0
                    allow_rest.wait(5.0)
                    Path(output_path).write_bytes(b"RIFF-local")
                    return 1.0

                def close(self):
                    return None

            class FailingPool:
                def mark_busy(self):
                    return None

                def mark_idle(self, log=print):
                    return None

                def acquire_workers(self, **kwargs):
                    acquire_calls["n"] += 1
                    raise RuntimeError("offline")

            def step():
                timeline._synthesize_distributed(  # noqa: SLF001
                    jobs=jobs,
                    voice={"task": "IP", "ip": "灵小川", "text": ""},
                    reference_text="",
                    use_local=True,
                    local_provider=LocalProvider(),
                    colab_count=1,
                    colab_variant="0.5b",
                    colab_accelerator="L4",
                    colab_shape="highmem",
                    colab_git_url="https://example.invalid/ming.git",
                    colab_startup_timeout=10.0,
                    colab_request_timeout=10.0,
                    prefer_numeric_remote=True,
                    total_groups=len(jobs),
                    initial_done=0,
                    on_job_done=lambda _job: None,
                    log=lambda _m: None,
                    colab_config_loader=lambda: {"enabled": False},
                )

            runner = TaskRunner()
            with mock.patch.object(colab_pool, "get_colab_pool", return_value=FailingPool()):
                runner.start([("配音", step)])
                try:
                    self.assertTrue(first_local_done.wait(5.0))
                    time.sleep(0.1)
                    runner.pause()
                    time.sleep(0.15)
                    allow_rest.set()
                    runner.resume()
                    self.assertTrue(runner.wait(8.0))
                finally:
                    allow_rest.set()
                    runner.stop()
                    runner.wait(2.0)

            self.assertEqual(runner.state, "completed", runner.error_msg)
            self.assertEqual(acquire_calls["n"], 1)


class TestColabRuntimeAdoption(unittest.TestCase):
    def test_find_reusable_runtimes_filters_and_sorts(self):
        client = colab_api.ColabClient(mock.MagicMock())
        assignments = [
            {
                "endpoint": "ep-cpu",
                "accelerator": "NONE",
                "variant": "DEFAULT",
                "runtimeProxyInfo": {"url": "https://cpu.colab.dev", "token": "t0", "tokenExpiresInSeconds": 3600},
            },
            {
                "endpoint": "ep-excluded",
                "accelerator": "L4",
                "variant": "GPU",
                "runtimeProxyInfo": {"url": "https://ex.colab.dev", "token": "t1", "tokenExpiresInSeconds": 3600},
            },
            {
                "endpoint": "ep-t4",
                "accelerator": "T4",
                "variant": "GPU",
                "runtimeProxyInfo": {"url": "https://t4.colab.dev", "token": "t2", "tokenExpiresInSeconds": 3600},
            },
            {
                "endpoint": "ep-l4",
                "accelerator": "L4",
                "variant": "GPU",
                "machineShape": "hm",
                "runtimeProxyInfo": {"url": "https://l4.colab.dev", "token": "t3", "tokenExpiresInSeconds": 3600},
            },
        ]
        with mock.patch.object(client, "list_assignments", return_value=assignments):
            runtimes = client.find_reusable_runtimes(
                preferred_accelerators=["L4", "T4"],
                exclude_endpoints={"ep-excluded"},
            )
        self.assertEqual([rt.endpoint for rt in runtimes], ["ep-l4", "ep-t4"])
        self.assertEqual(runtimes[0].shape, "highmem")
        self.assertEqual(runtimes[1].shape, "standard")

    def test_pool_adopts_existing_remote_assignment_and_clears_unmanaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = colab_pool.ColabRuntimePool(account_cache_path=Path(tmp) / "cache.json")
            remote_item = {
                "endpoint": "ep-remote-1",
                "accelerator": "L4",
                "variant": "GPU",
                "runtimeProxyInfo": {
                    "url": "https://l4.prod.r.colab.dev",
                    "token": "tok-1",
                    "tokenExpiresInSeconds": 3600,
                },
            }
            fake_info = colab_api.ColabAccountInfo(
                email="user@example.com",
                subscription_tier="Colab Pro",
                current_balance=88.0,
                consumption_rate_hourly=1.9,
                active_assignments=1,
                eligible_gpus=["L4", "T4"],
            )

            def fake_start(self_slot, cancel_check=None):
                self.assertIsNotNone(self_slot.runtime)
                self.assertEqual(self_slot.runtime.endpoint, "ep-remote-1")
                self_slot.status = "ready"
                self_slot._script_loaded = True  # noqa: SLF001

            with (
                mock.patch.object(colab_pool, "load_key_or", return_value=""),
                mock.patch.object(pool._auth, "status", return_value={"signed_in": True}),  # noqa: SLF001
                mock.patch.object(pool._client, "get_account_info", return_value=fake_info),  # noqa: SLF001
                mock.patch.object(pool._client, "list_assignments", return_value=[remote_item]),  # noqa: SLF001
                mock.patch.object(pool._client, "assign_runtime", side_effect=AssertionError("should not allocate new")),  # noqa: SLF001
                mock.patch.object(colab_worker.ColabWorkerSlot, "start", fake_start),
                mock.patch.object(colab_worker.ColabWorkerSlot, "release", lambda self_slot: None),
            ):
                pool.fetch_account_info(model_variant="0.5b")
                self.assertEqual(len(pool.unmanaged_remote_assignments()), 1)
                slots = pool.acquire_workers(count=1, model_variant="0.5b", accelerator="auto")
                self.assertEqual(len(slots), 1)
                self.assertEqual(slots[0].runtime.endpoint, "ep-remote-1")
                self.assertEqual(pool.unmanaged_remote_assignments(), [])

    def test_slot_start_attaches_existing_kernel_and_preserves_state(self):
        self.assertIn('globals().get("_STATE")', colab_worker.COLAB_MING_RUNTIME_PY)
        rt = colab_api.ColabRuntime(
            runtime_id="ep-1",
            endpoint="ep-adopted-1",
            nbh="",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://l4.colab.dev",
            proxy_token="tok",
            token_expires_at=time.time() + 3600,
            kernel_id="",
        )
        fake_client = mock.MagicMock()
        fake_client.list_kernels.return_value = [{"id": "warm-kernel-123", "execution_state": "idle"}]
        fake_client.execute_code.side_effect = [
            colab_api.ExecResult(ok=True, stdout=""),
            colab_api.ExecResult(
                ok=True,
                stdout='__MING_COLAB_JSON__:{"ok": true, "sample_rate": 44100, "fst_normalization": true, "gpu": "NVIDIA L4"}',
            ),
        ]
        slot = colab_worker.ColabWorkerSlot("colab-1", fake_client, log=lambda _m: None)
        slot.runtime = rt
        slot.start()
        self.assertEqual(slot.runtime.kernel_id, "warm-kernel-123")
        fake_client.assign_runtime.assert_not_called()
        fake_client.create_kernel.assert_not_called()
        self.assertEqual(slot.status, "ready")

    def test_slot_start_recovers_from_412_via_reusable_runtime(self):
        rt = colab_api.ColabRuntime(
            runtime_id="ep-412",
            endpoint="ep-reused-412",
            nbh="",
            accelerator="L4",
            shape="standard",
            variant="GPU",
            proxy_url="https://l4.colab.dev",
            proxy_token="tok",
            token_expires_at=time.time() + 3600,
            kernel_id="",
        )
        fake_client = mock.MagicMock()
        fake_client.assign_runtime.side_effect = colab_api.ColabTooManyAssignmentsError("412", status_code=412)
        fake_client.find_reusable_runtimes.return_value = [rt]
        fake_client.list_kernels.return_value = []
        fake_client.create_kernel.side_effect = lambda r, **_kw: setattr(r, "kernel_id", "new-k") or "new-k"
        fake_client.execute_code.side_effect = [
            colab_api.ExecResult(ok=True, stdout=""),
            colab_api.ExecResult(
                ok=True,
                stdout='__MING_COLAB_JSON__:{"ok": true, "sample_rate": 44100, "fst_normalization": true, "gpu": "NVIDIA L4"}',
            ),
        ]
        slot = colab_worker.ColabWorkerSlot("colab-1", fake_client, accelerator="L4", log=lambda _m: None)
        slot.start()
        self.assertEqual(slot.runtime.endpoint, "ep-reused-412")
        self.assertEqual(slot.status, "ready")

    def test_pool_fast_parallel_release_avoids_exec_lock_deadlock_and_async_idle(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            pool = colab_pool.ColabRuntimePool(account_cache_path=Path(tmp) / "cache.json")
            unassigned = []
            closed_channels = []

            fake_client = mock.MagicMock()

            def fake_close_channel(rt):
                closed_channels.append(rt.endpoint)

            def fake_unassign(rt, **_kw):
                time.sleep(0.25)
                unassigned.append(rt.endpoint)

            fake_client.close_kernel_channel.side_effect = fake_close_channel
            fake_client.unassign_runtime.side_effect = fake_unassign

            slots = []
            for idx in range(3):
                slot = colab_worker.ColabWorkerSlot(f"colab-{idx + 1}", fake_client, log=lambda _m: None)
                slot.runtime = colab_api.ColabRuntime(
                    runtime_id=f"id-{idx}",
                    endpoint=f"ep-{idx}",
                    nbh="nbh",
                    accelerator="L4",
                    shape="standard",
                    variant="GPU",
                    proxy_url="https://example",
                    proxy_token="tok",
                    token_expires_at=time.time() + 3600,
                    kernel_id=f"k-{idx}",
                )
                slot.status = "busy"
                slots.append(slot)

            with pool._lock:  # noqa: SLF001
                pool._slots = list(slots)  # noqa: SLF001

            # Hold slot 0's _exec_lock indefinitely in a background thread to verify fast release doesn't deadlock
            held = threading.Event()
            release_holder = threading.Event()

            def hold_lock():
                with slots[0]._exec_lock:  # noqa: SLF001
                    held.set()
                    release_holder.wait(5.0)

            holder = threading.Thread(target=hold_lock, daemon=True)
            holder.start()
            held.wait(1.0)
            try:
                t0 = time.perf_counter()
                released = pool.release_all(fast=True, timeout=2.0)
                elapsed = time.perf_counter() - t0
            finally:
                release_holder.set()
                holder.join(timeout=1.0)

            self.assertEqual(released, 3)
            self.assertEqual(len(unassigned), 3)
            self.assertEqual(len(closed_channels), 6)
            # 3 slots * 0.25s in parallel + 1.0s lock timeout on slot 0 << serial 3*0.25 + infinite lock
            self.assertLess(elapsed, 2.0)

            # async_release=True in mark_idle returns immediately
            for slot in slots:
                slot.runtime = colab_api.ColabRuntime(
                    runtime_id=slot.slot_id,
                    endpoint=f"ep-async-{slot.slot_id}",
                    nbh="nbh",
                    accelerator="L4",
                    shape="standard",
                    variant="GPU",
                    proxy_url="https://example",
                    proxy_token="tok",
                    token_expires_at=time.time() + 3600,
                )
                slot.status = "ready"
            unassigned.clear()
            with pool._lock:  # noqa: SLF001
                pool._slots = list(slots)  # noqa: SLF001
                pool._busy_count = 1  # noqa: SLF001
            t0 = time.perf_counter()
            pool.mark_idle(idle_minutes=0.0, async_release=True)
            self.assertLess(time.perf_counter() - t0, 0.15)
            deadline = time.perf_counter() + 2.0
            while len(unassigned) < 3 and time.perf_counter() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(unassigned), 3)

    def test_fetch_account_info_reconciles_stale_slots_and_lagged_ccu(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "colab_account_cache.json"
            pool = colab_pool.ColabRuntimePool(account_cache_path=cache_path)
            stale_rt = colab_api.ColabRuntime(
                runtime_id="ep-stale",
                endpoint="ep-stale",
                nbh="n1",
                accelerator="L4",
                shape="standard",
                variant="GPU",
                proxy_url="https://example",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
            )
            stale_slot = colab_worker.ColabWorkerSlot("colab-1", pool.client, log=lambda _m: None)
            stale_slot.runtime = stale_rt
            stale_slot.status = "ready"

            starting_slot = colab_worker.ColabWorkerSlot("colab-2", pool.client, log=lambda _m: None)
            starting_slot.status = "starting"

            timer = threading.Timer(60.0, lambda: None)
            timer.daemon = True
            timer.start()
            with pool._lock:  # noqa: SLF001
                pool._slots = [stale_slot, starting_slot]  # noqa: SLF001
                pool._idle_timer = timer  # noqa: SLF001
                pool._idle_deadline = time.time() + 60.0  # noqa: SLF001

            # Lagged ccu-info says 1 active assignment & rate 2.73, while live list_assignments is empty
            lagged_info = colab_api.ColabAccountInfo(
                email="user@example.com",
                subscription_tier="Colab Pro",
                current_balance=90.0,
                consumption_rate_hourly=2.73,
                active_assignments=1,
                eligible_gpus=["L4", "T4"],
            )
            try:
                with (
                    mock.patch.object(pool.client, "get_account_info", return_value=lagged_info),
                    mock.patch.object(pool.client, "list_assignments", return_value=[]),
                    mock.patch.object(pool.client, "close_kernel_channel") as close_ws,
                ):
                    info = pool.fetch_account_info(model_variant="0.5b")
                self.assertEqual(info.active_assignments, 0)
                self.assertEqual(info.consumption_rate_hourly, 0.0)
                self.assertEqual(stale_slot.status, "released")
                self.assertIsNone(stale_slot.runtime)
                close_ws.assert_called_once_with(stale_rt)
                # starting slot must not be evicted
                self.assertEqual(len(pool._slots), 1)  # noqa: SLF001
                self.assertIs(pool._slots[0], starting_slot)  # noqa: SLF001

                # Now remove starting_slot too and verify idle timer & config signature clear
                with pool._lock:  # noqa: SLF001
                    pool._slots = [
                        colab_worker.ColabWorkerSlot("colab-3", pool.client, log=lambda _m: None)
                    ]  # noqa: SLF001
                    pool._slots[0].runtime = stale_rt  # noqa: SLF001
                    pool._slots[0].status = "ready"  # noqa: SLF001
                    pool._config_signature = ("0.5b", "L4", "standard", "git")  # noqa: SLF001
                with (
                    mock.patch.object(pool.client, "get_account_info", return_value=lagged_info),
                    mock.patch.object(pool.client, "list_assignments", return_value=[]),
                    mock.patch.object(pool.client, "close_kernel_channel"),
                ):
                    pool.fetch_account_info(model_variant="0.5b")
                self.assertEqual(pool._slots, [])  # noqa: SLF001
                self.assertIsNone(pool._idle_timer)  # noqa: SLF001
                self.assertEqual(pool.idle_remaining_seconds(), 0.0)
                self.assertIsNone(pool._config_signature)  # noqa: SLF001
            finally:
                timer.cancel()

    def test_release_all_and_async_mark_idle_zero_cached_account_assignments(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "colab_account_cache.json"
            pool = colab_pool.ColabRuntimePool(account_cache_path=cache_path)
            initial_info = colab_api.ColabAccountInfo(
                email="user@example.com",
                subscription_tier="Colab Pro",
                current_balance=88.0,
                consumption_rate_hourly=2.73,
                active_assignments=1,
                eligible_gpus=["L4", "T4"],
            )
            remote_item = {
                "endpoint": "ep-1",
                "accelerator": "L4",
                "runtimeProxyInfo": {"url": "https://ex", "token": "tok", "tokenExpiresInSeconds": 3600},
            }
            with (
                mock.patch.object(pool.client, "get_account_info", return_value=initial_info),
                mock.patch.object(pool.client, "list_assignments", return_value=[remote_item]),
            ):
                pool.fetch_account_info(model_variant="0.5b")

            # release_all immediately zeros active_assignments and consumption_rate in memory & disk cache
            slot = colab_worker.ColabWorkerSlot("colab-1", pool.client, log=lambda _m: None)
            slot.runtime = colab_api.ColabRuntime(
                runtime_id="ep-1",
                endpoint="ep-1",
                nbh="nbh",
                accelerator="L4",
                shape="standard",
                variant="GPU",
                proxy_url="https://ex",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
            )
            slot.status = "ready"
            with pool._lock:  # noqa: SLF001
                pool._slots = [slot]  # noqa: SLF001
            with mock.patch.object(pool.client, "unassign_runtime"):
                pool.release_all()
            cached = pool.get_cached_account_info(model_variant="0.5b")
            self.assertIsNotNone(cached)
            self.assertEqual(cached[0].active_assignments, 0)
            self.assertEqual(cached[0].consumption_rate_hourly, 0.0)
            disk_payload = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_payload["active_assignments"], 0)
            self.assertEqual(disk_payload["consumption_rate_hourly"], 0.0)

            # async mark_idle(idle_minutes=0.0) also zeros cached active_assignments immediately
            with (
                mock.patch.object(pool.client, "get_account_info", return_value=initial_info),
                mock.patch.object(pool.client, "list_assignments", return_value=[remote_item]),
            ):
                pool.fetch_account_info(model_variant="0.5b")
            slot2 = colab_worker.ColabWorkerSlot("colab-1", pool.client, log=lambda _m: None)
            slot2.runtime = colab_api.ColabRuntime(
                runtime_id="ep-2",
                endpoint="ep-2",
                nbh="nbh",
                accelerator="L4",
                shape="standard",
                variant="GPU",
                proxy_url="https://ex",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
            )
            slot2.status = "ready"
            with pool._lock:  # noqa: SLF001
                pool._slots = [slot2]  # noqa: SLF001
                pool._busy_count = 1  # noqa: SLF001
            logs = []
            done_event = threading.Event()

            def fake_unassign(_rt, **_kw):
                done_event.set()

            with mock.patch.object(pool.client, "unassign_runtime", side_effect=fake_unassign):
                pool.mark_idle(idle_minutes=0.0, log=logs.append, async_release=True)
                self.assertTrue(done_event.wait(2.0))
            cached2 = pool.get_cached_account_info(model_variant="0.5b")
            self.assertIsNotNone(cached2)
            self.assertEqual(cached2[0].active_assignments, 0)
            self.assertEqual(cached2[0].consumption_rate_hourly, 0.0)
            self.assertTrue(any("正在立即释放 1 个实例" in line for line in logs), logs)

    def test_auth_refresh_does_not_block_status_configure_or_pool_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = Path(tmp) / "creds.json"
            cred_path.write_text('{"token":"old","refresh_token":"rt"}', encoding="utf-8")
            pool = colab_pool.ColabRuntimePool(
                account_cache_path=Path(tmp) / "colab_cache.json"
            )
            pool._auth = colab_auth.ColabAuthManager(  # noqa: SLF001
                credentials_path=cred_path,
                use_keyring=False,
            )

            class StaleCreds:
                valid = False
                token = "old"
                refresh_token = "rt"

                def to_json(self):
                    return '{"token":"new","refresh_token":"rt"}'

            entered = threading.Event()
            release = threading.Event()

            def slow_refresh(creds):
                entered.set()
                release.wait(2.0)
                creds.valid = True
                creds.token = "ya29.refreshed"
                return creds

            with mock.patch.object(
                pool._auth, "_load_oauth2_credentials", return_value=StaleCreds()  # noqa: SLF001
            ), mock.patch.object(
                pool._auth, "_refresh_creds", side_effect=slow_refresh  # noqa: SLF001
            ):
                t = threading.Thread(target=pool._auth.get_access_token, daemon=True)  # noqa: SLF001
                t.start()
                self.assertTrue(entered.wait(1.0))

                t0 = time.monotonic()
                st = pool._auth.status(probe_email=False)  # noqa: SLF001
                pool._auth.configure(proxy="http://127.0.0.1:7890")  # noqa: SLF001
                pool.refresh_client_config()
                dt = time.monotonic() - t0

                self.assertTrue(st["signed_in"])
                self.assertLess(dt, 0.15, f"UI 线程调用 auth/pool 被慢刷新阻塞了 {dt:.3f}s")

                release.set()
                t.join(2.0)


if __name__ == "__main__":
    unittest.main()
