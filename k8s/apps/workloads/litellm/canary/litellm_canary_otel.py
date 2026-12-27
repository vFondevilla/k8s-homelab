"""VFO-15 LiteLLM OTel trace canary callback.

The unified LiteLLM 1.115.1 image (OpenTelemetry SDK/exporter 1.45.2,
semantic conventions 0.66b2) ships the native OpenTelemetry callback at
``litellm/integrations/opentelemetry.py``. This module subclasses that native
logger and pins the VFO-15 canary contract on top of it. It is mounted at
``/app/litellm_canary_otel.py`` and registered from the canary config as
``litellm_canary_otel.proxy_handler_instance`` (the same dotted-path resolution
the VFO-73 payload callback uses).

Contract enforced here:

- Trace-only OTLP/HTTP export to the explicit ``OTEL_EXPORTER_OTLP_ENDPOINT``
  (the management gateway receiver). Console export, gRPC and a missing
  endpoint are rejected at construction; the exporter destination is fixed at
  init and the native base never enables per-request dynamic destination or
  credential overrides (its ``construct_dynamic_otel_headers``/
  ``construct_dynamic_otel_config`` return None and this subclass does not
  override them).
- The traced parent follows the real incoming W3C ``traceparent`` **and**
  ``tracestate``. The native legacy path extracts ``traceparent`` only; both
  extraction points are overridden to carry ``tracestate`` as well. Malformed
  headers fall back to a fresh root trace instead of failing the request.
- No body, event or exception leakage: message-content capture is pinned to
  ``NO_CONTENT``, OTel log events and OTel metrics are disabled (native
  Prometheus stays the only metrics owner), exception events, exception
  messages, stack traces and service error strings are dropped, and a
  last-resort attribute deny list blocks content-shaped keys.
- Status-only logging at normal level: one INFO line at init and, on internal
  errors, the exception type name only. Raw request/response data is never
  logged or debug-logged, including on failure paths. Never set
  ``DEBUG_OTEL`` or LiteLLM debug logging on this workload.

The canary runs one replica with master-key authentication only and no
database; see the component README for mounts, environment and rollback.
"""

from __future__ import annotations

import logging
import re

from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig

_LOGGER = logging.getLogger("litellm_canary_otel")

# Fail fast if an image bump moves the native legacy callback this module
# subclasses, instead of silently drifting from the contract above.
_REQUIRED_BASE_ANCHORS = (
    "get_traceparent_from_header",
    "_get_span_context",
    "_record_exception_on_span",
    "safe_set_attribute",
)
for _anchor in _REQUIRED_BASE_ANCHORS:
    if not hasattr(OpenTelemetry, _anchor):
        raise RuntimeError(
            "litellm OpenTelemetry base is missing " + _anchor
            + "; the VFO-15 canary contract no longer matches the image"
        )

# Attribute keys that must never leave the canary process. The exact set
# covers the native failure-path texts (the "exception" attribute on the
# failed-request span, the service-hook "error" string, and the structured
# error message/stack-trace keys) plus the client-header metadata surface
# (custom x- headers can carry credentials). The pattern is a last-resort
# backstop for content-shaped keys (including client metadata promoted as
# metadata.<key>); message-content span attributes are additionally gated
# off by the pinned NO_CONTENT capture mode. Client-explicit operational
# metadata parameters (metadata.requester_metadata,
# metadata.spend_logs_metadata) remain the documented LiteLLM surfaces and
# stay trusted-client-only; the gateway redaction is the second boundary.
_DENIED_ATTRIBUTES = frozenset(
    {
        "exception",
        "error",
        "error.message",
        "error.stack_trace",
        "guardrail_response",
        "metadata.requester_custom_headers",
    }
)
_DENIED_ATTRIBUTE_PATTERN = re.compile(
    r"(?i).*(?:prompt|completion|completions|messages|content"
    r"|request\.body|response\.body|\.body)$"
)

# The only accepted native exporter selections for this canary.
_ACCEPTED_EXPORTERS = ("otlp_http", "http/protobuf")


def _lookup_header(headers, name: str):
    """Case-insensitive header lookup; returns None when absent."""
    if not headers:
        return None
    try:
        value = headers.get(name)
    except AttributeError:
        return None
    if value is not None:
        return value
    lowered = name.lower()
    try:
        items = headers.items()
    except AttributeError:
        return None
    for key, candidate in items:
        if isinstance(key, str) and key.lower() == lowered:
            return candidate
    return None


