"""Reusable opt-in OpenTelemetry configuration for owned lab applications (VFO-74).

One small library that gives an owned Python application the shared telemetry
contract from the VFO-12 architecture:

- Stable ``service.name`` / ``service.version`` / ``deployment.environment.name``
  resource identity and an explicit ``always_on`` sampler (initial policy:
  100 % capture; no sampling reduction).
- W3C ``traceparent``/``tracestate`` propagation through HTTP server/client
  boundaries and across ``asyncio`` task boundaries (contextvars).
- OTLP/HTTP protobuf span export to the private Alloy gateway
  Endpoint and any auth headers are deployment-time settings injected from
  secrets; remote Hermes requires HTTPS and the exact ``/v1/traces`` path.
- Trace/span IDs injected into structured log lines. Log and span attributes
  never receive prompts, responses, tool arguments/results, credentials or
  exception bodies — only bounded, low-cardinality metadata.
- Bounded native Prometheus metrics (route/method/status dimensions) with
  ``trace_id`` exemplars. Metrics stay on the existing scrape ownership
  (node ScrapeConfig / ServiceMonitor); no OTLP metrics duplication.
- Tool-execution capture that reuses the VFO-73 payload adapter
  (``llm_payload_capture.CaptureCore``) instead of reimplementing redaction:
  full redacted tool arguments/results go to the Garage payload pipeline; the
  span keeps only ``llm.payload.ref`` / ``llm.payload.status``.

Everything is explicitly opt-in. With ``LAB_OTEL_ENABLED`` unset (or false)
every entry point is inert: no provider is installed, no threads start, no
metrics are registered, and payload capture reports ``disabled``. Telemetry
failures (exporter outage, adapter missing, queue saturation) never change an
application's success/failure behavior and never block an event loop.

Dependencies (compose this path in the app's environment):
``opentelemetry-sdk``, ``opentelemetry-exporter-otlp-proto-http``,
``prometheus-client``. Payload capture additionally needs the PR49 adapter
file (see ``LLM_PAYLOAD_ADAPTER_PATH`` in the README).
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

logger = logging.getLogger("app_telemetry")

ENV_ENABLED = "LAB_OTEL_ENABLED"
ENV_ENDPOINT = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
ENV_HEADERS = "OTEL_EXPORTER_OTLP_TRACES_HEADERS"
DEFAULT_TRACES_ENDPOINT = ""
DEFAULT_ENVIRONMENT = "homelab"

_TRUTHY = ("1", "true", "yes", "on")


def _enabled_flag(value) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


class TelemetryHandle:
    """Result of :func:`configure`. Inert when ``enabled`` is false."""

    def __init__(self, enabled: bool, tracer, provider=None, identity=None, registry=None):
        self.enabled = enabled
        self.tracer = tracer
        self.provider = provider
        self.identity = identity or {}
        self.registry = registry
        self._closed = False

    def shutdown(self, timeout_millis: int = 5000) -> None:
        if self.provider is not None and not self._closed:
            self._closed = True
            # TracerProvider.shutdown() has no timeout argument in the pinned SDK.
            # Bound caller wait while teardown runs off-thread.
            done = threading.Event()
            def stop():
                try:
                    self.provider.shutdown()
                except Exception:
                    logger.warning("event=telemetry outcome=shutdown_failed")
                finally:
                    done.set()
            threading.Thread(target=stop, name="otel-shutdown", daemon=True).start()
            done.wait(max(0, timeout_millis) / 1000)


_handle_lock = threading.Lock()
_active: TelemetryHandle | None = None


def configure(service_name: str, service_version: str, *, environment: str = DEFAULT_ENVIRONMENT,
              enabled=None, env=None) -> TelemetryHandle:
    """Configure this module's private provider once for an opted-in application.

    Returns an inert handle unless explicitly enabled. Never raises: a broken
    exporter configuration degrades to a disabled handle with a safe log line.
    """
    global _active
    env = os.environ if env is None else env
    with _handle_lock:
        if _active is not None:
            return _active
        if enabled is None:
            enabled = _enabled_flag(env.get(ENV_ENABLED))
        if not enabled:
            from opentelemetry.trace import NoOpTracer
            _active = TelemetryHandle(False, NoOpTracer())
            return _active
        try:
            handle = _configure_enabled(service_name, service_version, environment, env)
        except Exception as exc:
            logger.error("event=telemetry outcome=disabled reason=%s", type(exc).__name__)
            from opentelemetry.trace import NoOpTracer
            handle = TelemetryHandle(False, NoOpTracer())
        _active = handle
        return handle


def current_handle() -> TelemetryHandle:
    with _handle_lock:
        if _active is not None:
            return _active
    from opentelemetry.trace import NoOpTracer
    return TelemetryHandle(False, NoOpTracer())


def _configure_enabled(service_name, service_version, environment, env) -> TelemetryHandle:
    from pathlib import Path
    from prometheus_client import CollectorRegistry
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider, SpanLimits
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON

    signal_endpoint = env.get(ENV_ENDPOINT)
    endpoint = signal_endpoint or env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or DEFAULT_TRACES_ENDPOINT
    protocol = env.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", env.get("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf"))
    if not endpoint or protocol != "http/protobuf":
        raise ValueError("a configured OTLP HTTP/protobuf endpoint is required")
    if not signal_endpoint:
        endpoint = endpoint.rstrip("/") + "/v1/traces"
    headers = _parse_headers(env.get(ENV_HEADERS, env.get("OTEL_EXPORTER_OTLP_HEADERS", "")))
    timeout = float(env.get("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", env.get("OTEL_EXPORTER_OTLP_TIMEOUT", "10")))
    # No mutation of another SDK's global provider or propagator. Environment
    # resource detectors cannot add arbitrary attributes to this owned provider.
    identity = {"service.name": service_name, "service.version": service_version,
                "deployment.environment.name": environment}
    registry = CollectorRegistry()
    spec = importlib.util.spec_from_file_location("lab_trace_delivery", Path(__file__).with_name("trace_delivery.py"))
    delivery = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(delivery)
    processor = delivery.FreshSpanProcessor(endpoint, headers, registry, timeout=timeout,
        ca_file=env.get("OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE") or env.get("OTEL_EXPORTER_OTLP_CERTIFICATE"))
    provider = TracerProvider(resource=Resource(identity), sampler=ALWAYS_ON,
        shutdown_on_exit=False, span_limits=SpanLimits(max_attributes=64,
            max_attribute_length=512, max_events=0, max_links=32, max_link_attributes=0))
    provider.add_span_processor(processor)
    handle = TelemetryHandle(True, provider.get_tracer("app_telemetry"), provider, identity, registry)
    handle.processor = processor
    return handle


def _parse_headers(value: str) -> dict:
    from urllib.parse import unquote
    headers = {}
    for pair in filter(None, value.split(",")):
        key, sep, val = pair.partition("=")
        if not sep or not key.strip():
            raise ValueError("invalid OTLP headers")
        key, val = unquote(key.strip()), unquote(val.strip())
        if any(ord(c) < 32 or ord(c) == 127 for c in key + val) or not key.isascii():
            raise ValueError("invalid OTLP header characters")
        headers[key] = val
    return headers


# --- log correlation ---------------------------------------------------------


class TraceContextJsonFormatter(logging.Formatter):
    """One JSON object per line with fixed fields plus trace correlation.

    Integration events use fixed names. Arbitrary application message text is
    omitted; this handler is attached only to the integration logger, never to
    the application's root logger.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.__dict__.get("telemetry_event") if record.__dict__.get("telemetry_event") in {
                "llm_completed", "tool_completed", "turn_completed", "telemetry_registered"} else "telemetry_event",
        }
        span = trace.get_current_span()
        ctx = span.get_span_context()
        if ctx is not None and getattr(ctx, "is_valid", False):
            entry["trace_id"] = format(ctx.trace_id, "032x")
            entry["span_id"] = format(ctx.span_id, "016x")
        ref = getattr(record, "payload_ref", None)
        if entry["event"] == "tool_completed" and isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{32}", ref):
            entry["llm.payload.ref"] = ref
        if record.exc_info:
            # Exception text can embed request bodies or credentials; keep the
            # type name only. Full context belongs in the payload pipeline.
            entry["exception_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(entry, ensure_ascii=False, default=str)


def correlate_logs(logger_name: str | None = None, stream=None) -> logging.Handler | None:
    """Attach the correlated JSON handler to a logger (idempotent)."""
    if not current_handle().enabled or not logger_name:
        return None
    target = logging.getLogger(logger_name)
    for handler in target.handlers:
        if isinstance(handler, logging.StreamHandler) and isinstance(
                getattr(handler, "formatter", None), TraceContextJsonFormatter):
            return handler
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(TraceContextJsonFormatter())
    target.addHandler(handler)
    return handler


# --- bounded metrics ----------------------------------------------------------

_metrics_lock = threading.Lock()
_request_metrics: dict = {}


class RequestMetrics:
    """Low-cardinality request counters with trace exemplars.

    Dimensions are bounded by construction: ``route`` comes from a caller
    supplied template (unmatched paths collapse to ``unmatched``), ``method``
    is the HTTP verb, ``status`` is the response code. Object ids, trace ids
    and payload text never become labels; the trace id rides as an exemplar.
    """

    def __init__(self, namespace: str, registry=None):
        from prometheus_client import Counter, Histogram
        self.requests = Counter(
            f"{namespace}_http_requests_total", "Handled HTTP requests",
            ["route", "method", "status"], registry=registry)
        self.duration = Histogram(
            f"{namespace}_http_request_duration_seconds", "HTTP request duration",
            ["route", "method"],
            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300), registry=registry)

    def observe(self, route: str, method: str, status: int, seconds: float,
                trace_id: str | None = None) -> None:
        exemplar = {"trace_id": trace_id} if trace_id and len(trace_id) == 32 else None
        try:
            self.requests.labels(_bounded_route(route), _bounded_method(method), _bounded_status(status)).inc(exemplar=exemplar)
            self.duration.labels(_bounded_route(route), _bounded_method(method)).observe(seconds, exemplar=exemplar)
        except Exception:
            logger.warning("event=telemetry outcome=metric_error")


