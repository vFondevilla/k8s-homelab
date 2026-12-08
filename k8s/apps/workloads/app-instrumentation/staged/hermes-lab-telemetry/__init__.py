"""Opt-in Hermes telemetry using supported middleware, observers and unload.

Profile configuration comes from ctx; scoped credentials are snapshotted once
at registration. No core edits, process environment mutation or global SDK.
"""
from __future__ import annotations

import atexit
import functools
import importlib.util
import ipaddress
import logging
import math
import re
import socket
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.parse import urlsplit

_MAX_TURNS = 64
_MAX_LLM_SPANS = 256
_TURN_TTL_SECONDS = 300.0
_LLM_TTL_SECONDS = 300.0


def _load_module(name, path, *, core_only=False):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    if core_only:
        module.CORE_ONLY = True
    spec.loader.exec_module(module)
    return module


def _token(value, default="unknown"):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,128}", value) else default


def _seconds(value):
    value = float(value or 0)
    return max(0.0, min(value, 86400.0)) if math.isfinite(value) else 0.0


def _observer(callback):
    @functools.wraps(callback)
    def safe(self, *args, **kwargs):
        if self.stopping.is_set():
            return None
        try:
            return callback(self, *args, **kwargs)
        except Exception:
            # Never log hook payloads, exception text or alter an agent result.
            self.failures.inc()
            return None
    return safe


class _PayloadMetrics:
    def __init__(self, core):
        self.core = core

    def collect(self):
        from prometheus_client.core import CounterMetricFamily
        metric = CounterMetricFamily("hermes_tool_payload_capture", "Tool capture outcomes", labels=["outcome"])
        with self.core._lock:
            counts = dict(self.core.counters)
        for name, count in counts.items():
            metric.add_metric([name], count)
        yield metric


