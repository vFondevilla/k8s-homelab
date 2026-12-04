"""lab-telemetry: opt-in OpenTelemetry + payload capture for the Hermes agent (VFO-74).

Verified against hermes-agent @ 17c691fd7b95c605639c41a37aeb86be576ac7a5 using the
supported plugin surface only (no core edits):

- ``llm_request`` middleware starts one ``llm.call`` span per provider API
  request and injects W3C ``traceparent``/``tracestate`` into ``extra_headers``
  so an upstream LiteLLM proxy joins the same trace.
- ``post_api_request`` ends that span with client-observed duration, TTFB,
  finish reason and token usage (never prompt/response content).
- ``api_request_error`` ends it with ``error.type`` and status code only —
  provider error messages can embed request bodies and are never stored.
- ``post_tool_call`` (the core's every-tool terminal observer) creates the
  ``tool.execute`` child span with the core's own status/error_type/duration
  and submits full redacted arguments/results through the VFO-73
  ``CaptureCore`` (opaque ``llm.payload.ref`` on the span; content never
  enters span attributes or logs).
- ``on_session_end`` closes the per-turn root span.

Everything is bounded and fail-open: a telemetry error can never change tool
results or agent behavior, and no callback blocks on network I/O. Disabled
unless ``LAB_OTEL_ENABLED=true``.

Deployment composes two reviewed files by path (no vendored copies):
``LAB_APP_TELEMETRY_PATH`` -> ``app_telemetry.py`` (this repo) and
``LLM_PAYLOAD_ADAPTER_PATH`` -> ``llm_payload_capture.py`` (VFO-73 PR).
"""

from __future__ import annotations

import atexit
import importlib.util
import logging
import os
import threading
import time
from collections import OrderedDict

logger = logging.getLogger("lab_telemetry")

_MAX_TURNS = 64
_MAX_LLM_SPANS = 256
_TURN_TTL_SECONDS = 300.0
_LLM_TTL_SECONDS = 300.0


