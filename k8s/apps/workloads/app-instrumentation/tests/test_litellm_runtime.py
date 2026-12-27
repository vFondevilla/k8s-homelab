"""Pinned LiteLLM 1.96.2 runtime proof of the VFO-74 contract.

Runs the actual pinned SDK callbacks (VFO-73 payload adapter) plus the
tool-execution contract against a loopback mock provider: connected
application -> LLM -> tool spans, streaming, retries, cancellation and
provider errors. No provider credentials or live services.

    python3 -m pip install --target /tmp/vfo74-test \
      'litellm==1.96.2' 'opentelemetry-sdk>=1.32,<2' 'prometheus-client>=0.21,<1'
    LLM_PAYLOAD_ADAPTER_PATH=/path/to/llm_payload_capture.py \
    PYTHONPATH=/tmp/vfo74-test python3 -m unittest discover \
      -s k8s/apps/workloads/app-instrumentation/tests -p 'test_litellm_runtime.py' -v
"""

import asyncio
import importlib.util
import json
import os
import pathlib
import secrets
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
if str(COMPONENT) not in sys.path:
    sys.path.insert(0, str(COMPONENT))
if str(COMPONENT / "tests") not in sys.path:
    sys.path.insert(0, str(COMPONENT / "tests"))
ADAPTER_PATH = os.environ.get("LLM_PAYLOAD_ADAPTER_PATH", "")

# Only the isolated upgrade runner overrides the deployed runtime pin.
EXPECTED_VERSION = os.environ.get("LITELLM_REHEARSAL_VERSION", "1.96.2")

try:
    import litellm
    from importlib.metadata import version as _version
    if _version("litellm") != EXPECTED_VERSION:
        litellm = None
        _REASON = f"requires exactly litellm=={EXPECTED_VERSION}"
    else:
        _REASON = ""