class _Hub:
    def __init__(self, telemetry, adapter, core):
        from prometheus_client import Counter, Histogram
        self.telemetry, self.adapter, self.core = telemetry, adapter, core
        self.handle = telemetry.current_handle()
        self.operations = Counter("hermes_agent_operations_total", "Observed agent operations",
            ["operation", "outcome"], registry=self.handle.registry)
        self.duration = Histogram("hermes_agent_operation_duration_seconds", "Observed operation duration",
            ["operation"], buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
            registry=self.handle.registry)
        self.failures = Counter("hermes_telemetry_observer_failures_total", "Failed telemetry callbacks",
                                registry=self.handle.registry)
        if core is not None:
            self.handle.registry.register(_PayloadMetrics(core))
        self.lock = threading.RLock()
        self.turns, self.llm_spans = OrderedDict(), OrderedDict()
        self.stopping = threading.Event()
        self.sweeper = self.httpd = self.http_thread = None
        # Unique instance logger, removed on unload; no root-handler changes.
        self.logger = logging.getLogger("lab_telemetry." + str(id(self)))
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.log_handler = telemetry.correlate_logs(self.logger.name)

    def start(self, metrics_host, metrics_port):
        from agent.memory_provider import spawn_context_thread
        from wsgiref.simple_server import make_server, WSGIRequestHandler
        if not ipaddress.ip_address(metrics_host).is_loopback:
            raise ValueError("metrics must bind loopback; the host collector owns remote forwarding")
        class QuietHandler(WSGIRequestHandler):
            def log_message(self, *_):
                pass
        app = self.telemetry.metrics_wsgi_app()
        def metrics_app(environ, start_response):
            if environ.get("PATH_INFO") != "/metrics" or environ.get("REQUEST_METHOD") != "GET":
                start_response("404 Not Found", [("Content-Length", "0")])
                return []
            return app(environ, start_response)
        self.httpd = make_server(metrics_host, int(metrics_port), metrics_app, handler_class=QuietHandler)
        self.httpd.timeout = 0.2
        # Bound accepted connections too: a local incomplete request cannot pin
        # the only scrape worker indefinitely or prevent unload.
        self.httpd.socket.settimeout(0.2)
        original_get_request = self.httpd.get_request
        def get_request():
            sock, address = original_get_request()
            sock.settimeout(1.0)
            return sock, address
        self.httpd.get_request = get_request
        def serve():
            while not self.stopping.is_set():
                self.httpd.handle_request()
        self.http_thread = spawn_context_thread(serve, name="lab-telemetry-metrics")
        self.http_thread.start()
        self.sweeper = spawn_context_thread(self._sweep, name="lab-telemetry-expiry")
        self.sweeper.start()

    def _sweep(self):
        while not self.stopping.wait(1.0):
            self.expire()

    def expire(self):
        with self.lock:
            now = time.monotonic()
            for key, entry in list(self.turns.items()):
                if now - entry["touched"] >= _TURN_TTL_SECONDS:
                    self._close_turn(key, "expired")
            for key, entry in list(self.llm_spans.items()):
                if now - entry["touched"] >= _LLM_TTL_SECONDS:
                    self._end(entry["span"], "expired")
                    self.llm_spans.pop(key)

    @staticmethod
    def _end(span, reason=None):
        if span.is_recording():
            if reason:
                span.set_attribute("lab.telemetry.completion", reason)
            span.end()

    def _event(self, event, span, payload_ref=None):
        from opentelemetry.trace import use_span
        with use_span(span, record_exception=False, set_status_on_exception=False):
            self.logger.info("", extra={"telemetry_event": event, "payload_ref": payload_ref})

    def _turn(self, key):
        with self.lock:
            entry = self.turns.get(key)
            if entry is not None:
                entry["touched"] = time.monotonic()
                self.turns.move_to_end(key)
                return entry["span"]
            while len(self.turns) >= _MAX_TURNS:
                self._close_turn(next(iter(self.turns)), "evicted")
            # A turn root must not accidentally inherit another profile's span.
            from opentelemetry.context import Context
            span = self.handle.tracer.start_span("hermes.turn", context=Context())
            self.turns[key] = {"span": span, "touched": time.monotonic(), "started": time.monotonic()}
            return span

    def _close_turn(self, key, reason):
        entry = self.turns.pop(key, None)
        if entry is None:
            return
        for rid, request in list(self.llm_spans.items()):
            if request["turn"] == key:
                self._end(request["span"], reason)
                self.llm_spans.pop(rid)
        span = entry["span"]
        self._observe("turn", "completed" if reason == "completed" else "abandoned", time.monotonic() - entry["started"], span)
        self._event("turn_completed", span)
        self._end(span, reason)

    @_observer
    def llm_request_middleware(self, request=None, *, api_request_id=None, turn_id=None,
                               session_id="", model=None, provider=None, api_mode=None,
                               api_call_count=0, **_):
        if not isinstance(request, dict) or not api_request_id:
            return None
        from opentelemetry.trace import set_span_in_context, SpanKind
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        with self.lock:
            key = (session_id, turn_id or api_request_id)
            parent = self._turn(key)
            old = self.llm_spans.pop(api_request_id, None)
            if old:
                self._end(old["span"], "replaced")
            while len(self.llm_spans) >= _MAX_LLM_SPANS:
                _, evicted = self.llm_spans.popitem(last=False)
                self._end(evicted["span"], "evicted")
            span = self.handle.tracer.start_span("llm.call", context=set_span_in_context(parent),
                kind=SpanKind.CLIENT, attributes={"gen_ai.operation.name": "chat",
                    "gen_ai.request.model": _token(model), "gen_ai.provider.name": _token(provider),
                    "hermes.api_mode": _token(api_mode)})
            self.llm_spans[api_request_id] = {"span": span, "turn": key, "touched": time.monotonic(),
                                            "started": time.monotonic()}
            # Replace existing context case-insensitively; never propagate baggage.
            headers = {k: v for k, v in (request.get("extra_headers") or {}).items()
                       if k.lower() not in {"traceparent", "tracestate", "baggage"}}
            TraceContextTextMapPropagator().inject(headers, context=set_span_in_context(span))
            return {"request": dict(request, extra_headers=headers), "source": "lab-telemetry"}

    def _complete_llm(self, request_id, error=None, status_code=None, api_duration=None,
                      first_chunk_at=None, started_at=None, finish_reason=None, usage=None, response_model=None):
        from opentelemetry.trace import Status, StatusCode
        with self.lock:
            entry = self.llm_spans.get(request_id)
            if entry is None or not entry["span"].is_recording():
                return
            span = entry["span"]
            try:
                if error is not None:
                    span.set_attribute("error.type", _token(error.get("type")))
                    span.set_status(Status(StatusCode.ERROR))
                if response_model:
                    span.set_attribute("gen_ai.response.model", _token(response_model))
                if finish_reason:
                    span.set_attribute("gen_ai.response.finish_reason", _token(finish_reason))
                duration = _seconds(api_duration) if api_duration is not None else time.monotonic() - entry["started"]
                span.set_attribute("llm.api.duration_seconds", duration)
                if first_chunk_at is not None and started_at is not None:
                    span.set_attribute("llm.api.ttfb_seconds", _seconds(float(first_chunk_at) - float(started_at)))
                self.telemetry.record_llm_usage(span, usage if isinstance(usage, dict) else None)
                if status_code is not None and 100 <= int(status_code) <= 599:
                    span.set_attribute("http.response.status_code", int(status_code))
                self._observe("llm", "error" if error is not None else "ok", duration, span)
                self._event("llm_completed", span)
            finally:
                entry["touched"] = time.monotonic()
                # Preserve ended context until turn completion: Hermes dispatches
                # tool calls AFTER this observer.
                self._end(span)

    @_observer
    def on_post_api_request(self, *, api_request_id=None, api_duration=None, first_chunk_at=None,
                            started_at=None, finish_reason=None, usage=None, response_model=None, **_):
        self._complete_llm(api_request_id, api_duration=api_duration, first_chunk_at=first_chunk_at,
            started_at=started_at, finish_reason=finish_reason, usage=usage, response_model=response_model)

    @_observer
    def on_api_request_error(self, *, api_request_id=None, status_code=None, error=None, **_):
        self._complete_llm(api_request_id, error=error or {}, status_code=status_code)

    @_observer
    def on_post_tool_call(self, *, tool_name=None, args=None, result=None, tool_call_id=None,
                          api_request_id=None, turn_id=None, session_id="", duration_ms=0,
                          status=None, error_type=None, **_):
        from opentelemetry.trace import set_span_in_context, Status, StatusCode
        with self.lock:
            entry = self.llm_spans.get(api_request_id)
            key = (session_id, turn_id or "unknown")
            parent = entry["span"] if entry and entry["turn"] == key else self._turn(key)
            duration = _seconds(float(duration_ms or 0) / 1000)
            end = time.time_ns()
            name = _token(tool_name)
            outcome = status if status in {"ok", "error", "blocked", "cancelled"} else "unknown"
            failed = bool(error_type) or outcome != "ok"
            span = self.handle.tracer.start_span("tool.execute " + name, context=set_span_in_context(parent),
                start_time=end - int(duration * 1e9), attributes={"tool.name": name, "tool.status": outcome})
            try:
                if failed:
                    span.set_status(Status(StatusCode.ERROR))
                    span.set_attribute("error.type", _token(error_type, "tool_error"))
                self._observe("tool", outcome, duration, span)
                ref = self._tool_payload(name, args, result, _token(error_type, "tool_error") if failed else None,
                                         tool_call_id, span)
                self._event("tool_completed", span, ref)
            finally:
                span.end(end_time=end)

    def _tool_payload(self, name, args, result, error_type, call_id, span):
        if self.core is None or self.core._uploader is None:
            span.set_attribute("llm.payload.status", "disabled")
            return
        context = span.get_span_context()
        payload = {"schema_version": self.adapter.SCHEMA_VERSION, "payload_id": self.adapter.uuid.uuid4().hex,
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": self.core.config.service_identity,
            "correlation": {"trace_id": format(context.trace_id, "032x"), "span_id": format(context.span_id, "016x"),
                "request_id": None, "litellm_call_id": None, "tool_call_ids": [str(call_id)] if call_id else []},
            "request": {"tool": name, "arguments": args}, "response": {"result": result},
            "error": {"type": error_type} if error_type else None,
            "status": "failure" if error_type else "success", "_span": span}
        try:
            status, ref = self.core.submit_async(payload)
            if status == "queued":
                return ref
        except BaseException:
            self.failures.inc()
            span.set_attribute("llm.payload.status", "failed")

    def _observe(self, operation, outcome, seconds, span):
        exemplar = {"trace_id": format(span.get_span_context().trace_id, "032x")}
        self.operations.labels(operation, outcome).inc(exemplar=exemplar)
        self.duration.labels(operation).observe(_seconds(seconds), exemplar=exemplar)

    @_observer
    def on_post_llm_call(self, *, session_id=None, turn_id=None, **_):
        with self.lock:
            self._close_turn((session_id, turn_id), "completed")

    @_observer
    def on_session_end(self, *, session_id=None, **_):
        with self.lock:
            for key in list(self.turns):
                if session_id == key[0]:
                    self._close_turn(key, "session_ended")

    def shutdown(self):
        if self.stopping.is_set():
            return
        self.stopping.set()
        for worker in (self.sweeper, self.http_thread):
            if worker:
                worker.join(timeout=1.5)
        if self.httpd:
            self.httpd.server_close()
        with self.lock:
            for key in list(self.turns):
                self._close_turn(key, "unloaded")
            self.llm_spans.clear()
        if self.core:
            self.core.drain(timeout=2.0)
            atexit.unregister(self.core.drain)
        self.handle.shutdown()
        self.logger.removeHandler(self.log_handler)
        if self.log_handler:
            self.log_handler.close()


