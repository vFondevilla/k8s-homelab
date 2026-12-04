"""Contract tests for the reusable app_telemetry library (VFO-74).

    PYTHONPATH=/tmp/vfo74-test python3 -m unittest discover \
      -s k8s/apps/workloads/app-instrumentation/tests -p 'test_app_telemetry.py' -v
"""

import asyncio
import importlib.util
import io
import json
import logging
import os
import pathlib
import sys
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from wsgiref.simple_server import WSGIServer, make_server

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
if str(COMPONENT / "tests") not in sys.path:
    sys.path.insert(0, str(COMPONENT / "tests"))

_HAS_DEPS = True
try:
    from opentelemetry import trace
    from prometheus_client import exposition
except ImportError:
    _HAS_DEPS = False

import _shared  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(_HAS_DEPS, "install opentelemetry-sdk and prometheus-client")
class AppTelemetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.telemetry = _load("app_telemetry", COMPONENT / "app_telemetry.py")
        cls.exporter = _shared.EXPORTER
        cls.handle = cls.telemetry.configure(
            "lab-canary", "9.9.9", env={"LAB_OTEL_ENABLED": "true",
                                        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:1"})
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        cls.handle.provider.add_span_processor(SimpleSpanProcessor(cls.exporter))

    def setUp(self):
        self.exporter.clear()

    def test_disabled_configuration_is_inert(self):
        fresh = _load("app_telemetry_disabled", COMPONENT / "app_telemetry.py")
        handle = fresh.configure("off-app", "0", env={})
        self.assertFalse(handle.enabled)
        self.assertIsNone(handle.provider)
        self.assertIs(trace.get_tracer_provider(), _shared.PROVIDER,
                      "disabled configure installs no provider")

    def test_stable_identity_and_always_on_sampling(self):
        with self.handle.tracer.start_as_current_span("identity-probe") as span:
            self.assertTrue(span.get_span_context().trace_flags.sampled)
        span = next(s for s in self.exporter.get_finished_spans() if s.name == "identity-probe")
        resource = {k: v for k, v in span.resource.attributes.items()}
        self.assertEqual(resource["service.name"], "lab-canary")
        self.assertEqual(resource["service.version"], "9.9.9")
        self.assertEqual(resource["deployment.environment.name"], "homelab")

    def test_w3c_propagation_across_http_and_async_boundaries(self):
        telemetry = self.telemetry
        seen = {}

        def wsgi_app(environ, start_response):
            with telemetry.http_server_span("inner-handler-span",
                                            {k[5:].replace("_", "-").lower(): v
                                             for k, v in environ.items() if k.startswith("HTTP_")}):
                seen["server_ctx"] = trace.get_current_span().get_span_context()

                async def async_boundary():
                    await asyncio.sleep(0)
                    with telemetry.current_handle().tracer.start_as_current_span(
                            "async-child") as span:
                        seen["async_ctx"] = span.get_span_context()
                asyncio.run(async_boundary())
            start_response("200 OK", [("Content-Length", "2")])
            return [b"ok"]

        server = make_server("127.0.0.1", 0, telemetry.TracingWSGIMiddleware(
            wsgi_app, "canary", route_template=lambda env: "/items/{id}"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            response = telemetry.traced_urlopen(
                f"http://127.0.0.1:{server.server_port}/items/42")
            self.assertEqual(response.read(), b"ok")
        finally:
            server.shutdown()
            server.server_close()
        spans = [s for s in self.exporter.get_finished_spans()]
        client_span = next(s for s in spans if s.name == "HTTP GET")
        client_ctx = client_span.context
        self.assertEqual(seen["server_ctx"].trace_id, client_ctx.trace_id)
        self.assertEqual(seen["async_ctx"].trace_id, client_ctx.trace_id,
                         "contextvars carry W3C context across asyncio boundaries")
        middleware_span = next(s for s in spans if s.name == "GET /items/{id}")
        inner_span = next(s for s in spans if s.name == "inner-handler-span")
        self.assertEqual(middleware_span.parent.span_id, client_ctx.span_id)
        self.assertEqual(inner_span.parent.span_id, client_ctx.span_id,
                         "http_server_span re-extracts the same W3C parent for handler servers")
        self.assertEqual({middleware_span.context.trace_id, inner_span.context.trace_id,
                          seen["async_ctx"].trace_id}, {client_ctx.trace_id})

    def test_structured_logs_carry_trace_ids_without_content(self):
        logger = logging.getLogger("canary.test.logger")
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        stream = io.StringIO()
        self.telemetry.correlate_logs("canary.test.logger", stream=stream)
        self.telemetry.correlate_logs("canary.test.logger", stream=stream)  # idempotent
        with self.handle.tracer.start_as_current_span("log-probe") as span:
            ctx = span.get_span_context()
            logger.info("dashboard rendered rows=%d", 3)
            try:
                raise ValueError("Authorization: sk-privatesecretprivatesecret")
            except ValueError:
                logger.exception("render failed")
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(len(lines), 2, "exactly one correlated handler attached")
        for line in lines:
            self.assertEqual(line["trace_id"], format(ctx.trace_id, "032x"))
            self.assertEqual(line["span_id"], format(ctx.span_id, "016x"))
        self.assertNotIn("sk-privatesecretprivatesecret", stream.getvalue())
        self.assertEqual(lines[1]["exception_type"], "ValueError")
        logger.handlers.clear()

    def test_capture_failure_never_changes_tool_result_or_exception(self):
        class BrokenCapture:
            def capture(self, **kwargs):
                raise RuntimeError("credential=sk-secret-value")
        with self.telemetry.tool_execution("probe", {"x": 1}, capture=BrokenCapture()) as execution:
            execution.set_result("ok")
        span = next(s for s in self.exporter.get_finished_spans() if s.name == "tool.execute probe")
        self.assertNotIn("sk-secret-value", str(span.status.description))
        self.assertEqual(span.events, ())
        error = ValueError("original-secret")
        try:
            with self.telemetry.tool_execution("broken", capture=BrokenCapture()):
                raise error
        except ValueError as caught:
            self.assertIs(caught, error)
        failed = next(s for s in self.exporter.get_finished_spans() if s.name == "tool.execute broken")
        self.assertEqual(failed.attributes["error.type"], "ValueError")
        self.assertEqual(failed.status.description, "tool_error")
        self.assertEqual(failed.events, ())

    def test_metrics_are_bounded_and_carry_trace_exemplars(self):
        telemetry = self.telemetry

        def wsgi_app(environ, start_response):
            start_response("200 OK", [("Content-Length", "0")])
            return [b""]

        app = telemetry.TracingWSGIMiddleware(wsgi_app, "canarym",
                                              route_template=lambda env: "/fixed")
        server = make_server("127.0.0.1", 0, app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path in ("/fixed", "/fixed?x=1", "/fixed?x=2"):
                urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}{path}").read()
        finally:
            server.shutdown()
            server.server_close()
        body = exposition.generate_latest().decode()
        series = [line for line in body.splitlines()
                  if line.startswith("canarym_http_requests_total")]
        self.assertEqual(len(series), 1, "one bounded series regardless of query strings")
        self.assertIn('route="/fixed"', series[0])
        openmetrics = exposition.openmetrics.generate_latest(exposition.REGISTRY).decode()
        exemplar_lines = [line for line in openmetrics.splitlines()
                          if line.startswith("canarym_http_requests_total") and "# {" in line]
        self.assertTrue(exemplar_lines, "exemplars exported in OpenMetrics")
        self.assertIn("trace_id=", exemplar_lines[0])

    def test_exporter_outage_does_not_change_application_results(self):
        telemetry = self.telemetry

        def wsgi_app(environ, start_response):
            start_response("200 OK", [("Content-Length", "7")])
            return [b"payload"]

        app = telemetry.TracingWSGIMiddleware(wsgi_app, "canaryoutage",
                                              route_template=lambda env: "/agent")
        server = make_server("127.0.0.1", 0, app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            import time
            began = time.monotonic()
            for _ in range(5):
                with telemetry.http_client_span("POST"):
                    response = urllib.request.urlopen(
                        f"http://127.0.0.1:{server.server_port}/agent")
                    self.assertEqual(response.read(), b"payload")
            self.assertLess(time.monotonic() - began, 5.0,
                            "closed OTLP endpoint must not stall requests")
        finally:
            server.shutdown()
            server.server_close()

    def test_llm_call_span_records_usage_without_content(self):
        with self.handle.tracer.start_as_current_span("turn") as turn:
            with self.telemetry.llm_call_span("mock-model") as llm:
                self.telemetry.record_llm_usage(llm, {"prompt_tokens": 4, "completion_tokens": 2},
                                                "mock-1")
                self.assertEqual(llm.parent.span_id, turn.context.span_id)
        span = next(s for s in self.exporter.get_finished_spans() if s.name == "llm.call")
        self.assertEqual(span.attributes["gen_ai.usage.input_tokens"], 4)
        self.assertEqual(span.attributes["gen_ai.request.model"], "mock-model")


if __name__ == "__main__":
    unittest.main()