class _NoopMetrics:
    def observe(self, *args, **kwargs):
        return None


_NOOP_METRICS = _NoopMetrics()


def request_metrics(namespace: str) -> RequestMetrics:
    handle = current_handle()
    if not handle.enabled:
        return _NOOP_METRICS
    with _metrics_lock:
        key = (id(handle.registry), namespace)
        if key not in _request_metrics:
            _request_metrics[key] = RequestMetrics(namespace, registry=handle.registry)
        return _request_metrics[key]


def metrics_wsgi_app():
    """Native OpenMetrics endpoint owned by this instrumentation instance."""
    from prometheus_client import exposition
    from prometheus_client import CollectorRegistry
    registry = current_handle().registry
    return exposition.make_wsgi_app(registry=registry if registry is not None else CollectorRegistry())


# --- span helpers --------------------------------------------------------------


def _tracer():
    return current_handle().tracer


def _bounded_method(value):
    value = str(value).upper()
    return value if value in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT"} else "OTHER"


# Applications declare templates once at startup. Unknown routes collapse to
# one value; runtime callbacks cannot turn raw URLs into unbounded labels.
_ROUTES = frozenset({"unmatched", "llm", "tool", "turn"})


def configure_routes(routes):
    global _ROUTES
    values = tuple(routes)
    if len(values) > 64 or any(not isinstance(r, str) or len(r) > 128 for r in values):
        raise ValueError("bounded route templates required")
    _ROUTES = frozenset(values) | {"unmatched", "llm", "tool", "turn"}