except ImportError:
    litellm = None
    _REASON = f"install litellm=={EXPECTED_VERSION}"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MockProvider(BaseHTTPRequestHandler):
    requests = []
    lock = threading.Lock()
    fail_once = False

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length))
        with self.lock:
            self.requests.append(request)
            trigger_failure = any(m.get("content") == "trigger_failure"
                                  for m in request.get("messages", []))
            should_fail_once = MockProvider.fail_once
            if should_fail_once:
                MockProvider.fail_once = False
        if trigger_failure or should_fail_once:
            body = json.dumps({"error": {"message":
                  "provider failure Authorization: sk-leakleakleakleak123"}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        tool_secret = secrets.token_urlsafe(24)
        arguments = json.dumps({"note": "ordinary-argument", "api_key": tool_secret})
        if request.get("stream"):
            events = [
                {"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "mock",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "streamed-"},
                              "finish_reason": None}]},
                {"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "mock",
                 "choices": [{"index": 0, "delta": {"content": "-done", "tool_calls": [
                     {"index": 0, "id": "call-stream-1", "type": "function", "function": {
                         "name": "inspect", "arguments": arguments}}]},
                     "finish_reason": None}]},
                {"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "mock",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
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
            "id": "c1", "object": "chat.completion", "created": 1, "model": "mock",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer",
                "tool_calls": [{"id": "call-sync-1", "type": "function", "function": {
                    "name": "inspect", "arguments": arguments}}]},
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


@unittest.skipIf(litellm is None, "pinned runtime unavailable: " + _REASON)
@unittest.skipUnless(ADAPTER_PATH, "set LLM_PAYLOAD_ADAPTER_PATH")
class LiteLLMRuntimeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provider = ThreadingHTTPServer(("127.0.0.1", 0), MockProvider)
        threading.Thread(target=cls.provider.serve_forever, daemon=True).start()
        import _shared
        cls.exporter = _shared.EXPORTER

    def setUp(self):
        os.environ.update({
            "LAB_OTEL_ENABLED": "true",
            "LLM_PAYLOAD_CAPTURE_ENABLED": "true",
            "LLM_PAYLOAD_S3_ENDPOINT": "http://127.0.0.1:1",
            "LLM_PAYLOAD_S3_ACCESS_KEY_ID": "synthetic",
            "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY": "synthetic",
            "LLM_PAYLOAD_RETRY_MAX_AGE_SECONDS": "5",
        })
        self.telemetry = _load("app_telemetry_runtime", COMPONENT / "app_telemetry.py")
        handle = self.telemetry.configure("harness-app", "0.0-test")
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        self.local_exporter = InMemorySpanExporter()
        handle.provider.add_span_processor(SimpleSpanProcessor(self.local_exporter))
        self.adapter = _load("llm_payload_capture_runtime", ADAPTER_PATH)
        self.callback = self.adapter.LiteLLMPayloadCapture(
            self.adapter.CaptureConfig(env=dict(os.environ)))
        self.captures = []
        self.lock = threading.Lock()

        def fake_upload(payload_id, body):
            with self.lock:
                self.captures.append((payload_id, json.loads(body)))

        self.callback.core.set_uploader(fake_upload)
        self.capture = self.telemetry.ToolCapture(env=dict(os.environ))
        self.capture.core.set_uploader(fake_upload)
        self.telemetry._tool_capture = self.capture
        litellm.callbacks = [self.callback]
        litellm.success_callback = [self.callback]
        litellm.failure_callback = [self.callback]
        self.exporter.clear()
        with MockProvider.lock:
            MockProvider.requests.clear()
            MockProvider.fail_once = False

    def tearDown(self):
        self.telemetry.current_handle().shutdown()
        self.callback.core.drain(5)
        self.capture.core.drain(5)
        litellm.callbacks = []
        litellm.success_callback = []
        litellm.failure_callback = []

    def _api(self):
        return dict(api_base=f"http://127.0.0.1:{self.provider.server_port}/v1",
                    api_key="synthetic-provider-key")

    def _tools(self):
        return [{"type": "function", "function": {"name": "inspect",
                "parameters": {"type": "object", "properties": {"note": {"type": "string"}}}}}]

    def _handlers(self):
        def inspect(note=None, **_extra):
            return {"echo": note, "token": "tool-result-ordinary"}
        return {"inspect": inspect}

    def _wait_captures(self, count, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.captures) >= count:
                    return
            time.sleep(0.02)
        self.fail(f"expected {count} captures, got {len(self.captures)}")

    def _finished(self):
        return self.exporter.get_finished_spans() + self.local_exporter.get_finished_spans()

    def _spans(self):
        return {s.name: s for s in self._finished()}

    def test_sync_turn_connected_trace_with_tool_payloads(self):
        import canary_harness
        outcome = canary_harness.run_agent_turn(
            self.telemetry, litellm, prompt="ordinary prompt", stream=False,
            tools=self._tools(), tool_handlers=self._handlers(), **self._api())
        self.assertIsNone(outcome["error"])
        self.assertEqual(outcome["content"], "answer")
        self._wait_captures(2)  # one LLM payload + one tool payload
        turn = self._spans()["agent.turn"]
        llm = self._spans()["llm.call"]
        tool = self._spans()["tool.execute inspect"]
        self.assertEqual(llm.parent.span_id, turn.context.span_id)
        self.assertEqual(tool.parent.span_id, llm.context.span_id)
        self.assertEqual({turn.context.trace_id, llm.context.trace_id, tool.context.trace_id},
                         {turn.context.trace_id})
        # The pinned LiteLLM logging callback runs off the caller thread, so
        # the VFO-73 adapter records the reference on its documented fallback
        # span parented to the llm.call span (metadata traceparent contract).
        capture_span = next(s for s in self._finished()
                            if s.name == "llm.payload.capture")
        self.assertEqual(capture_span.parent.span_id, llm.context.span_id)
        self.assertIn("llm.payload.ref", capture_span.attributes)
        self.assertIn("llm.payload.ref", tool.attributes)  # set by the shared CaptureCore
        payloads = [p for _, p in self.captures]
        tool_payload = next(p for p in payloads if p["request"].get("tool") == "inspect")
        self.assertEqual(tool_payload["request"]["arguments"]["api_key"], "[REDACTED]")
        self.assertEqual(tool_payload["request"]["arguments"]["note"], "ordinary-argument")
        self.assertEqual(tool_payload["correlation"]["trace_id"],
                         format(turn.context.trace_id, "032x"))
        self.assertEqual(tool_payload["correlation"]["tool_call_ids"], ["call-sync-1"])
        llm_payload = next(p for p in payloads if "messages" in p["request"])
        self.assertEqual(llm_payload["correlation"]["span_id"],
                         format(llm.context.span_id, "016x"))
        dumped = json.dumps([dict(s.attributes) for s in self._finished()])
        self.assertNotIn("ordinary prompt", dumped)
        self.assertNotIn("tool-result-ordinary", dumped)

    def test_streaming_turn_assembles_and_executes_tool(self):
        import canary_harness
        outcome = canary_harness.run_agent_turn(
            self.telemetry, litellm, prompt="stream prompt", stream=True,
            tools=self._tools(), tool_handlers=self._handlers(), **self._api())
        self.assertIsNone(outcome["error"])
        self.assertEqual(outcome["content"], "streamed--done")
        self._wait_captures(2)
        spans = self._spans()
        self.assertEqual(spans["tool.execute inspect"].parent.span_id,
                         spans["llm.call"].context.span_id)
        payloads = [p for _, p in self.captures]
        stream_llm = next(p for p in payloads if p["request"].get("stream"))
        self.assertIn("streamed--done",
                      stream_llm["response"]["choices"][0]["message"]["content"])

    def test_retry_succeeds_and_trace_stays_connected(self):
        import canary_harness
        with MockProvider.lock:
            MockProvider.fail_once = True
        outcome = canary_harness.run_agent_turn(
            self.telemetry, litellm, prompt="retry prompt", stream=False, num_retries=1,
            tools=self._tools(), tool_handlers=self._handlers(), **self._api())
        self.assertIsNone(outcome["error"], "one provider failure must be retried by the SDK")
        self.assertEqual(outcome["content"], "answer")
        spans = self._spans()
        self.assertEqual(spans["tool.execute inspect"].parent.span_id,
                         spans["llm.call"].context.span_id)

    def test_provider_error_marks_span_without_leaking_message(self):
        import canary_harness
        outcome = canary_harness.run_agent_turn(
            self.telemetry, litellm, prompt="trigger_failure", stream=False,
            tools=self._tools(), tool_handlers=self._handlers(), **self._api())
        self.assertIsNotNone(outcome["error"])
        self._wait_captures(1)
        failure = next(p for _, p in self.captures if p["status"] == "failure")
        self.assertNotIn("message", failure["error"])
        dumped = json.dumps([dict(s.attributes) for s in self._finished()])
        self.assertNotIn("sk-leakleakleakleak123", dumped)
        self.assertNotIn("sk-leakleakleakleak123", json.dumps(self.captures))

    def test_cancellation_inside_tool_execution_records_and_propagates(self):
        async def scenario():
            async def work():
                with self.telemetry.tool_execution("slow-tool", {"i": 1}) as execution:
                    await asyncio.sleep(5)
                    execution.set_result("never")

            task = asyncio.create_task(work())
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        tool = self._spans()["tool.execute slow-tool"]
        self.assertEqual(tool.attributes["tool.status"], "cancelled")
        self.assertEqual(tool.attributes["error.type"], "CancelledError")
        self._wait_captures(1)
        payload = self.captures[0][1]
        self.assertEqual(payload["status"], "failure")
        self.assertEqual(payload["error"], {"type": "CancelledError"})


if __name__ == "__main__":
    unittest.main()