def _load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Hub:
    """Bounded span bookkeeping keyed by Hermes call ids."""

    def __init__(self, telemetry, adapter, core):
        self.telemetry = telemetry
        self.adapter = adapter
        self.core = core
        try:
            self.metrics = telemetry.request_metrics("hermes_agent")
        except Exception:
            self.metrics = None
        self.lock = threading.Lock()
        self.turns: OrderedDict = OrderedDict()
        self.llm_spans: OrderedDict = OrderedDict()

    # -- bounded registries ----------------------------------------------------

    def _turn_span(self, session_id: str, turn_id: str):
        key = (session_id, turn_id)
        now = time.monotonic()
        with self.lock:
            entry = self.turns.get(key)
            if entry is not None:
                self.turns[key] = (entry[0], now)
                self.turns.move_to_end(key)
                return entry[0]
            # A different Hermes turn in the same session is the real
            # completion boundary for the preceding turn (tool requests within
            # one turn share turn_id). Expired spans still retain parent ids.
            completed = [old_key for old_key in self.turns
                         if old_key[0] == session_id and old_key[1] != turn_id]
            for old_key in completed:
                old_span, _ = self.turns.pop(old_key)
                self._end_quietly(old_span)
            while self.turns and (len(self.turns) >= _MAX_TURNS
                                  or now - next(iter(self.turns.values()))[1] > _TURN_TTL_SECONDS):
                _, (span, _) = self.turns.popitem(last=False)
                self._end_quietly(span)
            # Expire idle request contexts by span completion/arrival time, not
            # span start time. Ended SpanContext remains usable for later tools.
            for request_id, (span, touched) in list(self.llm_spans.items()):
                if now - touched > _LLM_TTL_SECONDS:
                    self.llm_spans.pop(request_id, None)
                    self._end_quietly(span)
            span = self.telemetry.current_handle().tracer.start_span(
                "hermes.turn", attributes={"hermes.turn_id": turn_id,
                                           "hermes.session_id": session_id})
            self.turns[key] = (span, now)
            return span

    def _put_llm(self, api_request_id: str, span) -> None:
        with self.lock:
            self.llm_spans[api_request_id] = (span, time.monotonic())
            while len(self.llm_spans) > _MAX_LLM_SPANS:
                _, (evicted, _) = self.llm_spans.popitem(last=False)
                self._end_quietly(evicted)

    def _pop_llm(self, api_request_id: str):
        # Hermes emits post_api_request before it executes the returned tool
        # calls. Keep the ended span's context until the bounded TTL/eviction
        # so those later tool spans retain their real request parent.
        with self.lock:
            entry = self.llm_spans.get(api_request_id)
            if entry is None:
                return None
            self.llm_spans[api_request_id] = (entry[0], time.monotonic())
            self.llm_spans.move_to_end(api_request_id)
            return entry[0]

    def _llm_context(self, api_request_id: str | None):
        if not api_request_id:
            return None
        span = self._pop_llm(api_request_id)
        if span is None:
            return None
        from opentelemetry.trace import set_span_in_context
        return set_span_in_context(span)

    @staticmethod
    def _end_quietly(span) -> None:
        try:
            if span.is_recording():
                span.end()
        except Exception:
            pass

    # -- middleware / hooks ------------------------------------------------------

    def llm_request_middleware(self, request=None, *, api_request_id=None, turn_id=None,
                               session_id="", model=None, provider=None, api_mode=None,
                               api_call_count=0, **_kwargs):
        try:
            if request is None or not api_request_id:
                return None
            parent = self._turn_span(session_id, turn_id or api_request_id)
            from opentelemetry.trace import set_span_in_context
            context = set_span_in_context(parent)
            span = self.telemetry.current_handle().tracer.start_span(
                "llm.call", context=context,
                attributes={"gen_ai.operation.name": "chat",
                            "gen_ai.request.model": model or "unknown",
                            "gen_ai.provider.name": provider or "unknown",
                            "hermes.api_mode": api_mode or "",
                            "hermes.api_call_count": int(api_call_count or 0)})
            self._put_llm(api_request_id, span)
            from opentelemetry.propagate import inject
            headers = dict(request.get("extra_headers") or {})
            inject(headers, context=set_span_in_context(span))
            updated = dict(request)
            updated["extra_headers"] = headers
            return {"request": updated, "source": "lab-telemetry"}
        except Exception:
            logger.debug("lab-telemetry llm_request middleware failed", exc_info=False)
            return None

    def on_post_api_request(self, *, api_request_id=None, api_duration=None,
                            first_chunk_at=None, started_at=None, finish_reason=None,
                            usage=None, response_model=None, **_kwargs):
        span = self._pop_llm(api_request_id)
        if span is None:
            return
        try:
            if api_duration is not None:
                span.set_attribute("llm.api.duration_seconds", float(api_duration))
            if first_chunk_at is not None and started_at is not None:
                span.set_attribute("llm.api.ttfb_seconds", float(first_chunk_at) - float(started_at))
            if finish_reason:
                span.set_attribute("gen_ai.response.finish_reason", str(finish_reason))
            if response_model:
                span.set_attribute("gen_ai.response.model", str(response_model))
            for attribute, key in (("gen_ai.usage.input_tokens", "prompt_tokens"),
                                   ("gen_ai.usage.output_tokens", "completion_tokens"),
                                   ("gen_ai.usage.cache_read_tokens", "cache_read_tokens")):
                value = (usage or {}).get(key)
                if isinstance(value, int):
                    span.set_attribute(attribute, value)
        finally:
            self._observe("llm", 200, api_duration, span)
            self._end_quietly(span)

    def on_api_request_error(self, *, api_request_id=None, status_code=None, error=None,
                             retryable=None, **_kwargs):
        span = self._pop_llm(api_request_id)
        if span is None:
            return
        try:
            # error["message"] may embed request content: type name only.
            span.set_attribute("error.type", str((error or {}).get("type") or "unknown"))
            if status_code:
                span.set_attribute("http.response.status_code", int(status_code))
            if retryable is not None:
                span.set_attribute("llm.api.retryable", bool(retryable))
            from opentelemetry.trace import Status, StatusCode
            span.set_status(Status(StatusCode.ERROR, "api_error"))
        finally:
            self._observe("llm", status_code or 500, None, span)
            self._end_quietly(span)

    def on_post_tool_call(self, *, tool_name=None, args=None, result=None,
                          tool_call_id=None, api_request_id=None, turn_id=None,
                          session_id="", duration_ms=0, status=None,
                          error_type=None, **_kwargs):
        try:
            from opentelemetry.trace import set_span_in_context
            tracer = self.telemetry.current_handle().tracer
            context = self._llm_context(api_request_id)
            parent_kind = "llm_call" if context is not None else "turn"
            if context is None:
                parent = self._turn_span(session_id, turn_id or "unknown")
                context = set_span_in_context(parent)
            duration_s = max(0.0, float(duration_ms or 0)) / 1000.0
            start_time_ns = time.time_ns() - int(duration_s * 1e9)
            span = tracer.start_span(
                f"tool.execute {tool_name}", context=context, start_time=start_time_ns,
                attributes={"tool.name": str(tool_name),
                            "tool.status": str(status or "ok"),
                            "lab.telemetry.parent": parent_kind})
            if error_type:
                span.set_attribute("error.type", str(error_type))
            ctx = span.get_span_context()
            self._observe("tool", 500 if error_type else 200,
                          max(0.0, float(duration_ms or 0)) / 1000.0, span)
            payload = self._tool_payload(
                tool_name=tool_name, args=args, result=result, error_type=error_type,
                tool_call_id=tool_call_id, span=span, span_ctx=ctx)
            self._end_quietly(span)
        except Exception:
            logger.debug("lab-telemetry post_tool_call failed", exc_info=False)

    def _observe(self, route, status, seconds, span):
        if self.metrics is None:
            return
        try:
            context = span.get_span_context()
            self.metrics.observe(route, "POST", int(status), max(0.0, float(seconds or 0)),
                format(context.trace_id, "032x") if context.is_valid else None)
        except Exception:
            pass

    def _tool_payload(self, *, tool_name, args, result, error_type, tool_call_id, span, span_ctx):
        if self.core is None or self.adapter is None:
            return None
        adapter = self.adapter
        payload = {
            "schema_version": adapter.SCHEMA_VERSION,
            "payload_id": adapter.uuid.uuid4().hex,
            "captured_at": self.telemetry.datetime.now(self.telemetry.timezone.utc).isoformat(
                timespec="seconds"),
            "source": self.core.config.service_identity,
            "correlation": {
                "trace_id": format(span_ctx.trace_id, "032x"),
                "span_id": format(span_ctx.span_id, "016x"),
                "request_id": None,
                "litellm_call_id": None,
                "tool_call_ids": [str(tool_call_id)] if tool_call_id else [],
            },
            "request": {"tool": str(tool_name), "arguments": args},
            "response": {"result": result},
            # The core's own error_type is already a type name; messages never
            # reach this payload.
            "error": None if error_type is None else {"type": str(error_type)},
            "status": "failure" if error_type else "success",
            "_span": span,
        }
        self.core.submit_async(payload)
        return payload

    def on_session_end(self, *, session_id=None, **_kwargs):
        with self.lock:
            stale = [key for key in self.turns if not session_id or key[0] == session_id]
            evicted = [self.turns.pop(key) for key in stale]
        for span, _ in evicted:
            self._end_quietly(span)

    def shutdown(self) -> None:
        self.on_session_end()
        with self.lock:
            spans = [span for span, _ in self.llm_spans.values()]
            self.llm_spans.clear()
        for span in spans:
            self._end_quietly(span)
        if self.core is not None:
            try:
                self.core.drain(timeout=2.0)
            except BaseException:
                pass


