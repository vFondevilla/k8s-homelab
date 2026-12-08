"""VFO-15 LiteLLM OTel trace canary callback.

The pinned proxy image (ghcr.io/berriai/litellm-non_root:v1.96.2, the
litellm 1.96.2 ``proxy-runtime`` pin: opentelemetry-api/sdk/exporter 1.28.0,
semantic-conventions 0.49b0) ships the native legacy OpenTelemetry callback at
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
        super().__init__(config=config, **kwargs)

        exporter = self.config.exporter
        if not hasattr(exporter, "export"):
            # Reject console export (not private), gRPC (contract is HTTP)
            # and a missing endpoint (the SDK would silently default to
            # localhost). An injected exporter instance is a test hook.
            if exporter not in _ACCEPTED_EXPORTERS or not self.config.endpoint:
                raise RuntimeError(
                    "the canary requires OTEL_EXPORTER_OTLP_PROTOCOL="
                    "http/protobuf with an explicit OTEL_EXPORTER_OTLP_ENDPOINT"
                )
            if not str(self.config.endpoint).startswith(("http://", "https://")):
                raise RuntimeError("the canary OTLP endpoint must be an http(s) URL")

        _LOGGER.info(
            "event=canary_otel_init status=active exporter=%s endpoint=%s "
            "capture=NO_CONTENT events=disabled otel_metrics=disabled "
            "tracestate_propagation=enabled",
            exporter if isinstance(exporter, str) else type(exporter).__name__,
            self.config.endpoint,
        )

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