def _bounded_route(value):
    return value if isinstance(value, str) and value in _ROUTES else "unmatched"


def _bounded_status(value):
    try:
        code = int(value)
        return str(code) if 100 <= code <= 599 else "other"
    except (ValueError, TypeError):
        return "other"


@contextlib.contextmanager
def http_server_span(name: str, carrier: dict, *, attributes=None):
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    extract = TraceContextTextMapPropagator().extract
    context = extract(carrier=carrier)
    with _tracer().start_as_current_span(
            name, context=context, kind=SpanKind.SERVER,
            attributes=attributes or {}, record_exception=False, set_status_on_exception=False) as span:
        yield span


@contextlib.contextmanager
def http_client_span(method: str):
    with _tracer().start_as_current_span(
            f"HTTP {_bounded_method(method)}", kind=SpanKind.CLIENT,
            attributes={"http.request.method": _bounded_method(method)}, record_exception=False, set_status_on_exception=False) as span:
        yield span


@contextlib.contextmanager
def llm_call_span(model: str | None = None):
    attributes = {"gen_ai.operation.name": "chat"}
    if model:
        attributes["gen_ai.request.model"] = model
    with _tracer().start_as_current_span("llm.call", attributes=attributes, record_exception=False, set_status_on_exception=False) as span:
        yield span