_hub = None


def register(ctx):
    global _hub
    if ctx.get_config("enabled", False) is not True:
        return
    from agent.secret_scope import get_secret
    telemetry = None
    hub = None
    try:
        endpoint = ctx.get_config("traces.endpoint", "")
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or parsed.path != "/v1/traces" or not parsed.hostname:
            raise ValueError("remote OTLP requires HTTPS")
        env = {"LAB_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint,
               "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
               "OTEL_EXPORTER_OTLP_TRACES_HEADERS": get_secret(ctx.get_config("traces.headers_secret", "LAB_OTEL_TRACES_HEADERS"), ""),
               "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT": str(ctx.get_config("traces.timeout_seconds", 10))}
        if not env["OTEL_EXPORTER_OTLP_TRACES_HEADERS"]:
            raise ValueError("remote OTLP credentials required")
        ca = ctx.get_config("traces.ca_file", "")
        if ca:
            env["OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE"] = ca
        telemetry = _load_module("lab_app_telemetry", ctx.get_config("telemetry_path", ""))
        handle = telemetry.configure("hermes-agent", ctx.get_config("service_version", "unknown"), env=env)
        if not handle.enabled:
            return
        adapter = core = None
        if ctx.get_config("payload.enabled", False) is True:
            # Explicit profile snapshot: the adapter's workers need no later
            # access to Hermes scope, settings or process environment.
            penv = {"LLM_PAYLOAD_CAPTURE_ENABLED": "true"}
            for setting, variable, default in (
                ("endpoint", "S3_ENDPOINT", ""), ("bucket", "S3_BUCKET", "llm-payloads"),
                ("region", "S3_REGION", "us-east-1"), ("max_bytes", "MAX_BYTES", 8388608),
                ("retry_age_seconds", "RETRY_MAX_AGE_SECONDS", 300)):
                penv["LLM_PAYLOAD_" + variable] = str(ctx.get_config("payload." + setting, default))
            for key in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
                penv["LLM_PAYLOAD_S3_" + key] = get_secret(ctx.get_config("payload." + key.lower() + "_secret", "LLM_PAYLOAD_S3_" + key), "")
            adapter = _load_module("lab_payload_capture", ctx.get_config("payload_adapter_path", ""), core_only=True)
            payload_config = adapter.CaptureConfig(env=penv)
            # The shared adapter defaults to an in-cluster LiteLLM writer.
            payload_config.service_identity = {
                **handle.identity,
                "service.namespace": "hermes-agent",
                "host.name": socket.gethostname(),
            }
            core = adapter._build_core(payload_config)
        hub = _Hub(telemetry, adapter, core)
        # Acquire cleanup before workers and hooks so partial load also tears down.
        ctx.on_unload(hub.shutdown)
        hub.start(ctx.get_config("metrics.host", "127.0.0.1"), ctx.get_config("metrics.port", 9465))
        ctx.register_middleware("llm_request", hub.llm_request_middleware)
        for name in ("post_api_request", "api_request_error", "post_tool_call", "post_llm_call", "session_end"):
            hook = "on_session_end" if name == "session_end" else name
            ctx.register_hook(hook, getattr(hub, "on_" + name))
        _hub = hub
    except Exception:
        if hub:
            hub.shutdown()
        elif telemetry:
            telemetry.current_handle().shutdown()
        # Generic failure only; neither config values nor exceptions can leak.
        logging.getLogger("lab_telemetry").warning("event=telemetry outcome=disabled")
