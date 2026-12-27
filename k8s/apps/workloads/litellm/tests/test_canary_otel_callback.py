"""VFO-15 canary OTel callback contract tests (pinned image runtime).

Runs the actual ``litellm_canary_otel`` module against litellm 1.96.2 with
the production image's OTel pins (opentelemetry-api/sdk/exporter 1.28.0,
semantic-conventions 0.49b0 - the litellm ``proxy-runtime`` extra pins), a
loopback mock OpenAI provider and a loopback OTLP/HTTP receiver. No provider
credentials, no cluster, no live telemetry.

Proves:

- the traced parent follows the real incoming ``traceparent`` AND
  ``tracestate`` at both native extraction points (SERVER-span creation and
  the child-span header fallback), including case-insensitive headers and
  fail-safe roots for malformed/absent context;
- the normal, error and negative-content paths export through OTLP/HTTP
  protobuf to the exact ``/v1/traces`` path with bounded attributes;
- no body, event or exception leakage on the wire (prompt markers, provider
  error text, exception events, error.message/error.stack_trace);
- per-request dynamic destination/credential overrides cannot redirect the
  fixed exporter;
- console/gRPC/missing-endpoint configurations are rejected at construction
  and an unavailable export destination never breaks inference.

    python3 -m venv /tmp/vfo15-test && \
      /tmp/vfo15-test/bin/pip install 'litellm==1.96.2' \
        'opentelemetry-api==1.28.0' 'opentelemetry-sdk==1.28.0' \
        'opentelemetry-exporter-otlp==1.28.0' \
        'opentelemetry-semantic-conventions==0.49b0'
    PYTHONPATH=/tmp/vfo15-test/lib/python3.12/site-packages \
      python3 -m unittest discover \
      -s k8s/apps/workloads/litellm/tests -p 'test_canary_otel_callback.py' -v
"""