def record_llm_usage(span, usage: dict | None, response_model: str | None = None) -> None:
    if response_model:
        span.set_attribute("gen_ai.response.model", response_model)
    for attribute, key in (("gen_ai.usage.input_tokens", "prompt_tokens"),
                           ("gen_ai.usage.output_tokens", "completion_tokens")):
        value = (usage or {}).get(key)
        if isinstance(value, int):
            span.set_attribute(attribute, value)


def inject_trace_headers(carrier: dict | None = None) -> dict:
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    inject = TraceContextTextMapPropagator().inject
    carrier = dict(carrier or {})
    inject(carrier)
    return carrier


def traced_urlopen(url, *, timeout: float = 30.0):
    """urllib request as a client span with W3C headers injected."""
    if isinstance(url, str):
        request = urllib.request.Request(url)
    else:
        request = url
    with http_client_span(request.get_method()) as span:
        for key, value in inject_trace_headers(dict(request.header_items())).items():
            request.remove_header(key) if request.has_header(key) else None
            request.add_header(key, value)
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            span.set_attribute("http.response.status_code", exc.code)
            span.set_status(Status(StatusCode.ERROR, "http_error"))
            raise
        except Exception as exc:
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, "client_error"))
            raise
        span.set_attribute("http.response.status_code", response.status)
        return response


# --- HTTP server middlewares -----------------------------------------------------


class TracingWSGIMiddleware:
    """WSGI wrapper: server span + bounded metrics + exemplars.

    ``route_template(environ) -> str | None`` must return a bounded template
    (e.g. ``/listings/{id}``); ``None`` collapses to ``unmatched`` so raw
    paths never become labels.
    """

    def __init__(self, app, namespace: str, route_template=None):
        self.app = app
        self.namespace = namespace
        self.route_template = route_template

    def __call__(self, environ, start_response):
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        extract = TraceContextTextMapPropagator().extract
        carrier = {key[5:].replace("_", "-").lower(): value
                   for key, value in environ.items() if key.startswith("HTTP_")}
        route = None
        if self.route_template is not None:
            try:
                route = self.route_template(environ)
            except Exception:
                route = None
        route = _bounded_route(route)
        method = _bounded_method(environ.get("REQUEST_METHOD", "GET"))
        context = extract(carrier=carrier)
        started = time.monotonic()
        status_holder = {"status": 500}

        def traced_start_response(status, headers, exc_info=None):
            status_holder["status"] = int(status.split(" ", 1)[0])
            return start_response(status, headers, exc_info)

        span = _tracer().start_span(
            f"{method} {route}", context=context, kind=SpanKind.SERVER,
            attributes={"http.request.method": _bounded_method(method), "http.route": route})
        from opentelemetry.trace import use_span
        with use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False):
            try:
                iterable = self.app(environ, traced_start_response)
            except BaseException as exc:
                _finish_http(span, self.namespace, route, method, status_holder, started, exc)
                raise
        return _ClosingWSGIIterable(span, iterable, lambda error=None: _finish_http(
            span, self.namespace, route, method, status_holder, started, error))