# Take a new SDK snapshot at the exporter boundary. Native code sometimes
# sets attributes directly, bypassing CustomLogger.safe_set_attribute.
class CanarySpanExporter:
    def __init__(self, delegate):
        self.delegate = delegate

    @staticmethod
    def snapshot(span):
        from opentelemetry.sdk.trace import ReadableSpan
        from opentelemetry.trace import Status

        attributes = {}
        for key, value in (span.attributes or {}).items():
            if key == "llm.payload.ref" and re.fullmatch(r"[a-f0-9]{32}", str(value)):
                attributes[key] = value
            elif key == "llm.payload.status" and value in ("pending", "available", "failed"):
                attributes[key] = value
            elif key in ("gen_ai.request.model", "gen_ai.response.model") and value in (
                "halogen-qwen3.8-flash-next", "qwen4-35b-a3b-fp8",
                "openai/halogen-qwen3.8-flash-next", "openai/qwen4-35b-a3b-fp8",
                "local/Qwen3.8-Flash-Next", "local/Qwen4-35B-A3B-FP8",
            ):
                attributes[key] = value
            elif key in ("gen_ai.system", "gen_ai.provider.name", "error.llm_provider") and value == "openai":
                attributes[key] = value
            elif key in ("gen_ai.operation.name", "llm.request.type") and value in ("chat", "completion", "acompletion"):
                attributes[key] = value
            elif key == "error.type" and re.fullmatch(r"[A-Za-z]{1,60}(Error|Exception)", str(value)):
                attributes[key] = value
            elif key in ("http.response.status_code", "error.code") and re.fullmatch(r"[1-5][0-9]{2}", str(value)):
                attributes[key] = int(value)
            elif isinstance(value, (int, float)) and key in (
                "llm.is_streaming", "llm.usage.total_tokens", "gen_ai.usage.prompt_tokens",
                "gen_ai.usage.completion_tokens", "gen_ai.usage.total_tokens",
                "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
                "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_creation.input_tokens",
                "gen_ai.request.max_tokens", "gen_ai.request.temperature", "gen_ai.request.top_p",
            ):
                attributes[key] = value
        names = ("litellm_request", "Received Proxy Server Request", "llm.payload.capture", "raw_gen_ai_request")
        return ReadableSpan(
            name=span.name if span.name in names else "litellm.operation",
            context=span.context, parent=span.parent, resource=span.resource,
            kind=span.kind, start_time=span.start_time, end_time=span.end_time,
            status=Status(span.status.status_code), attributes=attributes,
            instrumentation_scope=span.instrumentation_scope,
        )

    def export(self, spans):
        import time
        from opentelemetry.sdk.trace.export import SpanExportResult

        oldest = time.time_ns() - 300 * 10**9
        fresh = [self.snapshot(span) for span in spans if span.end_time and span.end_time >= oldest]
        return self.delegate.export(fresh) if fresh else SpanExportResult.SUCCESS

    def shutdown(self):
        return self.delegate.shutdown()

    def force_flush(self, timeout_millis=30000):
        return self.delegate.force_flush(timeout_millis)


