"""Integration tests for the staged lab-telemetry Hermes plugin.

These drive the REAL hermes-agent hook/middleware dispatch (``hermes_cli``
from the pinned archived source at 17c691fd7b95c605639c41a37aeb86be576ac7a5)
with the exact keyword payloads the pinned call sites emit
(``agent/turn_api_request.py``, ``agent/turn_response_intake.py``,
``agent/api_request_hooks.py``, ``model_tools.py::_emit_post_tool_call_hook``).

Setup (no network, no live agent):

    python3 -m pip install --target /tmp/vfo74-test \
      'opentelemetry-sdk>=1.32,<2' 'opentelemetry-exporter-otlp-proto-grpc>=1.32,<2' \
      'prometheus-client>=0.21,<1' ruamel.yaml
    LAB_HERMES_SOURCE=/path/to/hermes-agent-17c691f \
    LLM_PAYLOAD_ADAPTER_PATH=/path/to/llm_payload_capture.py \
    PYTHONPATH=/tmp/vfo74-test python3 -m unittest discover \
      -s k8s/apps/workloads/app-instrumentation/tests -p 'test_hermes_plugin.py' -v
"""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN_DIR = COMPONENT / "staged" / "hermes-lab-telemetry"
HERMES_SOURCE = os.environ.get("LAB_HERMES_SOURCE", "")
ADAPTER_PATH = os.environ.get("LLM_PAYLOAD_ADAPTER_PATH", "")

_HAS_DEPS = True
try:
    from opentelemetry import trace
except ImportError:
    _HAS_DEPS = False