def _finish_http(span, namespace, route, method, status_holder, started, error=None):
    try:
        if error is not None or int(status_holder["status"]) >= 500:
            if error is not None:
                span.set_attribute("error.type", type(error).__name__)
            span.set_status(Status(StatusCode.ERROR))
        span.set_attribute("http.response.status_code", status_holder["status"])
        ctx = span.get_span_context()
        request_metrics(namespace).observe(route, _bounded_method(method), status_holder["status"],
            time.monotonic() - started, format(ctx.trace_id, "032x") if ctx.is_valid else None)
    except Exception:
        pass
    finally:
        try:
            span.end()
        except Exception:
            pass


class _ClosingWSGIIterable:
    def __init__(self, span, iterable, finish):
        self.span, self.iterable, self.finish = span, iterable, finish
        self.closed = False

    def __iter__(self):
        from opentelemetry.trace import use_span
        try:
            with use_span(self.span, record_exception=False, set_status_on_exception=False):
                iterator = iter(self.iterable)
            while True:
                with use_span(self.span, record_exception=False, set_status_on_exception=False):
                    try:
                        part = next(iterator)
                    except StopIteration:
                        break
                yield part
        except BaseException as exc:
            self.close(exc)
            raise
        else:
            self.close()

    def close(self, error=None):
        if self.closed:
            return
        self.closed = True
        close_error = None
        try:
            close = getattr(self.iterable, "close", None)
            if close:
                from opentelemetry.trace import use_span
                with use_span(self.span, record_exception=False, set_status_on_exception=False):
                    close()
        except BaseException as exc:
            close_error = exc
            if error is None:
                raise
        finally:
            self.finish(error or close_error)