class CanaryOpenTelemetry(OpenTelemetry):
    """Native legacy OTel logger pinned to the VFO-15 canary contract."""

    def __init__(self, **kwargs):
        config = kwargs.pop("config", None)
        if config is None:
            config = OpenTelemetryConfig.from_env()
        # Pin the privacy and capability contract regardless of environment:
        # no prompt/response bodies, no OTel log events, no OTel metrics
        # (native Prometheus remains the sole metrics owner), and inbound
        # trace context is always honoured.
        config.capture_message_content = "NO_CONTENT"
        config.enable_events = False
        config.enable_metrics = False
        config.ignore_context_propagation = False
        exporter = config.exporter
        if not hasattr(exporter, "export"):
            # Reject console export (not private), gRPC (contract is HTTP)
            # and a missing endpoint (the SDK would silently default to
            # localhost). An injected exporter instance is a test hook.
            if exporter not in _ACCEPTED_EXPORTERS or not config.endpoint:
                raise RuntimeError(
                    "the canary requires OTEL_EXPORTER_OTLP_PROTOCOL="
                    "http/protobuf with an explicit OTEL_EXPORTER_OTLP_ENDPOINT"
                )
            if not str(config.endpoint).startswith(("http://", "https://")):
                raise RuntimeError("the canary OTLP endpoint must be an http(s) URL")

        super().__init__(config=config, **kwargs)
        _LOGGER.info(
            "event=canary_otel_init status=active exporter=%s endpoint=%s "
            "capture=NO_CONTENT events=disabled otel_metrics=disabled "
            "tracestate_propagation=enabled",
            exporter if isinstance(exporter, str) else type(exporter).__name__,
            self.config.endpoint,
        )

    def _get_span_processor(self, dynamic_headers=None, config_override=None):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

        # SDK 1.45 exposes a read-only batch exporter. Wrap before construction,
        # keeping request-supplied destinations and credentials out of this path.
        if hasattr(self.OTEL_EXPORTER, "export"):
            return SimpleSpanProcessor(CanarySpanExporter(self.OTEL_EXPORTER))
        exporter = OTLPSpanExporter(
            endpoint=self._normalize_otel_endpoint(self.OTEL_ENDPOINT, "traces"),
            headers=self._get_headers_dictionary(self.OTEL_HEADERS),
        )
        return BatchSpanProcessor(CanarySpanExporter(exporter))

    def get_traceparent_from_header(self, headers):
        """Parent context for the proxy SERVER span.

        Follows the real incoming W3C trace context: ``traceparent`` and
        ``tracestate``. The native implementation carries ``traceparent``
        only. Returns None (fresh root trace) when no valid parent is present.
        """
        traceparent = _lookup_header(headers, "traceparent")
        if traceparent is None:
            return None

        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        carrier = {"traceparent": traceparent}
        tracestate = _lookup_header(headers, "tracestate")
        if tracestate is not None:
            carrier["tracestate"] = tracestate
        return TraceContextTextMapPropagator().extract(carrier=carrier)

    def _get_span_context(self, kwargs, default_span=None):
        """Child-span parent resolution, faithful to the native priorities.

        Priority 1 (explicit proxy SERVER span from metadata) and priorities
        3/4 (ambient span / fresh root) are unchanged. The priority-2 inbound
        header fallback additionally carries ``tracestate``.
        """
        from opentelemetry import context, trace
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        litellm_params = kwargs.get("litellm_params", {}) or {}
        proxy_server_request = litellm_params.get("proxy_server_request", {}) or {}
        headers = proxy_server_request.get("headers", {}) or {}
        traceparent = _lookup_header(headers, "traceparent")
        _metadata = litellm_params.get("metadata", {}) or {}
        parent_otel_span = _metadata.get("litellm_parent_otel_span", None)

        # Fallback route metadata (e.g. /v1/messages) stores the proxy
        # metadata under a different key.
        if parent_otel_span is None:
            _litellm_metadata = litellm_params.get("litellm_metadata", {}) or {}
            parent_otel_span = _litellm_metadata.get("litellm_parent_otel_span", None)

        # Priority 1: explicit parent span from metadata.
        if parent_otel_span is not None:
            return trace.set_span_in_context(parent_otel_span), None

        # Priority 2: inbound W3C trace context, traceparent and tracestate.
        if traceparent is not None:
            carrier = {"traceparent": traceparent}
            tracestate = _lookup_header(headers, "tracestate")
            if tracestate is not None:
                carrier["tracestate"] = tracestate
            return TraceContextTextMapPropagator().extract(carrier=carrier), None

        # Priority 3: active span from global context.
        try:
            current_span = trace.get_current_span()
            if current_span is not None:
                span_context = current_span.get_span_context()
                if span_context.is_valid:
                    return context.get_current(), current_span
        except Exception:
            pass

        # Priority 4: no parent context; the span starts its own root trace.
        return None, None

    def safe_set_attribute(self, span, key: str, value):
        """Drop content-shaped and exception-text attributes before they can
        reach the exporter. Bounded operational attributes are unaffected."""
        if key in _DENIED_ATTRIBUTES or _DENIED_ATTRIBUTE_PATTERN.search(key):
            return
        super().safe_set_attribute(span, key, value)

    def _record_exception_on_span(self, span, kwargs):
        """Record bounded error identity only.

        Keeps ``error.code``, ``http.response.status_code``, ``error.type``
        (exception class name) and ``error.llm_provider``. Deliberately drops
        the native ``span.record_exception`` event, ``error.message``,
        ``error.stack_trace`` and the raw ``error_str`` fallback: provider
        error text can echo request content or credentials.
        """
        try:
            standard_logging_payload = kwargs.get("standard_logging_object")
            if not isinstance(standard_logging_payload, dict):
                return
            error_information = standard_logging_payload.get("error_information")
            if not isinstance(error_information, dict):
                return

            error_code = error_information.get("error_code")
            if error_code:
                self.safe_set_attribute(span=span, key="error.code", value=error_code)
                try:
                    self.safe_set_attribute(
                        span=span,
                        key="http.response.status_code",
                        value=int(error_code),
                    )
                except (ValueError, TypeError):
                    pass
            error_class = error_information.get("error_class")
            if error_class:
                self.safe_set_attribute(span=span, key="error.type", value=error_class)
            llm_provider = error_information.get("llm_provider")
            if llm_provider:
                self.safe_set_attribute(
                    span=span, key="error.llm_provider", value=llm_provider
                )
        except Exception as exc:
            # Status-only: the exception type name, never its message or the
            # request/response it relates to.
            _LOGGER.warning(
                "event=canary_otel_error_attr_skipped reason=%s", type(exc).__name__
            )


proxy_handler_instance = CanaryOpenTelemetry()
