"""Offline contract tests for the VFO-73 payload writer/reader (no cluster,
no network beyond loopback). Run from the repository root:

    python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -v
"""

import hashlib
import importlib.util
import io
import json
import logging
import os
import base64
import secrets
import socket
import pathlib
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
TEST_TOKEN = secrets.token_urlsafe(24)


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


writer = _load("llm_payload_capture", "staged/litellm-integration/llm_payload_capture.py")
reader = _load("payload_reader", "base/payload_reader.py")


class RedactionTests(unittest.TestCase):
    def test_core_only_import_never_reads_proxy_environment(self):
        from unittest.mock import patch
        import builtins
        spec = importlib.util.spec_from_file_location("profile_capture_core", ROOT / "staged/litellm-integration/llm_payload_capture.py")
        module = importlib.util.module_from_spec(spec)
        module.CORE_ONLY = True
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            if name.startswith("litellm"):
                raise AssertionError("core import must not load the proxy SDK")
            return original(name, *args, **kwargs)
        with patch.dict(os.environ, {"LLM_PAYLOAD_CAPTURE_ENABLED": "true", "LLM_PAYLOAD_MAX_BYTES": "not-an-integer"}), patch("builtins.__import__", guarded):
            spec.loader.exec_module(module)
            self.assertIsNone(module.proxy_handler_instance)
            self.assertFalse(module.CaptureConfig(env={}).enabled)

    def test_credential_fields_redacted_at_depth(self):
        generated = secrets.token_urlsafe(24)
        data = {
            "headers": {"Authorization": "Bearer " + generated,
                        "X-API-Key": "key-" + generated},
            "nested": {"deep": [{"api_key": generated, "content": "keep me"}]},
            "aws_secret_access_key": generated,
            "client_secret": generated,
            "password": generated,
            "cookie": generated,
        }
        out = writer.redact(data)
        self.assertEqual(out["headers"]["Authorization"], writer.REDACTED)
        self.assertEqual(out["headers"]["X-API-Key"], writer.REDACTED)
        self.assertEqual(out["nested"]["deep"][0]["api_key"], writer.REDACTED)
        self.assertEqual(out["aws_secret_access_key"], writer.REDACTED)
        self.assertEqual(out["client_secret"], writer.REDACTED)
        self.assertEqual(out["password"], writer.REDACTED)
        self.assertEqual(out["cookie"], writer.REDACTED)
        # Ordinary content preserved verbatim.
        self.assertEqual(out["nested"]["deep"][0]["content"], "keep me")

    def test_credential_shaped_strings_scrubbed(self):
        shaped = "".join(("sk-", secrets.token_hex(12)))
        bearer = "Authorization: Bearer " + secrets.token_urlsafe(24)
        basic = "Authorization: Basic " + base64.b64encode(secrets.token_bytes(24)).decode()
        aws = "AWSID " + "AKIA" + "".join(secrets.choice("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(16))
        self.assertIn(writer.REDACTED, writer.scrub_string("use " + shaped + " now"))
        self.assertIn(writer.REDACTED, writer.scrub_string(bearer))
        self.assertIn(writer.REDACTED, writer.scrub_string(basic))
        self.assertIn(writer.REDACTED, writer.scrub_string(aws))
        self.assertIn(writer.REDACTED, writer.redact({"arguments": json.dumps({"client_secret": secrets.token_urlsafe(24)})})["arguments"])
        self.assertIn(writer.REDACTED, writer.redact({"result": json.dumps({"nested": {"secret_access_key": secrets.token_urlsafe(24)}})})["result"])
        self.assertIn(writer.REDACTED, writer.scrub_string("X-API-Key: " + secrets.token_urlsafe(24)))
        # Ordinary text untouched.
        self.assertEqual(writer.scrub_string("the token of appreciation"), "the token of appreciation")

    def test_depth_and_node_exhaustion_reject_instead_of_truncate(self):
        deeply_nested = "leaf"
        for _ in range(writer._MAX_RECURSION_DEPTH + 3):
            deeply_nested = [deeply_nested]
        with self.assertRaisesRegex(ValueError, "nesting depth"):
            writer.redact(deeply_nested)
        with self.assertRaisesRegex(ValueError, "traversal budget"):
            writer.redact([None] * (writer._MAX_NODES + 1))

    def test_large_content_not_truncated(self):
        big = "x" * 2_000_000
        out = writer.redact({"content": big})
        self.assertEqual(out["content"], big)

    def test_encoded_tool_values_are_redacted_after_whitespace_and_above_one_mib(self):
        secret = secrets.token_urlsafe(24)
        for ordinary in ('keep', 'x' * 1_100_000):
            value = ' \n' + json.dumps({'password': secret, 'ordinary': ordinary})
            cleaned = writer.redact({'arguments': value})['arguments']
            self.assertNotIn(secret, cleaned)
            self.assertEqual(json.loads(cleaned)['ordinary'], ordinary)
        ordinary_json = ' \n{ "ordinary" : "preserve formatting" }\n'
        self.assertEqual(writer.redact(ordinary_json), ordinary_json)
        self.assertEqual(writer.redact('[discussion] ordinary prose'), '[discussion] ordinary prose')

    def test_entire_cookie_header_and_short_authorization_values_are_redacted(self):
        secret = secrets.token_urlsafe(24)
        for value in ('Cookie: first=ok; session=' + secret,
                      'Authorization: Basic ' + secret,
                      'Authorization: Bearer ' + secret):
            self.assertNotIn(secret, writer.scrub_string(value))
        self.assertNotIn('tiny', writer.scrub_string('Bearer tiny'))

    def test_partial_and_nested_encoded_tool_credentials_do_not_leak(self):
        secret = secrets.token_urlsafe(24)
        values = [
            '{"password": "' + secret,
            json.dumps(json.dumps({'password': secret, 'ordinary': 'keep'})),
        ]
        for value in values:
            self.assertNotIn(secret, writer.redact({'arguments': value})['arguments'])


class SchemaTests(unittest.TestCase):
    def test_build_payload_shape_and_correlation(self):
        kwargs = {
            "model": "local/test",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
            "litellm_call_id": "call-1",
            "litellm_params": {"metadata": {"request_id": "req-1",
                                            "headers": {"Authorization": "Bearer " + secrets.token_urlsafe(24)}}},
        }
        response = {"id": "resp-1", "choices": [{"message": {
            "content": "hi", "tool_calls": [{"id": "tc-1", "type": "function"}]},
            "finish_reason": "stop"}], "usage": {"total_tokens": 5}}
        payload = writer.build_payload(kwargs, response)
        span = payload.pop("_span")
        self.assertIsNone(span)
        self.assertEqual(payload["schema_version"], 1)
        self.assertRegex(payload["payload_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(payload["correlation"]["request_id"], "req-1")
        self.assertEqual(payload["correlation"]["litellm_call_id"], "call-1")
        self.assertEqual(payload["correlation"]["tool_call_ids"], ["tc-1"])
        self.assertTrue(payload["request"]["stream"])
        self.assertEqual(payload["request"]["received_headers"]["Authorization"], writer.REDACTED)
        self.assertEqual(payload["status"], "success")
        # canonical json is deterministic and serializable
        self.assertEqual(writer.canonical_json(payload), writer.canonical_json(payload))

    def test_failure_payload(self):
        payload = writer.build_payload({"messages": []}, None, error=ValueError("request body may contain secrets"))
        payload.pop("_span")
        self.assertEqual(payload["status"], "failure")
        self.assertEqual(payload["error"], {"type": "ValueError"})


class CaptureCoreTests(unittest.TestCase):
    def _core(self, uploader=None, **overrides):
        env = {
            "LLM_PAYLOAD_CAPTURE_ENABLED": "true",
            "LLM_PAYLOAD_S3_ENDPOINT": "http://127.0.0.1:1",
            "LLM_PAYLOAD_S3_ACCESS_KEY_ID": "fake",
            "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY": "fake",
        }
        env.update({k: str(v) for k, v in overrides.items()})
        config = writer.CaptureConfig(env=env)
        core = writer.CaptureCore(config, uploader=uploader)
        return core

    def _payload(self, size_hint=10):
        return {"schema_version": 1, "payload_id": "a" * 32,
                "captured_at": "2026-01-01T00:00:00+00:00", "pad": "x" * size_hint}

    def test_upload_success(self):
        uploaded = []
        core = self._core(uploader=lambda pid, body: uploaded.append((pid, body)))
        status, pid = core.submit(self._payload())
        self.assertEqual(status, "queued")
        deadline = time.time() + 5
        while time.time() < deadline and core.counters.get("uploaded", 0) == 0:
            time.sleep(0.02)
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(core.counters["uploaded"], 1)

    def test_capture_emits_body_free_correlated_json_for_reader_navigation(self):
        stream = io.StringIO()
        core = self._core(uploader=lambda *_: None)
        core._event_logger.handlers[0].setStream(stream)
        payload = self._payload()
        payload['correlation'] = {'trace_id': 'b' * 32, 'span_id': 'c' * 16,
                                  'request_id': 'must-not-log'}
        payload['request'] = {'messages': [{'content': 'private body'}]}
        core.submit_async(payload)
        core.drain()
        rows = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertTrue(any(row['llm.payload.status'] == 'available' for row in rows))
        self.assertTrue(all(row['trace_id'] == 'b' * 32 and row['span_id'] == 'c' * 16 for row in rows))
        self.assertTrue(all(row['llm.payload.ref'] == 'a' * 32 for row in rows))
        self.assertNotIn('private body', stream.getvalue())
        self.assertNotIn('must-not-log', stream.getvalue())
        stream.seek(0); stream.truncate()
        core._safe_log('upload', 'a' * 32, 'available', correlation={'trace_id': 'evil\nbody', 'span_id': '0' * 16})
        self.assertNotIn('trace_id', json.loads(stream.getvalue()))
        self.assertNotIn('span_id', json.loads(stream.getvalue()))

    def test_oversize_rejected_explicitly(self):
        calls = []
        core = self._core(uploader=lambda pid, body: calls.append(pid),
                          LLM_PAYLOAD_MAX_BYTES=64)
        status, _ = core.submit(self._payload(size_hint=10_000))
        self.assertEqual(status, "rejected_oversize")
        self.assertEqual(core.counters["rejected_oversize"], 1)
        self.assertEqual(calls, [])

    def test_queue_full_drops_without_blocking(self):
        gate = threading.Event()
        core = self._core(uploader=lambda pid, body: gate.wait(5),
                          LLM_PAYLOAD_QUEUE_MAX=1, LLM_PAYLOAD_WORKERS=1)
        s1, _ = core.submit(self._payload())          # taken by worker
        s2, _ = core.submit(self._payload())          # fills queue
        s3, _ = core.submit(self._payload())          # must drop, not block
        self.assertEqual(s1, "queued")
        self.assertIn(s2, ("queued", "dropped_queue_full"))
        self.assertEqual(s3, "dropped_queue_full")
        self.assertGreaterEqual(core.counters["dropped_queue_full"], 1)
        gate.set()

    def test_retry_then_success(self):
        state = {"n": 0}

        def flaky(pid, body):
            state["n"] += 1
            if state["n"] < 3:
                raise OSError("s3 down")

        core = self._core(uploader=flaky, LLM_PAYLOAD_RETRY_ATTEMPTS=3)
        core.submit(self._payload())
        deadline = time.time() + 15
        while time.time() < deadline and core.counters.get("uploaded", 0) == 0:
            time.sleep(0.05)
        self.assertEqual(core.counters["uploaded"], 1)
        self.assertEqual(core.counters["retries"], 2)

    def test_retry_age_bounded(self):
        def always_fail(pid, body):
            raise OSError("s3 down")

        core = self._core(uploader=always_fail, LLM_PAYLOAD_RETRY_ATTEMPTS=5,
                          LLM_PAYLOAD_RETRY_MAX_AGE_SECONDS=1)
        pid = "9" * 32
        body = writer.canonical_json(self._payload())
        core._queue.put_nowait((pid, body, len(body), time.monotonic() - 60, None, {}))
        core._ensure_started()
        deadline = time.time() + 5
        while time.time() < deadline and core.counters.get("expired", 0) == 0:
            time.sleep(0.02)
        self.assertEqual(core.counters["expired"], 1)
        self.assertEqual(core.counters["retries"], 0)
        self.assertEqual(core.counters["failed"], 0)
        core.drain()

    def test_disabled_core_is_inert(self):
        core = self._core(uploader=None)
        status, _ = core.submit(self._payload())
        self.assertEqual(status, "disabled")

    def test_missing_config_disables(self):
        config = writer.CaptureConfig(env={"LLM_PAYLOAD_CAPTURE_ENABLED": "true"})
        self.assertIn("LLM_PAYLOAD_S3_ENDPOINT", config.missing_fields())


class ReaderLogicTests(unittest.TestCase):
    def config(self, **overrides):
        env = {
            "PAYLOAD_READER_TOKEN": TEST_TOKEN,
            "S3_ACCESS_KEY_ID": "fake",
            "S3_SECRET_ACCESS_KEY": "fake",
        }
        env.update({k: str(v) for k, v in overrides.items()})
        return reader.Config(env=env)

    def test_id_validation_rejects_traversal(self):
        for bad in ["..", "..%2f..", "z" * 32, "A" * 32, "a" * 31, "a" * 33,
                    "a" * 31 + "/", "bucket/key", ""]:
            self.assertFalse(reader.PAYLOAD_ID_RE.match(bad), bad)
        self.assertTrue(reader.PAYLOAD_ID_RE.match("a" * 32))

    def test_session_mint_validate_tamper(self):
        config = self.config(PAYLOAD_READER_SESSION_TTL_SECONDS=60)
        sessions = reader.Sessions(config)
        value = sessions.mint()
        self.assertTrue(sessions.valid(value))
        expiry, _, mac = value.partition(".")
        self.assertFalse(sessions.valid(f"{int(expiry) + 1}.{mac}"))
        self.assertFalse(sessions.valid(value[:-1] + ("0" if value[-1] != "0" else "1")))
        with self.assertRaisesRegex(ValueError, "session TTL"):
            reader.Config(env={"PAYLOAD_READER_TOKEN": "t",
                               "PAYLOAD_READER_SESSION_TTL_SECONDS": "-5"})

    def test_sigv4_deterministic_shape(self):
        headers = reader.sigv4_headers(
            "GET", "http://garage.svc:3900/llm-payloads/" + "a" * 32 + ".json",
            "us-east-1", "AK", "SK")
        self.assertTrue(headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/"))
        self.assertIn("SignedHeaders=host;x-amz-content-sha256;x-amz-date",
                      headers["Authorization"])
        again = reader.sigv4_headers(
            "GET", "http://garage.svc:3900/llm-payloads/" + "a" * 32 + ".json",
            "us-east-1", "AK", "SK")
        self.assertEqual(headers["x-amz-content-sha256"], again["x-amz-content-sha256"])

    def test_redirects_are_not_followed_with_signed_headers(self):
        redirected = []

        class Destination(BaseHTTPRequestHandler):
            def do_GET(self):
                redirected.append(True)
                self.send_response(200)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        destination = ThreadingHTTPServer(("127.0.0.1", 0), Destination)
        dest_thread = threading.Thread(target=destination.serve_forever, daemon=True)
        dest_thread.start()

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{destination.server_port}/steal")
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        try:
            config = reader.Config(env={
                "PAYLOAD_READER_TOKEN": TEST_TOKEN,
                "S3_ACCESS_KEY_ID": "synthetic-ak", "S3_SECRET_ACCESS_KEY": "synthetic-sk",
                "GARAGE_S3_ENDPOINT": f"http://127.0.0.1:{upstream.server_port}",
            })
            with self.assertRaises(reader.UpstreamError):
                reader.S3Store(config).get("" + "a" * 32 + ".json", 1024)
            self.assertEqual(redirected, [])
        finally:
            upstream.shutdown()
            upstream.server_close()
            destination.shutdown()
            destination.server_close()


class ReaderHttpTests(unittest.TestCase):
    """End-to-end HTTP behavior against a fake in-memory object store."""

    @classmethod
    def setUpClass(cls):
        cls.httpd = reader.ReaderServer(reader.Config(env={
            "PAYLOAD_READER_TOKEN": TEST_TOKEN,
            "S3_ACCESS_KEY_ID": "fake", "S3_SECRET_ACCESS_KEY": "fake",
            "PAYLOAD_READER_PORT": "0",
            "PAYLOAD_RETENTION_SECONDS": "3600",
        }))
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.objects = {}
        self.httpd.app.store = FakeStore(self.objects)

    def put_object(self, pid, body, *, age_seconds=0, sha=None, schema="1"):
        meta = {
            "last-modified": reader.format_datetime(
                datetime.now(timezone.utc) - timedelta(seconds=age_seconds)),
            "x-amz-meta-schema-version": schema,
            "x-amz-meta-sha256": sha or hashlib.sha256(body).hexdigest(),
            "content-length": str(len(body)),
        }
        self.objects[pid] = (meta, body)

    def request(self, path, token=TEST_TOKEN, method="GET", headers=None):
        req = urllib.request.Request(self.base + path, method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _doc(self, pid, captured_at=None):
        return json.dumps({
            "schema_version": 1, "payload_id": pid,
            "captured_at": captured_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "request": {"messages": [{"role": "user", "content": "secret-free prompt"}]},
        }).encode()

    def test_unauthorized(self):
        status, _, body = self.request("/payloads/" + "a" * 32, token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["status"], "unauthorized")
        status, _, _ = self.request("/payloads/" + "a" * 32, token=None)
        self.assertEqual(status, 401)

    def test_traversal_and_malformed_ids(self):
        for path in ["/payloads/..%2f..%2fetc%2fpasswd", "/payloads/../etc",
                     "/payloads/" + "A" * 32, "/payloads/nope"]:
            status, _, body = self.request(path)
            self.assertEqual(status, 400, path)
            self.assertEqual(json.loads(body)["status"], "malformed-request")

    def test_available_roundtrip_large_content(self):
        pid = "b" * 32
        doc = json.dumps({"schema_version": 1, "payload_id": pid,
                          "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "request": {"messages": [{"role": "user", "content": "y" * 500_000}]}}).encode()
        self.put_object(pid, doc)
        status, headers, body = self.request("/payloads/" + pid)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Payload-Status"], "available")
        self.assertEqual(json.loads(body)["request"]["messages"][0]["content"], "y" * 500_000)

    def test_not_found(self):
        status, _, body = self.request("/payloads/" + "c" * 32)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["status"], "not-found")

    def test_expired_enforced_without_physical_delete(self):
        pid = "d" * 32
        self.put_object(pid, self._doc(pid), age_seconds=7201)
        status, headers, body = self.request("/payloads/" + pid)
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(body)["status"], "expired")
        self.assertEqual(headers["X-Payload-Status"], "expired")
        self.assertIn("X-Payload-Expires-At", headers)
        self.assertIn(pid, self.objects)  # bytes may still exist; access denied

    def _put_with_times(self, pid, *, last_modified, captured_at):
        doc = json.dumps({"schema_version": 1, "payload_id": pid,
                          "captured_at": captured_at,
                          "request": {"messages": [{"role": "user",
                                                    "content": "restored-secret-content"}]}}).encode()
        self.objects[pid] = ({
            "last-modified": reader.format_datetime(last_modified),
            "x-amz-meta-schema-version": "1",
            "x-amz-meta-sha256": hashlib.sha256(doc).hexdigest(),
            "content-length": str(len(doc)),
        }, doc)
        return doc

    def test_restored_backdated_document_expires_by_earlier_cutoff(self):
        # Garage reports a fresh upload time (restore/re-upload), but the
        # integrity-verified captured_at is older than the retention window.
        # The earlier cutoff governs: 410 before serving, on GET and HEAD.
        pid = "a" * 31 + "1"
        last_modified = datetime.now(timezone.utc).replace(microsecond=0)
        captured = last_modified - timedelta(seconds=7200)  # > 3600s retention
        doc = self._put_with_times(pid, last_modified=last_modified,
                                   captured_at=captured.isoformat(timespec="seconds"))
        status, headers, body = self.request("/payloads/" + pid)
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(body)["status"], "expired")
        self.assertEqual(headers["X-Payload-Status"], "expired")
        expected = (captured + timedelta(seconds=3600)).isoformat(timespec="seconds")
        self.assertEqual(headers["X-Payload-Expires-At"], expected)
        self.assertNotIn(b"restored-secret-content", body)  # no payload bytes served
        self.assertEqual(json.loads(body)["expired_at"], expected)
        status, headers, body = self.request("/payloads/" + pid, method="HEAD")
        self.assertEqual(status, 410)
        self.assertEqual(body, b"")
        self.assertEqual(headers["X-Payload-Status"], "expired")

    def test_expiry_cutoff_is_earlier_of_verified_times_never_extends(self):
        # captured_at slightly ahead of Last-Modified (within skew tolerance)
        # must NOT extend the window: the cutoff stays Last-Modified-based.
        pid = "b" * 31 + "2"
        last_modified = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=60)
        captured = last_modified + timedelta(seconds=100)
        self._put_with_times(pid, last_modified=last_modified,
                             captured_at=captured.isoformat(timespec="seconds"))
        status, headers, _ = self.request("/payloads/" + pid)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Payload-Status"], "available")
        expected = (last_modified + timedelta(seconds=3600)).isoformat(timespec="seconds")
        self.assertEqual(headers["X-Payload-Expires-At"], expected)

    def test_backdated_within_window_serves_with_earlier_cutoff(self):
        pid = "c" * 31 + "3"
        last_modified = datetime.now(timezone.utc).replace(microsecond=0)
        captured = last_modified - timedelta(seconds=1800)  # inside the window
        self._put_with_times(pid, last_modified=last_modified,
                             captured_at=captured.isoformat(timespec="seconds"))
        status, headers, _ = self.request("/payloads/" + pid)
        self.assertEqual(status, 200)
        expected = (captured + timedelta(seconds=3600)).isoformat(timespec="seconds")
        self.assertEqual(headers["X-Payload-Expires-At"], expected)

    def test_integrity_failure(self):
        pid = "e" * 32
        self.put_object(pid, self._doc(pid), sha="0" * 64)
        status, _, body = self.request("/payloads/" + pid)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["status"], "integrity-failure")

    def test_malformed_metadata(self):
        pid = "f" * 32
        self.put_object(pid, self._doc(pid), schema="2")
        self.assertEqual(self.request("/payloads/" + pid)[0], 400)
        self.put_object(pid, self._doc(pid), schema="")
        self.assertEqual(self.request("/payloads/" + pid)[0], 400)
        self.put_object(pid, b"not json", sha="0" * 64)
        self.assertEqual(self.request("/payloads/" + pid)[0], 400)

    def test_forged_capture_time_rejected(self):
        pid = "1" * 32
        future = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
        self.put_object(pid, self._doc(pid, captured_at=future))
        status, _, body = self.request("/payloads/" + pid)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["status"], "malformed-metadata")

    def test_id_mismatch_rejected(self):
        pid = "2" * 32
        self.put_object(pid, self._doc("3" * 32))
        self.assertEqual(self.request("/payloads/" + pid)[0], 400)

    def test_upstream_outage_is_502(self):
        class BrokenStore(FakeStore):
            def head(self, key, *, deadline=None):
                raise reader.UpstreamError("connection-refused")

        self.httpd.app.store = BrokenStore({})
        status, _, body = self.request("/payloads/" + "4" * 32)
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["status"], "upstream-unavailable")

    def test_login_cookie_flow(self):
        data = ("token=" + urllib.parse.quote(TEST_TOKEN)).encode()
        req = urllib.request.Request(self.base + "/login", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5) as response:
            cookie = response.headers["Set-Cookie"]
            self.assertEqual(response.status, 200)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=Lax", cookie)
        value = cookie.split("llm_payload_session=")[1].split(";")[0]
        pid = "5" * 32
        self.put_object(pid, self._doc(pid))
        status, _, _ = self.request("/payloads/" + pid, token=None,
                                    headers={"Cookie": f"llm_payload_session={value}"})
        self.assertEqual(status, 200)
        status, _, _ = self.request("/payloads/" + pid, token=None,
                                    headers={"Cookie": "llm_payload_session=9999999999." + "0" * 64})
        self.assertEqual(status, 401)

    def test_head_no_body(self):
        pid = "6" * 32
        self.put_object(pid, self._doc(pid))
        status, headers, body = self.request("/payloads/" + pid, method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def raw_request(self, method, path, headers=None, body=None):
        """Raw HTTP control: redirects are not followed, headers inspected."""
        import http.client
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_browser_navigation_gets_login_return_path_without_token(self):
        pid = "d" * 31 + "4"
        self.put_object(pid, self._doc(pid))
        status, headers, _ = self.raw_request(
            "GET", "/payloads/" + pid, headers={"Accept": "text/html"})
        self.assertEqual(status, 302)
        location = headers["Location"]
        self.assertTrue(location.startswith("/login?next="), location)
        # The return path carries only the opaque payload path — never a token.
        self.assertNotIn(TEST_TOKEN, location)
        self.assertIn(urllib.parse.quote("/payloads/" + pid, safe=""), location)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_api_clients_keep_plain_401_and_no_validity_oracle(self):
        pid = "e" * 31 + "5"
        self.put_object(pid, self._doc(pid))
        for accept in (None, "*/*", "application/json"):
            headers = {} if accept is None else {"Accept": accept}
            status, _, _ = self.raw_request("GET", "/payloads/" + pid, headers=headers)
            self.assertEqual(status, 401, accept)
        # Browsers are not redirected for malformed ids either (no oracle).
        status, _, _ = self.raw_request(
            "GET", "/payloads/nope", headers={"Accept": "text/html"})
        self.assertEqual(status, 401)

    def test_login_page_and_post_return_path_round_trip(self):
        pid = "f" * 31 + "6"
        self.put_object(pid, self._doc(pid))
        target = "/payloads/" + pid
        status, _, body = self.raw_request(
            "GET", "/login?next=" + urllib.parse.quote(target, safe=""))
        self.assertEqual(status, 200)
        self.assertIn(b'name="next"', body)
        self.assertIn(target.encode(), body)  # escaped into the hidden field
        form = urllib.parse.urlencode({"token": TEST_TOKEN, "next": target}).encode()
        status, headers, _ = self.raw_request(
            "POST", "/login",
            headers={"Content-Type": "application/x-www-form-urlencoded"}, body=form)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], target)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=Lax", cookie)
        session = cookie.split("llm_payload_session=")[1].split(";")[0]
        status, headers, body = self.raw_request(
            "GET", target, headers={"Cookie": f"llm_payload_session={session}"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["payload_id"], pid)

    def test_invalid_next_is_never_redirected_or_reflected(self):
        pid = "0" * 31 + "7"
        self.put_object(pid, self._doc(pid))
        evil = "https://evil.example/payloads/" + pid
        form = urllib.parse.urlencode({"token": TEST_TOKEN, "next": evil}).encode()
        status, headers, body = self.raw_request(
            "POST", "/login",
            headers={"Content-Type": "application/x-www-form-urlencoded"}, body=form)
        # No open redirect: the JSON API behavior is preserved, cookie still set.
        self.assertEqual(status, 200)
        self.assertNotIn("Location", headers)
        self.assertIn("Set-Cookie", headers)
        status, _, body = self.raw_request("GET", "/login?next=" + urllib.parse.quote(evil, safe=""))
        self.assertEqual(status, 200)
        self.assertNotIn(b"evil.example", body)
        self.assertNotIn(b'name="next"', body)

    def test_log_hygiene_no_bodies(self):
        pid = "7" * 32
        marker = "CANARY-MUST-NOT-APPEAR-IN-LOGS"
        doc = json.dumps({"schema_version": 1, "payload_id": pid,
                          "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "request": {"messages": [{"role": "user", "content": marker}]}}).encode()
        self.put_object(pid, doc)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        reader.log.addHandler(handler)
        try:
            self.request("/payloads/" + pid)
            self.request("/payloads/" + "8" * 32)
            self.request("/payloads/bad", token="wrong")
        finally:
            reader.log.removeHandler(handler)
        self.assertNotIn(marker, stream.getvalue())

    def test_metrics_endpoint(self):
        status, _, body = self.request("/metrics", token=None)
        self.assertEqual(status, 200)
        self.assertIn(b"llm_payload_reader_", body)

    def test_malformed_cookie_and_future_server_time(self):
        status, _, _ = self.request("/payloads/" + "a" * 32, token=None,
                                    headers={"Cookie": "llm_payload_session=%zz"})
        self.assertEqual(status, 401)
        pid = "9" * 32
        self.put_object(pid, self._doc(pid), age_seconds=-1000)
        status, _, body = self.request("/payloads/" + pid)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["status"], "malformed-metadata")

    def test_malformed_content_length_request_is_safe_400(self):
        sock = socket.create_connection(("127.0.0.1", self.httpd.server_address[1]), timeout=2)
        try:
            sock.sendall(b"POST /login?credential-query-must-not-echo HTTP/1.1\r\nHost: local\r\nContent-Length: nope\r\nConnection: close\r\n\r\n")
            response = sock.recv(4096)
        finally:
            sock.close()
        self.assertIn(b"400", response.split(b"\r\n", 1)[0])
        self.assertNotIn(b"credential-query-must-not-echo", response)
        self.assertNotIn(b"nope", response)

    def test_reader_thread_cap_and_slow_client_deadline(self):
        server = reader.ReaderServer(reader.Config(env={
            "PAYLOAD_READER_TOKEN": TEST_TOKEN,
            "S3_ACCESS_KEY_ID": "fake", "S3_SECRET_ACCESS_KEY": "fake",
            "PAYLOAD_READER_PORT": "0", "PAYLOAD_MAX_CONNECTIONS": "1",
            "PAYLOAD_CLIENT_TIMEOUT_SECONDS": "1",
            "PAYLOAD_REQUEST_DEADLINE_SECONDS": "2",
        }))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        slow = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=2)
        slow.settimeout(3)
        slow.sendall(b"GET /healthz HTTP/1.1\r\nHost:")
        try:
            second = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=2)
            second.settimeout(2)
            second.sendall(b"GET /healthz HTTP/1.1\r\nHost: local\r\nConnection: close\r\n\r\n")
            response = second.recv(1024)
            second.close()
            self.assertIn(b"503 Service Unavailable", response)
        finally:
            slow.close()
            server.shutdown()
            server.server_close()

    def test_trickling_s3_response_cannot_retain_http_handler(self):
        body = json.dumps({'payload_id': 'a' * 32,
                           'captured_at': datetime.now(timezone.utc).isoformat()}).encode()
        stop = threading.Event()

        class TricklingS3(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Last-Modified', reader.format_datetime(datetime.now(timezone.utc)))
                self.send_header('x-amz-meta-schema-version', '1')
                self.send_header('x-amz-meta-sha256', hashlib.sha256(body).hexdigest())
                self.end_headers()

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    for byte in body:
                        if stop.wait(0.02):
                            break
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, *_):
                pass

        upstream = ThreadingHTTPServer(('127.0.0.1', 0), TricklingS3)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        server = reader.ReaderServer(reader.Config(env={
            'PAYLOAD_READER_TOKEN': TEST_TOKEN, 'S3_ACCESS_KEY_ID': 'fixture',
            'S3_SECRET_ACCESS_KEY': 'fixture', 'PAYLOAD_READER_PORT': '0',
            'GARAGE_S3_ENDPOINT': f'http://127.0.0.1:{upstream.server_port}',
            'PAYLOAD_MAX_CONNECTIONS': '1', 'PAYLOAD_S3_TIMEOUT_SECONDS': '0.2',
            'PAYLOAD_CLIENT_TIMEOUT_SECONDS': '0.1', 'PAYLOAD_REQUEST_DEADLINE_SECONDS': '1',
        }))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            request = urllib.request.Request(base + '/payloads/' + 'a' * 32,
                                             headers={'Authorization': 'Bearer ' + TEST_TOKEN})
            started = time.monotonic()
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request, timeout=2)
            self.assertEqual(error.exception.code, 502)
            error.exception.close()
            self.assertLess(time.monotonic() - started, 0.8)
            with urllib.request.urlopen(base + '/healthz', timeout=1) as response:
                self.assertEqual(response.status, 200)
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            upstream.shutdown()
            upstream.server_close()


class FakeStore:
    def __init__(self, objects):
        self.objects = objects

    def head(self, key, *, deadline=None):
        entry = self.objects.get(key.removesuffix(".json"))
        return None if entry is None else dict(entry[0])

    def get(self, key, limit, *, deadline=None):
        entry = self.objects.get(key.removesuffix(".json"))
        return None if entry is None else entry[1]


if __name__ == "__main__":
    unittest.main()
