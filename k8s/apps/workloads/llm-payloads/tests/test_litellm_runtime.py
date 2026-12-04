"""Exercise the actual pinned LiteLLM callback path against a mock provider.

Install only the pinned runtime and OTel SDK, then run this file with
``PYTHONPATH`` containing the installed packages:

    python3 -m pip install --target /tmp/litellm-test 'litellm==1.96.2' 'opentelemetry-sdk>=1.32,<2'
    PYTHONPATH=/tmp/litellm-test python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -p test_litellm_runtime.py -v

No provider credentials, external services, or live cluster are used.
"""

import asyncio
import importlib.util
import json
import pathlib
import secrets
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import litellm
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
except ImportError as exc:  # pragma: no cover - optional pinned runtime dependency
    litellm = None
    _IMPORT_ERROR = str(exc)
else:
    _IMPORT_ERROR = None

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
ADAPTER = COMPONENT / "staged/litellm-integration/llm_payload_capture.py"


def load_adapter():
    spec = importlib.util.spec_from_file_location("llm_payload_capture", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MockProvider(BaseHTTPRequestHandler):
    requests = []
    lock = threading.Lock()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length))
        with self.lock:
            self.requests.append(request)
        if any(m.get("content") == "trigger_failure" for m in request.get("messages", [])):
            body = json.dumps({"error": {"message": "synthetic provider failure"}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        tool_secret = secrets.token_urlsafe(24)
        arguments = json.dumps({"ordinary": "preserve-this-argument",
                                "secret_access_key": tool_secret})
        if request.get("stream"):
            events = [
                {"id": "stream-response", "object": "chat.completion.chunk", "created": 1,
                 "model": "mock", "choices": [{"index": 0,
                 "delta": {"role": "assistant", "content": "streamed-"}, "finish_reason": None}]},
                {"id": "stream-response", "object": "chat.completion.chunk", "created": 1,
                 "model": "mock", "choices": [{"index": 0,
                 "delta": {"content": "complete", "tool_calls": [{"index": 0,
                 "id": "tool-stream-1", "type": "function", "function": {
                     "name": "inspect", "arguments": arguments}}]}, "finish_reason": None}]},
                {"id": "stream-response", "object": "chat.completion.chunk", "created": 1,
                 "model": "mock", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for event in events:
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        response = {
            "id": "complete-response", "object": "chat.completion", "created": 1,
            "model": "mock", "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "complete-response",
                "tool_calls": [{"id": "tool-sync-1", "type": "function",
                                "function": {"name": "inspect", "arguments": arguments}}]},
                "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        }
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


@unittest.skipIf(litellm is None, "install pinned litellm==1.96.2 and opentelemetry-sdk to run runtime proof: " + str(_IMPORT_ERROR))
class LiteLLMRuntimeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if litellm.__spec__.origin is None:
            raise AssertionError("LiteLLM package origin unavailable")
        from importlib.metadata import version
        if version("litellm") != "1.96.2":
            raise AssertionError("runtime test requires exactly LiteLLM 1.96.2")
        cls.provider = ThreadingHTTPServer(("127.0.0.1", 0), MockProvider)
        cls.provider_thread = threading.Thread(target=cls.provider.serve_forever, daemon=True)
        cls.provider_thread.start()
        cls.exporter = InMemorySpanExporter()
        cls.tracer_provider = TracerProvider()
        cls.tracer_provider.add_span_processor(SimpleSpanProcessor(cls.exporter))
        trace.set_tracer_provider(cls.tracer_provider)
        cls.tracer = trace.get_tracer("vfo73-liteLLM-runtime-test")
        from litellm.integrations.prometheus import PrometheusLogger
        cls.prometheus = PrometheusLogger()

    @classmethod
    def tearDownClass(cls):
        cls.provider.shutdown()
        cls.provider.server_close()
        cls.tracer_provider.shutdown()

    def setUp(self):
        self.module = load_adapter()
        self.captures = []
        self.capture_lock = threading.Lock()
        env = {
            "LLM_PAYLOAD_CAPTURE_ENABLED": "true",
            "LLM_PAYLOAD_S3_ENDPOINT": "http://127.0.0.1:1",
            "LLM_PAYLOAD_S3_ACCESS_KEY_ID": "synthetic-test-key",
            "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY": "synthetic-test-secret",
            "LLM_PAYLOAD_RETRY_MAX_AGE_SECONDS": "5",
        }
        self.callback = self.module.LiteLLMPayloadCapture(self.module.CaptureConfig(env=env))
        def upload(payload_id, body):
            with self.capture_lock:
                self.captures.append((payload_id, json.loads(body)))
        self.callback.core.set_uploader(upload)
        self.old_callbacks = getattr(litellm, "callbacks", [])
        self.old_success = getattr(litellm, "success_callback", [])
        self.old_failure = getattr(litellm, "failure_callback", [])
        # Retain LiteLLM's real Prometheus logger beside the payload logger.
        self.prometheus = self.__class__.prometheus
        litellm.callbacks = [self.prometheus, self.callback]
        litellm.success_callback = [self.prometheus, self.callback]
        litellm.failure_callback = [self.prometheus, self.callback]
        with MockProvider.lock:
            MockProvider.requests.clear()

    def tearDown(self):
        self.callback.core.drain(5)
        litellm.callbacks = self.old_callbacks
        litellm.success_callback = self.old_success
        litellm.failure_callback = self.old_failure

    def _call_args(self, content, context=None):
        args = dict(
            model="openai/mock", api_base=f"http://127.0.0.1:{self.provider.server_port}/v1",
            api_key="synthetic-test-provider-key", messages=[{"role": "user", "content": content}],
            tools=[{"type": "function", "function": {"name": "inspect", "parameters": {"type": "object"}}}],
            num_retries=0,
        )
        if context is not None:
            args["metadata"] = {"traceparent": f"00-{context.trace_id:032x}-{context.span_id:016x}-01"}
        return args

    async def _wait_captures(self, count):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self.capture_lock:
                if len(self.captures) >= count:
                    return list(self.captures)
            await asyncio.sleep(0.02)
        self.fail(f"expected {count} payload callbacks, observed {len(self.captures)}")

    async def test_callback_preparation_stays_off_event_loop_under_stall_and_saturation(self):
        uploader_started = threading.Event()
        release_uploader = threading.Event()

        def stalled_uploader(payload_id, body):
            uploader_started.set()
            release_uploader.wait(3)

        self.callback.core.set_uploader(stalled_uploader)
        large_message = "x" * (6 * 1024 * 1024)
        kwargs = {"model": "openai/mock", "messages": [{"role": "user", "content": large_message}],
                  "stream": False, "litellm_call_id": "bounded-large-request"}
        response = {"choices": [{"message": {"content": "ok"}}]}
        with self.tracer.start_as_current_span("saturation-request"):
            elapsed = []
            for _ in range(8):
                started = time.monotonic()
                await self.callback.async_log_success_event(kwargs, response, 0, 0)
                elapsed.append(time.monotonic() - started)
                # Explicitly yield to prove the callback returned control.
                await asyncio.sleep(0)
        self.assertLess(max(elapsed), 0.05)
        self.assertGreater(self.callback.core.counters["dropped_prepare_busy"], 0)
        self.assertTrue(await asyncio.to_thread(uploader_started.wait, 2))
        release_uploader.set()
        await asyncio.sleep(0.1)
        self.callback.core.drain(5)

    async def test_real_sync_async_stream_failure_and_exported_correlation(self):
        expected = 0

        # Sync LiteLLM completion inside a W3C-capable OTel request context.
        with self.tracer.start_as_current_span("sync-request") as span:
            sync_context = span.get_span_context()
            await asyncio.to_thread(litellm.completion, **self._call_args("sync ordinary prompt", sync_context))
            await self._wait_captures(1)
            self.assertIn("llm.payload.ref", span.attributes)
        expected += 1

        # Async completion exercises LiteLLM's async callback kwargs.
        with self.tracer.start_as_current_span("async-request") as span:
            async_context = span.get_span_context()
            await litellm.acompletion(**self._call_args("async ordinary prompt", async_context))
            await self._wait_captures(2)
            self.assertIn("llm.payload.ref", span.attributes)
        expected += 1

        # The success callback must receive LiteLLM's assembled stream response
        # once, including final content and assembled JSON tool arguments.
        with self.tracer.start_as_current_span("stream-request") as span:
            stream_context = span.get_span_context()
            stream = await litellm.acompletion(**self._call_args("stream ordinary prompt", stream_context), stream=True)
            seen = []
            async for chunk in stream:
                seen.append(chunk)
            self.assertTrue(seen)
            await self._wait_captures(3)
        expected += 1

        with self.tracer.start_as_current_span("failure-request") as span:
            failure_context = span.get_span_context()
            with self.assertRaises(Exception):
                await asyncio.to_thread(litellm.completion, **self._call_args("trigger_failure", failure_context))
            await self._wait_captures(4)
        expected += 1

        # LiteLLM's async/sync logging callbacks may run after their ambient
        # OTel context has ended. The minimal fallback span stays searchable by
        # LiteLLM's own per-request trace id and still carries ref/status.
        await asyncio.to_thread(litellm.completion, **self._call_args("unparented ordinary prompt"))
        await self._wait_captures(5)
        expected += 1

        captures = await self._wait_captures(expected)
        self.assertEqual(len(captures), expected, "one and only one capture per LiteLLM request")
        exported = {span.name: span for span in self.exporter.get_finished_spans()}
        cases = [
            ("sync-request", sync_context), ("async-request", async_context),
            ("stream-request", stream_context), ("failure-request", failure_context),
            ("unparented", None),
        ]
        all_spans = self.exporter.get_finished_spans()
        for (name, context), (_, payload) in zip(cases, captures):
            self.assertTrue(payload["correlation"]["litellm_trace_id"])
            if context is not None:
                self.assertEqual(payload["correlation"]["trace_id"], f"{context.trace_id:032x}")
                self.assertEqual(payload["correlation"]["span_id"], f"{context.span_id:016x}")
                correlated = exported[name]
            else:
                self.assertRegex(payload["correlation"]["trace_id"], r"^[0-9a-f]{32}$")
                self.assertRegex(payload["correlation"]["span_id"], r"^[0-9a-f]{16}$")
                correlated = next(s for s in all_spans
                                  if s.attributes.get("llm.payload.ref") == payload["payload_id"])
                self.assertEqual(correlated.name, "llm.payload.capture")
                self.assertEqual(correlated.attributes["litellm.trace_id"], payload["correlation"]["litellm_trace_id"])
            self.assertEqual(correlated.attributes["llm.payload.ref"], payload["payload_id"])
            self.assertIn(correlated.attributes["llm.payload.status"], {"pending", "available"})
            self.assertNotIn("content", correlated.attributes)
            self.assertNotIn("ordinary prompt", json.dumps(dict(correlated.attributes)))

        by_content = {payload["request"]["messages"][0]["content"]: payload for _, payload in captures}
        self.assertEqual(by_content["sync ordinary prompt"]["response"]["choices"][0]["message"]["content"], "complete-response")
        self.assertEqual(by_content["async ordinary prompt"]["response"]["choices"][0]["message"]["content"], "complete-response")
        stream_payload = by_content["stream ordinary prompt"]
        stream_message = stream_payload["response"]["choices"][0]["message"]
        self.assertIn("streamed-complete", stream_message["content"])
        self.assertEqual(stream_message["tool_calls"][0]["id"], "tool-stream-1")
        arguments = stream_message["tool_calls"][0]["function"]["arguments"]
        self.assertIn("preserve-this-argument", arguments)
        self.assertIn(self.module.REDACTED, arguments)
        self.assertEqual(by_content["unparented ordinary prompt"]["status"], "success")
        failed = by_content["trigger_failure"]
        self.assertEqual(failed["status"], "failure")
        self.assertIn("type", failed["error"])
        self.assertNotIn("message", failed["error"])
        self.assertNotIn("synthetic provider failure", json.dumps(failed))

    async def test_capture_counters_survive_multiple_cores_and_reach_metrics_asgi(self):
        from prometheus_client import REGISTRY, make_asgi_app
        metric = 'litellm_payload_capture_failed_total'
        before = REGISTRY.get_sample_value(metric) or 0
        another = self.module.CaptureCore(self.callback.core.config)
        self.callback.core._count('failed')
        another._count('failed')
        messages = []

        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        async def send(message):
            messages.append(message)

        # This is the same ASGI exporter used by pinned LiteLLM /metrics.
        await make_asgi_app()({'type': 'http', 'method': 'GET', 'path': '/metrics',
                              'query_string': b'', 'headers': []}, receive, send)
        body = b''.join(m.get('body', b'') for m in messages).decode()
        exported = next(float(line.split()[1]) for line in body.splitlines()
                        if line.startswith(metric + ' '))
        self.assertEqual(exported, before + 2)

    async def test_shutdown_waits_for_admitted_native_preparation(self):
        entered = threading.Event()
        release = threading.Event()
        original = self.callback._capture

        def delayed(*args):
            entered.set()
            release.wait(2)
            original(*args)

        self.callback._capture = delayed
        await self.callback.async_log_success_event(
            {'model': 'mock', 'messages': [], 'litellm_call_id': 'shutdown-fixture'},
            {'choices': []}, 0, 0)
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        drain = asyncio.create_task(asyncio.to_thread(self.callback.core.drain, 3))
        await asyncio.sleep(0.05)
        self.assertFalse(drain.done())
        release.set()
        await drain
        self.assertEqual(len(self.captures), 1)

    async def test_disabled_native_callback_has_no_payload_reference(self):
        disabled = self.module.LiteLLMPayloadCapture(self.module.CaptureConfig(env={}))
        with self.tracer.start_as_current_span('disabled-capture') as span:
            await disabled.async_log_success_event({'messages': []}, {'choices': []}, 0, 0)
            self.assertNotIn('llm.payload.ref', span.attributes)
        self.assertEqual(sum(disabled.core.counters.values()), 0)


if __name__ == "__main__":
    unittest.main()