_hub: _Hub | None = None


def register(ctx) -> None:
    global _hub
    if not str(os.environ.get("LAB_OTEL_ENABLED", "")).lower() in ("1", "true", "yes", "on"):
        return
    telemetry_path = os.environ.get("LAB_APP_TELEMETRY_PATH", "")
    adapter_path = os.environ.get("LLM_PAYLOAD_ADAPTER_PATH", "")
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "")
    from urllib.parse import urlparse
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or parsed.path != "/v1/traces" or not parsed.hostname:
        logger.error("event=lab_telemetry outcome=disabled reason=invalid_remote_otlp_endpoint")
        return
    if os.environ.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "http/protobuf") != "http/protobuf":
        logger.error("event=lab_telemetry outcome=disabled reason=invalid_remote_otlp_protocol")
        return
    telemetry = _load_module("app_telemetry", telemetry_path)
    handle = telemetry.configure(
        service_name=os.environ.get("LAB_OTEL_SERVICE_NAME", "hermes-agent"),
        service_version=os.environ.get("LAB_OTEL_SERVICE_VERSION", "unknown"))
    if not handle.enabled:
        return
    adapter = None
    core = None
    try:
        adapter = _load_module("llm_payload_capture", adapter_path)
        core = adapter._build_core(adapter.CaptureConfig())
    except Exception:
        logger.error("event=lab_telemetry outcome=payload_capture_disabled")
    _hub = _Hub(telemetry, adapter, core)
    ctx.register_middleware("llm_request", _hub.llm_request_middleware)
    ctx.register_hook("post_api_request", _hub.on_post_api_request)
    ctx.register_hook("api_request_error", _hub.on_api_request_error)
    ctx.register_hook("post_tool_call", _hub.on_post_tool_call)
    ctx.register_hook("on_session_end", _hub.on_session_end)
    # General Hermes plugins have no shutdown hook; process exit is the
    # supported lifecycle boundary. drain() itself is deadline bounded.
    atexit.register(_hub.shutdown)
    telemetry.correlate_logs("lab_telemetry")
    logger.info("event=lab_telemetry outcome=registered payload_capture=%s",
                "enabled" if (core and core._uploader) else "disabled")