import datetime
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
MODULE_PATH = COMPONENT / "canary" / "litellm_canary_otel.py"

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


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MockProvider(BaseHTTPRequestHandler):
    """Loopback OpenAI-compatible provider; 503 + leak marker on trigger."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length))
        trigger = any("trigger_failure" in str(message.get("content", ""))
                      for message in request.get("messages", []))
        if trigger:
            body = json.dumps({"error": {"message":
                  "provider failure Authorization: sk-leakleakleakleak123"}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        response = {
            "id": "c1", "object": "chat.completion", "created": 1, "model": "mock",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"},
                         "finish_reason": "stop"}],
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


class OtlpReceiver(BaseHTTPRequestHandler):
    """Loopback OTLP/HTTP receiver; records path/headers/body per request."""

    requests = []
    lock = threading.Lock()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        with OtlpReceiver.lock:
            OtlpReceiver.requests.append((self.path, dict(self.headers), body))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        return


def _attr_value(value):
    which = value.WhichOneof("value")
    return getattr(value, which) if which else None


def _decode_spans(bodies):
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
    spans = []
    resources = []
    for body in bodies:
        request = trace_service_pb2.ExportTraceServiceRequest()
        request.ParseFromString(body)
        for resource_spans in request.resource_spans:
            resources.append({item.key: _attr_value(item.value)
                              for item in resource_spans.resource.attributes})
            for scope_spans in resource_spans.scope_spans:
                spans.extend(scope_spans.spans)
    return resources, spans


def _span_attributes(span):
    return {item.key: _attr_value(item.value) for item in span.attributes}


def _sdk_attributes(span):
    return dict(getattr(span, "_attributes", {}))


def _trace_state_pairs(state):
    """W3C trace state as key -> value pairs across SDK/API forms.

    API 1.28.0 (the image pin) exposes a TraceState mapping whose iteration
    yields keys; newer/other forms expose "key=value" strings or key/value
    objects. Handle all three.
    """
    pairs = {}
    for entry in state:
        if isinstance(entry, str):
            if hasattr(state, "__contains__") and entry in state:
                pairs[entry] = state[entry]
            else:
                key, _, value = entry.partition("=")
                pairs[key] = value
        else:
            pairs[entry.key] = entry.value
    return pairs


@unittest.skipIf(litellm is None, "pinned runtime unavailable: " + _REASON)
class CanaryOtelCallbackContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provider = ThreadingHTTPServer(("127.0.0.1", 0), MockProvider)
        threading.Thread(target=cls.provider.serve_forever, daemon=True).start()
        cls.receiver = ThreadingHTTPServer(("127.0.0.1", 0), OtlpReceiver)
        threading.Thread(target=cls.receiver.serve_forever, daemon=True).start()

    def setUp(self):
        os.environ.update({
            "OTEL_SERVICE_NAME": "litellm-trace-canary",
            "OTEL_ENVIRONMENT_NAME": "homelab",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_ENDPOINT":
                f"http://127.0.0.1:{self.receiver.server_port}",
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "false",
            "LITELLM_OTEL_INTEGRATION_ENABLE_METRICS": "false",
            "LITELLM_OTEL_INTEGRATION_ENABLE_EVENTS": "false",
        })
        with OtlpReceiver.lock:
            OtlpReceiver.requests.clear()
        self.module = _load_module("litellm_canary_otel_contract", MODULE_PATH)
        self.callback = self._wire_instance()
        litellm.callbacks = [self.callback]
        litellm.success_callback = [self.callback]
        litellm.failure_callback = [self.callback]

    def tearDown(self):
        litellm.callbacks = []
        litellm.success_callback = []
        litellm.failure_callback = []
        try:
            self.callback._tracer_provider.shutdown()
        except Exception:
            pass

    def _wire_instance(self, endpoint=None, exporter="http/protobuf"):
        """A private-provider instance (skip_set_global) for this test."""
        config = self.module.OpenTelemetryConfig(
            exporter=exporter,
            endpoint=endpoint or f"http://127.0.0.1:{self.receiver.server_port}",
            service_name="litellm-trace-canary",
            deployment_environment="homelab",
            skip_set_global=True,
        )
        return self.module.CanaryOpenTelemetry(config=config)

    def _api(self):
        return dict(api_base=f"http://127.0.0.1:{self.provider.server_port}/v1",
                    api_key="synthetic-provider-key")

    def _flush(self):
        self.callback._tracer_provider.force_flush(timeout_millis=10000)

    def _wait_for_exports(self, count=1, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with OtlpReceiver.lock:
                if len(OtlpReceiver.requests) >= count:
                    break
            time.sleep(0.02)
        self._flush()

    def _bodies(self):
        with OtlpReceiver.lock:
            return [body for _, _, body in OtlpReceiver.requests]

    def _wire_paths(self):
        with OtlpReceiver.lock:
            return [path for path, _, _ in OtlpReceiver.requests]

    # --- parent following ---------------------------------------------------

    def test_server_span_follows_traceparent_and_tracestate(self):
        trace_id = secrets.token_bytes(16)
        span_id = secrets.token_bytes(8)
        headers = {
            "traceparent": "00-{}-{}-01".format(trace_id.hex(), span_id.hex()),
            "tracestate": "congo=t61rcWkgMzE,other=vendor2",
        }
        span = self.callback.create_litellm_proxy_request_started_span(
            start_time=datetime.datetime.now(datetime.timezone.utc), headers=headers)
        # The SERVER span's parent is the remote inbound context.
        parent = span.parent
        self.assertEqual(parent.trace_id, int.from_bytes(trace_id, "big"))
        self.assertEqual(parent.span_id, int.from_bytes(span_id, "big"))
        self.assertTrue(parent.is_remote)
        state = _trace_state_pairs(parent.trace_state)
        self.assertEqual(state.get("congo"), "t61rcWkgMzE")
        self.assertEqual(state.get("other"), "vendor2")
        # The new span continues the inbound trace.
        self.assertEqual(span.get_span_context().trace_id,
                         int.from_bytes(trace_id, "big"))
        span.end()

    def test_header_lookup_is_case_insensitive(self):
        span = self.callback.create_litellm_proxy_request_started_span(
            start_time=datetime.datetime.now(datetime.timezone.utc),
            headers={"TraceParent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
                     "TraceState": "congo=t61rcWkgMzE"})
        parent = span.parent
        self.assertTrue(parent.is_remote)
        self.assertEqual(format(parent.trace_id, "032x"),
                         "0af7651916cd43dd8448eb211c80319c")
        self.assertEqual(list(_trace_state_pairs(parent.trace_state)), ["congo"])
        span.end()

    def test_absent_or_malformed_context_starts_fresh_root(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        for headers in (None, {}, {"tracestate": "congo=t61rcWkgMzE"},
                        {"traceparent": "not-a-valid-traceparent"}):
            span = self.callback.create_litellm_proxy_request_started_span(
                start_time=now, headers=headers)
            context = span.get_span_context()
            self.assertTrue(context.is_valid)
            self.assertFalse(context.is_remote)
            span.end()

    def test_child_span_header_fallback_carries_tracestate(self):
        from opentelemetry import trace
        kwargs = {"litellm_params": {"proxy_server_request": {"headers": {
            "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            "tracestate": "congo=t61rcWkgMzE"}}}}
        context, parent = self.callback._get_span_context(kwargs)
        self.assertIsNone(parent)
        span_context = trace.get_current_span(context).get_span_context()
        self.assertTrue(span_context.is_remote)
        self.assertEqual(format(span_context.trace_id, "032x"),
                         "0af7651916cd43dd8448eb211c80319c")
        self.assertEqual(list(_trace_state_pairs(span_context.trace_state)), ["congo"])

    def test_child_span_prefers_explicit_proxy_parent_span(self):
        from opentelemetry import trace
        proxy_span = self.callback.create_litellm_proxy_request_started_span(
            start_time=datetime.datetime.now(datetime.timezone.utc), headers=None)
        kwargs = {"litellm_params": {
            "metadata": {"litellm_parent_otel_span": proxy_span},
            "proxy_server_request": {"headers": {
                "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"}}}}
        context, parent = self.callback._get_span_context(kwargs)
        self.assertIsNone(parent)
        span_context = trace.get_current_span(context).get_span_context()
        self.assertEqual(span_context.span_id, proxy_span.get_span_context().span_id)
        # The in-process anchor wins over the inbound header; it is local.
        self.assertFalse(span_context.is_remote)
        proxy_span.end()

    # --- normal / error / negative content paths ----------------------------

    def test_normal_path_exports_protobuf_to_exact_traces_path(self):
        prompt_marker = "PROMPT_MARKER_" + secrets.token_hex(8)
        response = litellm.completion(
            model="openai/mock",
            messages=[{"role": "user", "content": prompt_marker}],
            num_retries=0, **self._api())
        self.assertEqual(response.choices[0].message.content, "answer")
        self._wait_for_exports()
        paths = self._wire_paths()
        self.assertTrue(paths, "no OTLP export reached the receiver")
        self.assertEqual(set(paths), {"/v1/traces"})
        resources, spans = _decode_spans(self._bodies())
        self.assertTrue(spans)
        for resource in resources:
            self.assertEqual(resource.get("service.name"), "litellm-trace-canary")
            self.assertEqual(resource.get("deployment.environment"), "homelab")
            self.assertNotIn("host.name", resource)
        self.assertIn("litellm_request", {span.name for span in spans})
        wire = b"".join(self._bodies())
        self.assertNotIn(prompt_marker.encode(), wire)
        self.assertNotIn(b"answer", wire)

    def test_exporter_strips_arbitrary_span_names_attributes_and_status_text(self):
        from opentelemetry.trace import Status, StatusCode

        marker = "unexpected-" + secrets.token_hex(8)
        with self.callback.tracer.start_as_current_span(marker) as span:
            span.set_attribute("metadata.requester_metadata", marker)
            span.set_attribute("hidden_params", marker)
            span.add_event(marker, {"tool.arguments": marker})
            span.set_status(Status(StatusCode.ERROR, marker))
        self._flush()
        wire = b"".join(self._bodies())
        self.assertIn(b"litellm.operation", wire)
        self.assertNotIn(marker.encode(), wire)

    def test_error_path_exports_bounded_error_identity_only(self):
        from opentelemetry.trace import StatusCode
        with self.assertRaises(Exception):
            litellm.completion(
                model="openai/mock",
                messages=[{"role": "user", "content": "trigger_failure"}],
                num_retries=0, **self._api())
        self._wait_for_exports()
        self.assertTrue(self._wire_paths())
        _, spans = _decode_spans(self._bodies())
        self.assertTrue(spans)
        # OTLP wire status codes: 0 unset, 1 OK, 2 ERROR (the API StatusCode
        # enum is a plain Enum, so compare on .value).
        error_spans = [span for span in spans
                       if span.status.code == StatusCode.ERROR.value]
        self.assertTrue(error_spans, "no ERROR-status span on the failure path")
        for span in error_spans:
            attributes = _span_attributes(span)
            self.assertFalse(span.events, "exception events must not be exported")
            self.assertNotIn("error.message", attributes)
            self.assertNotIn("error.stack_trace", attributes)
            self.assertNotIn("exception", attributes)
            self.assertNotIn("error", attributes)
            if "error.type" in attributes:
                self.assertNotIn(" ", str(attributes["error.type"]))
        wire = b"".join(self._bodies())
        self.assertNotIn(b"sk-leakleakleakleak123", wire)
        self.assertNotIn(b"provider failure", wire)

    def test_negative_content_path_keeps_prompts_off_the_wire(self):
        marker = "NEGATIVE_MARKER_" + secrets.token_hex(8)
        litellm.completion(
            model="openai/mock",
            messages=[{"role": "user", "content": marker},
                      {"role": "assistant", "content": marker},
                      {"role": "user", "content": "plain follow-up"}],
            num_retries=0, **self._api())
        self._wait_for_exports()
        wire = b"".join(self._bodies())
        self.assertTrue(wire)
        self.assertNotIn(marker.encode(), wire)
        _, spans = _decode_spans(self._bodies())
        denied_pattern = self.module._DENIED_ATTRIBUTE_PATTERN
        for span in spans:
            self.assertFalse(span.events,
                             "gen_ai content events must not be exported")
            for item in span.attributes:
                # Bounded operational keys (e.g. metadata.prompt_management_
                # metadata) may remain; content-shaped keys may not.
                self.assertIsNone(
                    denied_pattern.search(item.key),
                    f"content-shaped attribute leaked: {item.key}")

    # --- capability pinning ---------------------------------------------------

    def test_dynamic_destination_and_credential_overrides_are_inert(self):
        dynamic = {"otel_endpoint": "http://13.7.7.7:4318/v1/traces",
                   "otel_headers": "x-api-key=dynamic-secret"}
        kwargs = {"standard_callback_dynamic_params": dynamic,
                  "litellm_params": {}}
        self.assertIsNone(self.callback.construct_dynamic_otel_headers(dynamic))
        self.assertIsNone(self.callback.construct_dynamic_otel_config(dynamic))
        tracer = self.callback.get_tracer_to_use_for_request(kwargs)
        self.assertIs(tracer, self.callback.tracer)

    def test_capture_mode_pinned_to_no_content(self):
        self.assertEqual(self.callback._resolve_capture_mode(), "NO_CONTENT")
        self.assertFalse(self.callback._capture_in_span())
        self.assertFalse(self.callback._capture_in_event())
        self.assertFalse(self.callback.config.enable_events)
        self.assertFalse(self.callback.config.enable_metrics)
        self.assertFalse(self.callback.config.ignore_context_propagation)

    def test_denied_attributes_are_dropped(self):
        from opentelemetry.sdk.trace import TracerProvider
        provider = TracerProvider()
        span = provider.get_tracer("test").start_span("deny-probe")
        denied = ("exception", "error", "error.message", "error.stack_trace",
                  "guardrail_response", "metadata.requester_custom_headers",
                  "gen_ai.input.messages", "gen_ai.prompt", "llm.completions",
                  "metadata.user_prompt", "request.body", "http.request.body")
        for key in denied:
            self.callback.safe_set_attribute(span=span, key=key, value="LEAK")
        self.callback.safe_set_attribute(span=span, key="error.type",
                                         value="RateLimitError")
        self.callback.safe_set_attribute(span=span, key="gen_ai.request.model",
                                         value="mock")
        recorded = _sdk_attributes(span)
        for key in denied:
            self.assertNotIn(key, recorded)
        self.assertEqual(recorded.get("error.type"), "RateLimitError")
        self.assertEqual(recorded.get("gen_ai.request.model"), "mock")
        span.end()

    def test_record_exception_stamps_only_bounded_fields(self):
        from opentelemetry.sdk.trace import TracerProvider
        provider = TracerProvider()
        span = provider.get_tracer("test").start_span("error-probe")
        kwargs = {"exception": RuntimeError("provider failure sk-secret-marker"),
                  "standard_logging_object": {"error_information": {
                      "error_code": "503",
                      "error_class": "ServiceUnavailableError",
                      "error_message": "provider failure sk-secret-marker",
                      "traceback": "Traceback... sk-secret-marker",
                      "llm_provider": "openai"}}}
        self.callback._record_exception_on_span(span=span, kwargs=kwargs)
        recorded = _sdk_attributes(span)
        self.assertEqual(recorded.get("error.code"), "503")
        self.assertEqual(recorded.get("http.response.status_code"), 503)
        self.assertEqual(recorded.get("error.type"), "ServiceUnavailableError")
        self.assertEqual(recorded.get("error.llm_provider"), "openai")
        self.assertNotIn("error.message", recorded)
        self.assertNotIn("error.stack_trace", recorded)
        self.assertFalse(getattr(span, "_events", ()),
                         "record_exception must not emit events")
        span.end()

    def test_unavailable_export_destination_never_breaks_inference(self):
        dead = self._wire_instance(endpoint="http://127.0.0.1:1")
        litellm.callbacks = [dead]
        litellm.success_callback = [dead]
        litellm.failure_callback = [dead]
        try:
            response = litellm.completion(
                model="openai/mock",
                messages=[{"role": "user", "content": "offline gateway"}],
                num_retries=0, **self._api())
            self.assertEqual(response.choices[0].message.content, "answer")
        finally:
            try:
                dead._tracer_provider.shutdown()
            except Exception:
                pass

    def test_console_grpc_and_missing_endpoint_are_rejected(self):
        # SDK 1.28.0 exposes the in-memory exporter from its submodule.
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )
        bad_configs = [
            dict(exporter="console", endpoint=None),
            dict(exporter="otlp_grpc", endpoint="http://127.0.0.1:4317"),
            dict(exporter="grpc", endpoint="http://127.0.0.1:4317"),
            dict(exporter="http/protobuf", endpoint=None),
            dict(exporter="http/protobuf", endpoint="ftp://127.0.0.1:4318"),
        ]
        for fields in bad_configs:
            with self.subTest(**fields):
                config = self.module.OpenTelemetryConfig(skip_set_global=True, **fields)
                with self.assertRaises(RuntimeError):
                    self.module.CanaryOpenTelemetry(config=config)
        # An injected exporter instance remains a supported test hook.
        config = self.module.OpenTelemetryConfig(
            exporter=InMemorySpanExporter(), skip_set_global=True)
        instance = self.module.CanaryOpenTelemetry(config=config)
        self.assertTrue(hasattr(instance.config.exporter, "export"))


if __name__ == "__main__":
    unittest.main()