def _load(name: str, path: pathlib.Path | str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FakeCtx:
    """Registers into the real PluginManager registries, like ctx does."""

    def __init__(self, manager):
        self.manager = manager

    def register_hook(self, name, callback):
        self.manager._hooks.setdefault(name, []).append(callback)

    def register_middleware(self, kind, callback):
        self.manager._middleware.setdefault(kind, []).append(callback)


@unittest.skipUnless(_HAS_DEPS and HERMES_SOURCE and ADAPTER_PATH,
                     "set LAB_HERMES_SOURCE and LLM_PAYLOAD_ADAPTER_PATH (see module docstring)")
class HermesPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("HERMES_HOME", tempfile.mkdtemp(prefix="hermes-home-"))
        os.environ.setdefault("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://127.0.0.1:1/v1/traces")
        if HERMES_SOURCE not in sys.path:
            sys.path.insert(0, HERMES_SOURCE)
        # Real module identity: hermes_cli.middleware imports hermes_cli.plugins.
        import hermes_cli.middleware
        import hermes_cli.plugins
        cls.plugins = hermes_cli.plugins
        cls.middleware = hermes_cli.middleware
        cls.telemetry = _load("app_telemetry", COMPONENT / "app_telemetry.py")
        import _shared
        cls.exporter = _shared.EXPORTER

    def setUp(self):
        self.captures = []
        self.capture_lock = threading.Lock()
        os.environ.update({
            "LAB_OTEL_ENABLED": "true",
            "LAB_APP_TELEMETRY_PATH": str(COMPONENT / "app_telemetry.py"),
            "LLM_PAYLOAD_ADAPTER_PATH": ADAPTER_PATH,
            "LLM_PAYLOAD_CAPTURE_ENABLED": "true",
            "LLM_PAYLOAD_S3_ENDPOINT": "http://127.0.0.1:1",
            "LLM_PAYLOAD_S3_ACCESS_KEY_ID": "synthetic",
            "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY": "synthetic",
            "LLM_PAYLOAD_RETRY_MAX_AGE_SECONDS": "5",
            "LAB_OTEL_SERVICE_NAME": "hermes-agent",
            "LAB_OTEL_SERVICE_VERSION": "17c691f",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://127.0.0.1:1/v1/traces",
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        })
        self.plugin = _load("lab_telemetry_plugin", PLUGIN_DIR / "__init__.py")
        manager = self.plugins.get_plugin_manager()
        manager._hooks.clear()
        manager._middleware.clear()
        self.plugin.register(_FakeCtx(manager))
        hub = self.plugin._hub
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        hub.telemetry.current_handle().provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        hub.core.set_uploader(self._fake_upload)
        self.hub = hub
        self.exporter.clear()

    def tearDown(self):
        self.hub.shutdown()
        self.hub.core.drain(5)

    def _fake_upload(self, payload_id, body):
        with self.capture_lock:
            self.captures.append((payload_id, json.loads(body)))

    def _spans(self):
        return {span.name: span for span in self.exporter.get_finished_spans()}

    def _fire(self, hook, **kwargs):
        return self.plugins.invoke_hook(hook, **kwargs)

    def _request_middleware(self, api_request_id, turn_id="turn-1", session_id="s1"):
        api_kwargs = {"model": "mock", "messages": [{"role": "user", "content": "ordinary prompt"}],
                      "extra_headers": {"x-initiator": "user"}}
        return self.middleware.apply_llm_request_middleware(
            api_kwargs, task_id="task-1", turn_id=turn_id, api_request_id=api_request_id,
            session_id=session_id, platform="cli", model="mock", provider="openai",
            base_url="http://127.0.0.1:1/v1", api_mode="chat_completions", api_call_count=1)

    def test_connected_turn_llm_tool_trace_and_w3c_injection(self):
        result = self._request_middleware("req-1")
        request = result.payload
        traceparent = request["extra_headers"]["traceparent"]
        self.assertEqual(request["extra_headers"]["x-initiator"], "user",
                         "existing headers preserved")
        # Pinned Hermes calls post_api_request while normalizing the provider
        # response, before the model's requested tools execute.
        self._fire("post_api_request", api_request_id="req-1", api_duration=1.5,
                   started_at=time.time() - 1.5, first_chunk_at=time.time() - 1.2,
                   finish_reason="tool_calls", response_model="mock-1",
                   usage={"prompt_tokens": 10, "completion_tokens": 3})
        self._fire("post_tool_call", tool_name="terminal",
                   args={"cmd": "ls"}, result={"output": "file"}, tool_call_id="call-1",
                   api_request_id="req-1", turn_id="turn-1", session_id="s1",
                   duration_ms=42, status="ok", error_type=None)
        self._fire("on_session_end", session_id="s1")
        spans = self._spans()
        turn, llm, tool = spans["hermes.turn"], spans["llm.call"], spans["tool.execute terminal"]
        self.assertEqual(llm.parent.span_id, turn.context.span_id)
        self.assertEqual(tool.parent.span_id, llm.context.span_id)
        self.assertEqual({turn.context.trace_id, llm.context.trace_id, tool.context.trace_id},
                         {turn.context.trace_id}, "one connected trace")
        _, injected_trace, injected_span, _ = traceparent.split("-")
        self.assertEqual(injected_trace, format(llm.context.trace_id, "032x"))
        self.assertEqual(injected_span, format(llm.context.span_id, "016x"))
        self.assertEqual(tool.attributes["tool.status"], "ok")
        self.assertEqual(llm.attributes["gen_ai.usage.input_tokens"], 10)
        self.assertIn("llm.api.ttfb_seconds", llm.attributes)
        self.assertLess(llm.attributes["llm.api.ttfb_seconds"], 1.0)
        self.assertNotIn("ordinary prompt", json.dumps(dict(llm.attributes)))
        from prometheus_client.openmetrics.exposition import generate_latest
        from prometheus_client import REGISTRY
        metrics = generate_latest(REGISTRY).decode()
        self.assertIn('hermes_agent_http_requests_total{method="POST",route="llm",status="200"}', metrics)
        self.assertIn('trace_id="' + format(llm.context.trace_id, "032x") + '"', metrics)

    def test_tool_payload_schema_redaction_and_correlation(self):
        self._request_middleware("req-2")
        self._fire("post_tool_call", tool_name="http_get",
                   args={"url": "https://example.test", "api_key": "sk-fakefakefake123456"},
                   result={"body": "ok", "authorization": "Bearer fakefakefake"},
                   tool_call_id="call-2", api_request_id="req-2", turn_id="turn-1",
                   session_id="s1", duration_ms=5, status="ok", error_type=None)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not self.captures:
            time.sleep(0.02)
        self.assertEqual(len(self.captures), 1)
        payload_id, payload = self.captures[0]
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["payload_id"], payload_id)
        self.assertEqual(payload["correlation"]["tool_call_ids"], ["call-2"])
        self.assertEqual(payload["request"]["tool"], "http_get")
        self.assertEqual(payload["request"]["arguments"]["api_key"], "[REDACTED]")
        self.assertEqual(payload["response"]["result"]["authorization"], "[REDACTED]")
        self.assertEqual(payload["response"]["result"]["body"], "ok",
                         "ordinary content preserved")
        self.assertEqual(payload["status"], "success")
        self._fire("on_session_end", session_id="s1")
        tool = self._spans()["tool.execute http_get"]
        self.assertEqual(tool.attributes["llm.payload.ref"], payload_id)
        self.assertIn(tool.attributes["llm.payload.status"], {"pending", "available"})
        self.assertNotIn("sk-fakefakefake123456", json.dumps(dict(tool.attributes)))
        self.assertNotIn("example.test", json.dumps(dict(tool.attributes)))

    def test_error_and_cancellation_status_preserved_without_message(self):
        self._request_middleware("req-3")
        self._fire("post_tool_call", tool_name="terminal", args={}, result=None,
                   tool_call_id="call-3", api_request_id="req-3", turn_id="turn-1",
                   session_id="s1", duration_ms=1, status="error",
                   error_type="CancelledError")
        self._fire("api_request_error", api_request_id="req-3", status_code=503,
                   retryable=True,
                   error={"type": "APIConnectionError",
                          "message": "Authorization: sk-leaksecretleaksecret body dump"})
        self._fire("on_session_end", session_id="s1")
        spans = self._spans()
        tool = spans["tool.execute terminal"]
        self.assertEqual(tool.attributes["tool.status"], "error")
        self.assertEqual(tool.attributes["error.type"], "CancelledError")
        llm = spans["llm.call"]
        self.assertEqual(llm.attributes["error.type"], "APIConnectionError")
        self.assertEqual(llm.attributes["http.response.status_code"], 503)
        self.assertNotIn("sk-leaksecretleaksecret", json.dumps(
            [dict(s.attributes) for s in self.exporter.get_finished_spans()]))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not self.captures:
            time.sleep(0.02)
        payload = self.captures[0][1]
        self.assertEqual(payload["status"], "failure")
        self.assertEqual(payload["error"], {"type": "CancelledError"})

    def test_telemetry_failure_cannot_break_tool_delivery(self):
        self._request_middleware("req-4")
        self.hub.telemetry = None  # force every internal path to raise
        results = self._fire("post_tool_call", tool_name="terminal", args={"x": 1},
                             result={"ok": True}, tool_call_id="call-4",
                             api_request_id="req-4", turn_id="turn-1", session_id="s1",
                             duration_ms=1, status="ok", error_type=None)
        mw = self.middleware.apply_llm_request_middleware(
            {"model": "mock", "messages": []}, task_id="t", turn_id="turn-1",
            api_request_id="req-5", session_id="s1", model="mock", provider="openai",
            base_url="http://x", api_mode="chat_completions", api_call_count=1)
        self.assertEqual(mw.payload["model"], "mock", "request passes through untouched")
        self.assertEqual(results, [], "no block directives from an observer failure")

    def test_registries_are_bounded(self):
        for index in range(self.plugin._MAX_LLM_SPANS + 10):
            self._request_middleware(f"req-{index}")
        self.assertLessEqual(len(self.hub.llm_spans), self.plugin._MAX_LLM_SPANS)
        for index in range(self.plugin._MAX_TURNS + 5):
            self._request_middleware(f"r-{index}", turn_id=f"turn-{index}",
                                     session_id=f"s-{index}")
        self.assertLessEqual(len(self.hub.turns), self.plugin._MAX_TURNS)
        for index in range(self.plugin._MAX_TURNS + 5):
            self._fire("on_session_end", session_id=f"s-{index}")

    def test_disabled_without_opt_in(self):
        manager = self.plugins.get_plugin_manager()
        manager._hooks.clear()
        manager._middleware.clear()
        saved = os.environ.pop("LAB_OTEL_ENABLED")
        try:
            fresh = _load("lab_telemetry_disabled", PLUGIN_DIR / "__init__.py")
            fresh.register(_FakeCtx(manager))
            self.assertEqual(manager._hooks, {})
            self.assertEqual(manager._middleware, {})
        finally:
            os.environ["LAB_OTEL_ENABLED"] = saved

    def test_post_tool_call_returns_fast_under_stalled_uploader(self):
        release = threading.Event()
        started = threading.Event()

        def stalled(payload_id, body):
            started.set()
            release.wait(5)

        self.hub.core.set_uploader(stalled)
        self._request_middleware("req-slow")
        elapsed = []
        for index in range(6):
            began = time.monotonic()
            self._fire("post_tool_call", tool_name="terminal", args={"i": index},
                       result="x" * 100000, tool_call_id=f"c-{index}",
                       api_request_id="req-slow", turn_id="turn-1", session_id="s1",
                       duration_ms=1, status="ok", error_type=None)
            elapsed.append(time.monotonic() - began)
        self.assertLess(max(elapsed), 0.2, "hook callbacks must not block on upload I/O")
        release.set()


if __name__ == "__main__":
    unittest.main()