class TracingASGIMiddleware:
    """ASGI wrapper with the same bounded contract as the WSGI middleware."""

    def __init__(self, app, namespace: str, route_template=None):
        self.app = app
        self.namespace = namespace
        self.route_template = route_template

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        extract = TraceContextTextMapPropagator().extract
        carrier = {key.decode("latin-1").lower(): value.decode("latin-1")
                   for key, value in scope.get("headers", [])}
        route = None
        if self.route_template is not None:
            try:
                route = self.route_template(scope)
            except Exception:
                route = None
        route = _bounded_route(route)
        method = _bounded_method(scope.get("method", "GET"))
        context = extract(carrier=carrier)
        started = time.monotonic()
        status_holder = {"status": 500}

        async def traced_send(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = message.get("status", 500)
            await send(message)

        span = _tracer().start_span(
                f"{method} {route}", context=context, kind=SpanKind.SERVER,
                attributes={"http.request.method": _bounded_method(method), "http.route": route})
        error = None
        with trace.use_span(span, record_exception=False, set_status_on_exception=False):
            try:
                await self.app(scope, receive, traced_send)
            except BaseException as exc:
                error = exc
                raise
            finally:
                _finish_http(span, self.namespace, route, method, status_holder, started, error)


# --- tool execution capture -------------------------------------------------------

_DEFAULT_ADAPTER_PATH = (
    __file__.rsplit("/", 2)[0] + "/llm-payloads/staged/litellm-integration/llm_payload_capture.py"
)


class ToolCapture:
    """Schema-v1 tool payload capture reusing the VFO-73 CaptureCore.

    Redaction, bounded queues, retry age and counters come from the reviewed
    adapter; this class only builds the tool section of the payload. When the
    adapter is missing or capture is not configured, the core is explicitly
    disabled and every call returns ``("disabled", payload_id)`` without
    touching spans.
    """

    def __init__(self, adapter_path: str | None = None, env=None):
        env = os.environ if env is None else env
        path = env.get("LLM_PAYLOAD_ADAPTER_PATH") or adapter_path or _DEFAULT_ADAPTER_PATH
        self.module = None
        self.core = None
        if not current_handle().enabled:
            return
        try:
            spec = importlib.util.spec_from_file_location("llm_payload_capture", path)
            module = importlib.util.module_from_spec(spec)
            module.CORE_ONLY = True
            spec.loader.exec_module(module)
            self.module = module
            self.core = module._build_core(module.CaptureConfig(env=env))
        except FileNotFoundError:
            logger.error("event=tool_capture outcome=disabled reason=adapter_missing")
        except Exception as exc:
            logger.error("event=tool_capture outcome=disabled reason=%s", type(exc).__name__)

    @property
    def enabled(self) -> bool:
        return self.core is not None and self.core._uploader is not None

    def capture(self, *, tool_name: str, arguments, result, error=None,
                source: dict | None = None, tool_call_id=None) -> tuple[str, str]:
        if not current_handle().enabled or self.module is None or self.core is None:
            return "disabled", "-"
        module = self.module
        trace_id, span_id, span = module._otel_context()
        payload_id = module.uuid.uuid4().hex
        payload = {
            "schema_version": module.SCHEMA_VERSION,
            "payload_id": payload_id,
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": source or self.core.config.service_identity,
            "correlation": {"trace_id": trace_id, "span_id": span_id,
                            "request_id": None, "litellm_call_id": None,
                            "tool_call_ids": [str(tool_call_id)] if tool_call_id else []},
            "request": {"tool": tool_name, "arguments": arguments},
            "response": {"result": result},
            # Exception messages may contain request/response bodies or
            # credentials: only the type name is ever stored.
            "error": None if error is None else {"type": type(error).__name__},
            "status": "failure" if error is not None else "success",
            "_span": span,
        }
        try:
            return self.core.submit_async(payload)
        except BaseException:
            # Telemetry is observational: even adapter bugs and cancellation
            # must not replace the application's tool result or exception.
            return "dropped", payload_id


_tool_capture: ToolCapture | None = None
_tool_capture_lock = threading.Lock()


def tool_capture() -> ToolCapture:
    global _tool_capture
    with _tool_capture_lock:
        if _tool_capture is None:
            _tool_capture = ToolCapture()
        return _tool_capture


class _ToolExecution:
    def __init__(self, name, arguments, capture, tool_call_id=None):
        self.name = name
        self.arguments = arguments
        self.result = None
        self.tool_call_id = tool_call_id
        self._capture = capture
        self._done = False

    def set_result(self, result) -> None:
        self.result = result

    def _finish(self, error) -> None:
        if self._done:
            return
        self._done = True
        if not current_handle().enabled:
            return
        try:
            self._capture.capture(tool_name=self.name, arguments=self.arguments,
                                  result=self.result, error=error,
                                  tool_call_id=self.tool_call_id)
        except BaseException:
            pass


@contextlib.contextmanager
def tool_execution(name: str, arguments=None, *, capture: ToolCapture | None = None,
                   parent_context=None, tool_call_id=None):
    """Parent-child span for one actual tool execution outside the proxy.

    Span attributes stay bounded and content-free (``tool.name``,
    ``tool.status``, ``error.type``). Full redacted arguments/results go to
    the payload pipeline; the span receives only ``llm.payload.ref`` /
    ``llm.payload.status`` from the shared core.
    """
    capture = capture or tool_capture()
    with _tracer().start_as_current_span(
            f"tool.execute {name}", context=parent_context,
            attributes={"tool.name": name}, record_exception=False,
            set_status_on_exception=False) as span:
        execution = _ToolExecution(name, arguments, capture, tool_call_id=tool_call_id)
        try:
            yield execution
        except BaseException as exc:
            span.set_attribute("tool.status", "cancelled" if _is_cancelled(exc) else "error")
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, "tool_error"))
            execution._finish(error=exc)
            raise
        else:
            span.set_attribute("tool.status", "ok")
            execution._finish(error=None)


def _is_cancelled(exc: BaseException) -> bool:
    import asyncio
    return isinstance(exc, asyncio.CancelledError)
