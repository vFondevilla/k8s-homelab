"""LiteLLM payload capture adapter for the private LLM payload store (VFO-73).

Mounted into the LiteLLM proxy as a custom callback module and referenced from
the proxy config as ``callbacks: llm_payload_capture.proxy_handler_instance``.

Design contract (see ../../README.md):

- Full redacted prompts, responses and tool arguments/results are stored as
  schema-version-1 JSON objects in the dedicated Garage ``llm-payloads``
  bucket under opaque immutable keys (``<uuid4hex>.json``).
- Traces keep only ``llm.payload.ref`` (opaque id) and ``llm.payload.status``
  (pending/available/failed). No payload content in span attributes.
- Capture is asynchronous with a bounded in-memory queue. Capture failures,
  queue saturation and oversize admission rejections are explicit and
  observable in safe log lines; they never fail or block inference.
- One capture per failure event: LiteLLM 1.96.2 delivers a single proxy or
  router failure to both failure hooks of one Logging object; the paired
  delivery collapses to a single reference before any ref is allocated.
- No silent truncation: content is stored whole or explicitly rejected.
- Credential headers/fields are redacted before upload. Ordinary content is
  preserved verbatim.
- The object's S3 ``Last-Modified`` (set by Garage at upload) is the
  authoritative capture time for the reader's seven-day cutoff. The
  writer-supplied ``captured_at`` is informational only and cannot extend the
  access window.

The module imports cleanly without LiteLLM installed (core classes are used by
tests and by the VFO-74 tool-runner contract); the callback instance is only
registered when ``litellm`` is importable and configuration is present.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import sys
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime, timezone

SCHEMA_VERSION = 1
REDACTED = "[REDACTED]"

logger = logging.getLogger("llm_payload_capture")

# --- redaction -------------------------------------------------------------

# Field names whose values are always replaced, at any nesting depth.
_CREDENTIAL_KEY_RE = re.compile(
    r"(^|[-_])(authorization|proxy[-_]?authorization|api[-_]?key|"
    r"x[-_]?api[-_]?key|password|passwd|secret[-_]?access[-_]?key([-_]?id)?|"
    r"secret[-_]?key|secret|access[-_]?key([-_]?id)?|private[-_]?key|"
    r"client[-_]?secret|session[-_]?(id|token|key)|refresh[-_]?token|"
    r"access[-_]?token|id[-_]?token|set[-_]?cookie|cookie|token|signature|credentials?)([-_]|$)",
    re.IGNORECASE,
)

# Credential-shaped substrings inside string values. Deliberately conservative:
# documented limits in the README. Free-text secrets that do not match these
# shapes are NOT detected.
_SCRUB_PATTERNS = [
    # Failed streams may contain incomplete JSON arguments. Scrub recognizable
    # credential assignments even when the complete string cannot be parsed.
    (re.compile(r"""(?i)(["']?(?:password|passwd|api[-_]?key|secret[-_]access[-_]key|client[-_]secret|secret[-_]key|access[-_]token|refresh[-_]token|authorization|cookie)["']?[ \t]*[:=][ \t]*)(?:"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|[^\s,;}]+)"""), r'\1"[REDACTED]"'),
    # A Cookie header can contain several credentials separated by semicolons;
    # redact the entire header value, not just its first cookie/auth scheme.
    (re.compile(r"(?im)\b(authorization|proxy-authorization|x-api-key|x-goog-api-key|cookie|set-cookie)\b(\s*[:=][ \t]*)([^\r\n]+)"), r"\1\2" + REDACTED),
    (re.compile(r"\b(Bearer|Basic)[ \t]+[a-zA-Z0-9+/._\-=]+"), r"\1 " + REDACTED),
    (re.compile(r"(?i)\b(bearer|basic)\s+[a-z0-9+/._\-=]{8,}"), r"\1 " + REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{10,}"), REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"(?i)\b(authorization|proxy-authorization|x-api-key|x-goog-api-key|cookie|set-cookie)\b(\s*[:=]\s*)([^\s,;]+)"), r"\1\2" + REDACTED),
    (re.compile(r"(?i)\b(secret[-_]access[-_]key|client[-_]secret|secret[-_]key)\b(\s*[:=]\s*)([^\s,;]+)"), r"\1\2" + REDACTED),
]

_MAX_RECURSION_DEPTH = 32
_MAX_NODES = 100_000
_MAX_TEXT_BYTES = 8 * 1024 * 1024


def scrub_string(value: str) -> str:
    # Avoid whole-body case-insensitive regex scans: the C regex engine holds
    # the GIL and can stall inference even in a preparation thread. Locate
    # short literal prefixes with fast string searches, then match only there.
    lowered = value.lower()
    positions = set()
    for marker in ("authorization", "cookie", "password", "passwd", "api-key",
                   "api_key", "apikey", "x-api-key", "x-goog-api-key", "secret",
                   "client-secret", "client_secret", "access-token", "access_token",
                   "refresh-token", "refresh_token", "bearer", "basic", "sk-", "akia"):
        start = 0
        while True:
            pos = lowered.find(marker, start)
            if pos < 0:
                break
            positions.add(pos)
            if pos and value[pos - 1] in ('"', "'"):
                positions.add(pos - 1)
            if len(positions) > _MAX_NODES:
                raise ValueError("payload credential scan exceeds traversal budget")
            start = pos + len(marker)
    if not positions:
        return value
    result = []
    cursor = 0
    for pos in sorted(positions):
        if pos < cursor:
            continue
        matches = [(match, replacement) for pattern, replacement in _SCRUB_PATTERNS
                   if (match := pattern.match(value, pos)) is not None]
        if not matches:
            continue
        match, replacement = max(matches, key=lambda item: item[0].end())
        result.extend((value[cursor:pos], match.expand(replacement)))
        cursor = match.end()
    result.append(value[cursor:])
    return "".join(result)


def redact(value, _depth: int = 0, _budget=None, text_budget=_MAX_TEXT_BYTES):
    """Recursively redact credential-named fields and credential-shaped text.

    Ordinary (non-credential) content is returned unchanged.
    """
    if _budget is None:
        _budget = [_MAX_NODES, min(_MAX_TEXT_BYTES, text_budget)]
    _budget[0] -= 1
    if _budget[0] < 0:
        raise ValueError("payload structure exceeds traversal budget")
    if _depth > _MAX_RECURSION_DEPTH:
        raise ValueError("payload structure exceeds supported nesting depth")
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(key, str):
                if len(key) > _budget[1]:
                    raise ValueError("payload text exceeds capture work budget")
                _budget[1] -= len(key.encode("utf-8", "replace"))
                if _budget[1] < 0:
                    raise ValueError("payload text exceeds capture work budget")
            if isinstance(key, str) and _CREDENTIAL_KEY_RE.search(key.strip().lower()):
                out[key] = REDACTED
            else:
                out[key] = redact(item, _depth + 1, _budget)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth + 1, _budget) for item in value]
    if isinstance(value, str):
        if len(value) > _budget[1]:
            raise ValueError("payload text exceeds capture work budget")
        _budget[1] -= len(value.encode("utf-8", "replace"))
        if _budget[1] < 0:
            raise ValueError("payload text exceeds capture work budget")
        # JSON tool values remain structured at every admitted size. Skipping
        # parsing above a threshold (or after whitespace) would retain secrets.
        candidate = value.lstrip()
        if candidate[:1] in ("{", "[", '"'):
            try:
                parsed = json.loads(value)
            except RecursionError as exc:
                raise ValueError("payload structure exceeds supported nesting depth") from exc
            except ValueError:
                # Ordinary prose may start with a bracket. It still receives
                # credential-string scrubbing, without changing its formatting.
                pass
            else:
                cleaned = redact(parsed, _depth + 1, _budget, text_budget)
                # Preserve formatting of ordinary JSON when redaction made no
                # changes; serialization is necessary only for altered content.
                return value if cleaned == parsed else canonical_json(cleaned).decode("utf-8")
        return scrub_string(value)
    return value


# --- payload schema --------------------------------------------------------


def canonical_json(obj) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _otel_context():
    """Return (trace_id, span_id, span) from the active OTel span, if any."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        ctx = span.get_span_context()
        if ctx is not None and getattr(ctx, "is_valid", False):
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x"), span
    except Exception:  # pragma: no cover - otel absent or misconfigured
        pass
    return None, None, None


def _trace_context_from_kwargs(kwargs):
    """Resolve W3C correlation from the active span or explicit LiteLLM headers."""
    trace_id, span_id, span = _otel_context()
    if trace_id and span_id:
        try:
            if span is not None and not span.is_recording():
                from opentelemetry.context import Context
                from opentelemetry.trace import NonRecordingSpan, set_span_in_context
                return trace_id, span_id, None, set_span_in_context(
                    NonRecordingSpan(span.get_span_context()), Context())
        except Exception:
            pass
        return trace_id, span_id, span, None
    params = kwargs.get("litellm_params") or {}
    metadata = params.get("metadata") or params.get("litellm_metadata") or {}
    headers = metadata.get("headers") if isinstance(metadata, dict) else None
    additional = kwargs.get("additional_args") or {}
    headers = headers or kwargs.get("headers") or additional.get("complete_input_dict_headers") or {}
    traceparent = metadata.get("traceparent") if isinstance(metadata, dict) else None
    if not traceparent and isinstance(headers, dict):
        traceparent = next((v for k, v in headers.items() if str(k).lower() == "traceparent"), None)
    match = re.fullmatch(r"00-([0-9a-fA-F]{32})-([0-9a-fA-F]{16})-([0-9a-fA-F]{2})", str(traceparent or ""))
    if not match or int(match.group(1), 16) == 0 or int(match.group(2), 16) == 0:
        return None, None, None, None
    trace_id, span_id = match.group(1).lower(), match.group(2).lower()
    try:
        from opentelemetry.context import Context
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, TraceState, set_span_in_context

        remote = SpanContext(int(trace_id, 16), int(span_id, 16), True,
                             TraceFlags(int(match.group(3), 16)), TraceState())
        return trace_id, span_id, None, set_span_in_context(NonRecordingSpan(remote), Context())
    except Exception:
        return trace_id, span_id, None, None


def _set_span_attributes(span, ref: str, status: str, reason: str | None = None,
                         context=None, litellm_trace_id=None, fallback=False):
    recorded = False
    result = (None, None)
    try:
        if span is not None and span.is_recording():
            span.set_attribute("llm.payload.ref", ref)
            span.set_attribute("llm.payload.status", status)
            if reason:
                span.set_attribute("llm.payload.reject_reason", reason)
            if litellm_trace_id:
                span.set_attribute("litellm.trace_id", litellm_trace_id)
            recorded = True
            span_context = span.get_span_context()
            result = (format(span_context.trace_id, "032x"), format(span_context.span_id, "016x"))
    except Exception:  # pragma: no cover - never break inference on tracing
        pass
    if recorded:
        return result
    if context is None and not fallback:
        return result
    try:
        from opentelemetry import trace
        with trace.get_tracer("llm_payload_capture").start_as_current_span(
                "llm.payload.capture", context=context) as capture_span:
            capture_span.set_attribute("llm.payload.ref", ref)
            capture_span.set_attribute("llm.payload.status", status)
            if reason:
                capture_span.set_attribute("llm.payload.reject_reason", reason)
            if litellm_trace_id:
                capture_span.set_attribute("litellm.trace_id", litellm_trace_id)
            span_context = capture_span.get_span_context()
            result = (format(span_context.trace_id, "032x"), format(span_context.span_id, "016x"))
    except Exception:
        return result
    return result


def _to_plain(obj, _depth=0, _budget=None):
    """Best-effort conversion of SDK/pydantic response objects to plain data."""
    if _budget is None:
        _budget = [_MAX_NODES]
    _budget[0] -= 1
    if _budget[0] < 0 or _depth > _MAX_RECURSION_DEPTH:
        raise ValueError("payload structure exceeds supported traversal bounds")
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _to_plain(v, _depth + 1, _budget) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v, _depth + 1, _budget) for v in obj]
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        try:
            return _to_plain(model_dump(), _depth + 1, _budget)
        except Exception:
            pass
    to_dict = getattr(obj, "dict", None)
    if callable(to_dict):
        try:
            return _to_plain(to_dict(), _depth + 1, _budget)
        except Exception:
            pass
    raise TypeError("unsupported payload value type")


def _tool_call_ids(response_plain) -> list:
    ids = []
    choices = (response_plain or {}).get("choices") or []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message") or {}
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("id"):
                ids.append(str(call["id"]))
    return ids


def build_payload(kwargs, response_obj, error=None, source=None, payload_id=None,
                  trace_id=None, span_id=None, span=None, redact_values=True) -> dict:
    """Build a schema-version-1 payload object (already redacted)."""
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    litellm_params = kwargs.get("litellm_params") or {}
    metadata = litellm_params.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    active_trace, active_span, active_otel_span, _ = _trace_context_from_kwargs(kwargs)
    trace_id = trace_id or active_trace
    span_id = span_id or active_span
    span = span or active_otel_span
    request_id = metadata.get("request_id") or kwargs.get("request_id")
    call_id = kwargs.get("litellm_call_id")

    response_plain = _to_plain(response_obj)
    error_plain = None
    if error is not None:
        error_plain = {
            "type": type(error).__name__,
        }

    request_section = {
        "model": kwargs.get("model"),
        "messages": _to_plain(kwargs.get("messages")),
        "stream": bool(kwargs.get("stream")),
        "tools": _to_plain(kwargs.get("tools")),
        "params": _to_plain(
            {
                k: v
                for k, v in kwargs.items()
                if k
                in (
                    "temperature", "top_p", "max_tokens", "max_completion_tokens",
                    "response_format", "tool_choice", "stop", "user", "extra_body",
                )
            }
        ),
        "received_headers": _to_plain(
            metadata.get("headers") or kwargs.get("headers")
            or (kwargs.get("additional_args") or {}).get("complete_input_dict_headers")
        ),
    }

    payload = {
        "schema_version": SCHEMA_VERSION,
        "payload_id": payload_id or uuid.uuid4().hex,
        "captured_at": _utcnow_iso(),
        "source": source or {},
        "correlation": {
            "trace_id": trace_id,
            "span_id": span_id,
            "request_id": request_id,
            "litellm_call_id": str(call_id) if call_id else None,
            "litellm_trace_id": kwargs.get("litellm_trace_id") or litellm_params.get("litellm_trace_id"),
            "tool_call_ids": _tool_call_ids(response_plain),
        },
        "request": request_section,
        "response": response_plain,
        "error": error_plain,
        "status": "failure" if error is not None else "success",
    }
    if redact_values:
        payload = redact(payload)
    payload["_span"] = span  # non-serializable; popped by the capture core
    return payload


# --- capture core ----------------------------------------------------------


class CaptureConfig:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.enabled = env.get("LLM_PAYLOAD_CAPTURE_ENABLED", "false").lower() in ("1", "true", "yes")
        self.endpoint = env.get("LLM_PAYLOAD_S3_ENDPOINT", "")
        self.bucket = env.get("LLM_PAYLOAD_S3_BUCKET", "llm-payloads")
        self.region = env.get("LLM_PAYLOAD_S3_REGION", "us-east-1")
        self.access_key_id = env.get("LLM_PAYLOAD_S3_ACCESS_KEY_ID", "")
        self.secret_access_key = env.get("LLM_PAYLOAD_S3_SECRET_ACCESS_KEY", "")
        self.max_bytes = int(env.get("LLM_PAYLOAD_MAX_BYTES", str(8 * 1024 * 1024)))
        self.queue_max = int(env.get("LLM_PAYLOAD_QUEUE_MAX", "32"))
        self.queue_bytes = int(env.get("LLM_PAYLOAD_QUEUE_BYTES", str(32 * 1024 * 1024)))
        self.workers = int(env.get("LLM_PAYLOAD_WORKERS", "2"))
        self.retry_attempts = int(env.get("LLM_PAYLOAD_RETRY_ATTEMPTS", "3"))
        self.retry_max_age_s = int(env.get("LLM_PAYLOAD_RETRY_MAX_AGE_SECONDS", "600"))
        self.connect_timeout = float(env.get("LLM_PAYLOAD_S3_CONNECT_TIMEOUT", "5"))
        self.read_timeout = float(env.get("LLM_PAYLOAD_S3_READ_TIMEOUT", "30"))
        self.service_identity = {
            "service.name": env.get("OTEL_SERVICE_NAME", "litellm"),
            "service.namespace": env.get("LLM_PAYLOAD_SERVICE_NAMESPACE", "litellm"),
            "service.instance.id": env.get("LLM_PAYLOAD_SERVICE_INSTANCE_ID", "") or None,
            "service.version": env.get("LLM_PAYLOAD_SERVICE_VERSION", "") or None,
            "deployment.environment.name": env.get("LLM_PAYLOAD_ENVIRONMENT", "homelab"),
            "k8s.cluster.name": env.get("LLM_PAYLOAD_CLUSTER", "homelab"),
            "host.name": env.get("HOSTNAME") or None,
        }
        if (self.max_bytes <= 0 or self.max_bytes > _MAX_TEXT_BYTES or self.queue_max <= 0
                or self.queue_max > 256 or self.queue_bytes < self.max_bytes
                or self.queue_bytes > 128 * 1024 * 1024):
            raise ValueError("capture byte/item limits must be positive and queue bytes >= max payload bytes")
        if self.workers <= 0 or self.workers > 8:
            raise ValueError("capture workers must be between 1 and 8")
        if not 1 <= self.retry_attempts <= 10 or not 1 <= self.retry_max_age_s <= 3600:
            raise ValueError("capture retry attempts/age exceed supported bounds")
        if not 0 < self.connect_timeout <= 30 or not 0 < self.read_timeout <= 30:
            raise ValueError("capture network timeouts must be between zero and 30 seconds")

    def missing_fields(self) -> list:
        missing = []
        if not self.endpoint:
            missing.append("LLM_PAYLOAD_S3_ENDPOINT")
        if not self.access_key_id:
            missing.append("LLM_PAYLOAD_S3_ACCESS_KEY_ID")
        if not self.secret_access_key:
            missing.append("LLM_PAYLOAD_S3_SECRET_ACCESS_KEY")
        return missing


class CaptureCore:
    """Bounded asynchronous uploader. Never raises into the caller."""

    def __init__(self, config: CaptureConfig, uploader=None, event_stream=None):
        self.config = config
        # Dedicated body-free JSON stream; do not change the application's
        # root logger/formatters. Core-only tool runners use the same event.
        self._event_logger = logging.Logger("llm_payload_capture.events", logging.INFO)
        self._event_logger.propagate = False
        self._event_logger.addHandler(logging.StreamHandler(event_stream if event_stream is not None else sys.stdout))
        self._queue: queue.Queue = queue.Queue(maxsize=config.queue_max)
        self._prepare_queue: queue.Queue = queue.Queue(maxsize=1)
        self._lock = threading.Lock()
        self._queued_bytes = 0
        self._started = False
        self._stopping = threading.Event()
        self._prepare_stopping = threading.Event()
        self._closing = False
        self._capture_threads = set()
        self._uploader = uploader
        self.counters = {
            "queued": 0,
            "uploaded": 0,
            "failed": 0,
            "dropped_queue_full": 0,
            "rejected_oversize": 0,
            "rejected_structure": 0,
            "retries": 0,
            "expired": 0,
            "dropped_prepare_busy": 0,
        }
        try:
            from prometheus_client import Counter, REGISTRY
            # LiteLLM config loading and the tool adapter may construct more
            # than one core. Share our counters in the process registry so a
            # duplicate registration never silently disables instrumentation.
            lock = REGISTRY.__dict__.setdefault("_llm_payload_capture_lock", threading.Lock())
            with lock:
                shared = REGISTRY.__dict__.setdefault("_llm_payload_capture_counters", {})
                for name in self.counters:
                    if name not in shared:
                        shared[name] = Counter(f"litellm_payload_capture_{name}", f"Payload capture {name} outcomes")
                self._prom_counters = {name: shared[name] for name in self.counters}
        except ImportError:
            self._prom_counters = {}
        if config.enabled:
            atexit.register(self.drain, config.connect_timeout + config.read_timeout + 2.0)

    # -- counters / safe logging -------------------------------------------

    def _count(self, name: str) -> None:
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + 1
        metric = self._prom_counters.get(name)
        if metric is not None:
            metric.inc()

    @staticmethod
    def _correlation(payload: dict) -> dict:
        raw = payload.get("correlation")
        if not isinstance(raw, dict):
            return {}
        result = {}
        for key, width in (("trace_id", 32), ("span_id", 16)):
            value = raw.get(key)
            if isinstance(value, str) and re.fullmatch("[0-9a-f]{" + str(width) + "}", value) and int(value, 16):
                result[key] = value
        return result

    def _safe_log(self, event: str, payload_id: str = "-", outcome: str = "-",
                  reason: str = "-", size: int = 0, correlation=None) -> None:
        # Fixed fields only. Never copy payload content, source names, headers,
        # request ids or exception text into a log line. The IDs are validated
        # independently; they remain log fields, never indexed labels.
        logger.info("event=payload_capture id=%s outcome=%s reason=%s bytes=%d",
                    payload_id, outcome, reason, size)
        if not re.fullmatch(r"[0-9a-f]{32}", str(payload_id)):
            return
        status = {"queued": "pending", "available": "available", "failed": "failed",
                  "rejected": "failed", "dropped": "failed", "expired": "failed"}.get(outcome)
        if not status or not self.config.enabled:
            return
        row = {"event": "payload_capture", "llm.payload.ref": payload_id,
               "llm.payload.status": status, "bytes": max(0, int(size))}
        row.update(self._correlation({"correlation": correlation}))
        self._event_logger.info(json.dumps(row, separators=(",", ":")))

    # -- lifecycle -----------------------------------------------------------

    def _ensure_started(self) -> None:
        if self._started or self._uploader is None:
            return
        with self._lock:
            if self._started:
                return
            self._workers = []
            for index in range(self.config.workers):
                worker = threading.Thread(
                    target=self._worker, name=f"payload-capture-{index}", daemon=True
                )
                worker.start()
                self._workers.append(worker)
            self._prepare_worker = threading.Thread(
                target=self._preparation_worker, name="payload-capture-prepare", daemon=True)
            self._prepare_worker.start()
            self._started = True

    def _preparation_worker(self) -> None:
        while not self._prepare_stopping.is_set():
            try:
                payload = self._prepare_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.submit(payload)
            except Exception as exc:
                self._count("rejected_structure")
                self._safe_log("prepare", outcome="rejected", reason=type(exc).__name__)
            finally:
                self._prepare_queue.task_done()

    def submit_async(self, payload: dict) -> tuple[str, str]:
        """Admit preparation off the caller thread with one queued item."""
        payload_id = payload.get("payload_id", "-")
        span = payload.get("_span")
        correlation = self._correlation(payload)
        if self._uploader is None:
            self._safe_log("submit", payload_id, "skipped", "disabled")
            return "disabled", payload_id
        if self._closing:
            self._count("dropped_prepare_busy")
            _set_span_attributes(span, payload_id, "failed", "shutting_down")
            return "dropped_prepare_busy", payload_id
        self._ensure_started()
        try:
            self._prepare_queue.put_nowait(payload)
        except queue.Full:
            self._count("dropped_prepare_busy")
            _set_span_attributes(span, payload_id, "failed", "prepare_queue_full")
            self._safe_log("prepare", payload_id, "dropped", "prepare_queue_full", correlation=correlation)
            return "dropped_prepare_busy", payload_id
        _set_span_attributes(span, payload_id, "pending")
        return "queued", payload_id

    def set_uploader(self, uploader) -> None:
        self._uploader = uploader

    def drain(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        self._closing = True
        # Native LiteLLM preparation runs before the upload queue exists; join
        # it as well so normal shutdown does not silently skip admitted work.
        with self._lock:
            preparation = tuple(self._capture_threads)
        for thread in preparation:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        while time.monotonic() < deadline and self._prepare_queue.unfinished_tasks:
            time.sleep(0.02)
        self._prepare_stopping.set()
        prep = getattr(self, "_prepare_worker", None)
        if prep is not None:
            prep.join(timeout=max(0.0, deadline - time.monotonic()))
        self._stopping.set()
        while time.monotonic() < deadline and self._queue.unfinished_tasks:
            time.sleep(0.05)
        for worker in getattr(self, "_workers", []):
            worker.join(timeout=max(0.0, deadline - time.monotonic()))

    # -- enqueue --------------------------------------------------------------

    def submit(self, payload: dict) -> str:
        """Enqueue a built payload. Returns (status, payload_id).

        Statuses: queued | rejected_oversize | dropped_queue_full | disabled.
        """
        span = payload.pop("_span", None)
        correlation = self._correlation(payload)
        payload_id = payload.get("payload_id", "-")
        if self._uploader is None:
            self._safe_log("submit", payload_id, "skipped", "disabled")
            return "disabled", payload_id
        try:
            payload = redact(payload, text_budget=self.config.max_bytes)
            body = canonical_json(payload)
        except (ValueError, RecursionError, TypeError) as exc:
            oversized = "exceeds capture work budget" in str(exc) or "text exceeds capture work budget" in str(exc)
            reason = "oversize" if oversized else "unsupported_structure"
            self._count("rejected_oversize" if oversized else "rejected_structure")
            _set_span_attributes(span, payload_id, "failed", reason)
            self._safe_log("submit", payload_id, "rejected", reason, correlation=correlation)
            return ("rejected_oversize" if oversized else "rejected_structure"), payload_id
        size = len(body)
        if size > self.config.max_bytes:
            # Explicit admission rejection. No truncation, no upload.
            self._count("rejected_oversize")
            self._safe_log("submit", payload_id, "rejected", "oversize", size, correlation)
            _set_span_attributes(span, payload_id, "failed", "oversize")
            return "rejected_oversize", payload_id
        _set_span_attributes(span, payload_id, "pending")
        try:
            with self._lock:
                if self._queued_bytes + size > self.config.queue_bytes:
                    raise queue.Full
                self._queue.put_nowait((payload_id, body, size, time.monotonic(), span, correlation))
                self._queued_bytes += size
        except queue.Full:
            self._count("dropped_queue_full")
            self._safe_log("submit", payload_id, "dropped", "queue_full", size, correlation)
            _set_span_attributes(span, payload_id, "failed", "queue_full")
            return "dropped_queue_full", payload_id
        self._count("queued")
        self._safe_log("submit", payload_id, "queued", size=size, correlation=correlation)
        self._ensure_started()
        return "queued", payload_id

    # -- upload ---------------------------------------------------------------

    def _worker(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._stopping.is_set():
                    return
                continue
            if item is None:
                self._queue.task_done()
                return
            payload_id, body, size, enqueued_at, span, correlation = item
            with self._lock:
                self._queued_bytes = max(0, self._queued_bytes - size)
            attempt = 0
            while True:
                age = time.monotonic() - enqueued_at
                if age >= self.config.retry_max_age_s:
                    self._count("expired")
                    self._safe_log("upload", payload_id, "expired", "retry_age", size, correlation)
                    _set_span_attributes(span, payload_id, "failed", "retry_age_expired")
                    break
                remaining = self.config.retry_max_age_s - age
                attempt += 1
                try:
                    bounded_upload = getattr(self._uploader, "upload_bounded", None)
                    if callable(bounded_upload):
                        bounded_upload(payload_id, body, remaining)
                    else:
                        self._uploader(payload_id, body)
                    if time.monotonic() - enqueued_at >= self.config.retry_max_age_s:
                        self._count("expired")
                        self._safe_log("upload", payload_id, "expired", "retry_age", size, correlation)
                        _set_span_attributes(span, payload_id, "failed", "retry_age_expired")
                        break
                    self._count("uploaded")
                    self._safe_log("upload", payload_id, "available", "-", size, correlation)
                    _set_span_attributes(span, payload_id, "available")
                    break
                except Exception as exc:
                    age = time.monotonic() - enqueued_at
                    retryable = (
                        attempt < self.config.retry_attempts
                        and age < self.config.retry_max_age_s
                    )
                    if retryable:
                        self._count("retries")
                        delay = min(2 ** (attempt - 1), 8, self.config.retry_max_age_s - age)
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    # A lost response can leave a committed object despite a
                    # failed acknowledgement. The reader remains authoritative;
                    # no durable failure manifest is claimed while S3 is down.
                    self._count("failed")
                    self._safe_log("upload", payload_id, "failed",
                                   type(exc).__name__, size, correlation)
                    _set_span_attributes(span, payload_id, "failed", "upload_error")
                    break
            self._queue.task_done()


def make_boto3_uploader(config: CaptureConfig):
    """Real uploader; each request's socket timeouts fit its remaining age."""
    import boto3
    from botocore.config import Config as BotoConfig

    def upload_bounded(payload_id: str, body: bytes, remaining: float) -> None:
        timeout = max(0.001, remaining / 2)
        client = boto3.client(
            "s3",
            endpoint_url=config.endpoint,
            region_name=config.region,
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key,
            use_ssl=config.endpoint.startswith("https://"),
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 1, "total_max_attempts": 1},
                connect_timeout=min(config.connect_timeout, timeout),
                read_timeout=min(config.read_timeout, timeout),
            ),
        )
        digest = hashlib.sha256(body).hexdigest()
        try:
            client.put_object(
                Bucket=config.bucket,
                Key=f"{payload_id}.json",
                Body=body,
                ContentType="application/json",
                Metadata={
                    "schema-version": str(SCHEMA_VERSION),
                    "payload-id": payload_id,
                    "sha256": digest,
                },
            )
        finally:
            client.close()

    def upload(payload_id: str, body: bytes) -> None:
        # Compatibility for direct callers/tests; production workers use the
        # remaining-age-aware hook below.
        upload_bounded(payload_id, body, config.connect_timeout + config.read_timeout)

    upload.upload_bounded = upload_bounded
    return upload


# --- LiteLLM callback wiring -------------------------------------------------

# LiteLLM 1.96.2 delivers one proxy/router failure to BOTH failure hooks of the
# same Logging object: ``post_call_failure_hook`` awaits ``async_failure_handler``
# and then threads ``failure_handler`` (litellm/proxy/utils.py), and the router's
# deployment-selection failure runs the two concurrently. Both callbacks receive
# the same ``model_call_details`` dict and the same exception instance, while
# distinct retry attempts reuse the logical call id but raise distinct
# exceptions. Claiming the exception by identity inside the shared per-request
# dict therefore collapses the paired delivery to one capture without a
# process-wide cache, timing heuristics, or retained content: each callback
# instance keeps one claim slot, holding only the exception
# ``model_call_details["exception"]`` already references, replaced by each newer
# attempt and dying with the request. Instances are namespaced separately so a
# stale callback left in LiteLLM's callback lists cannot suppress a live one.
_FAILURE_CLAIM_KEY = "llm_payload_capture_failure_claim"


def _build_core(config: CaptureConfig) -> CaptureCore:
    core = CaptureCore(config)
    if config.enabled:
        missing = config.missing_fields()
        if missing:
            logger.error(
                "event=payload_capture outcome=disabled reason=missing_config fields=%s",
                ",".join(missing),
            )
        else:
            try:
                core.set_uploader(make_boto3_uploader(config))
                logger.info("event=payload_capture outcome=enabled bucket=%s", config.bucket)
            except Exception as exc:
                # A broken uploader must not break LiteLLM config load.
                logger.error("event=payload_capture outcome=disabled reason=uploader_init_failed detail=%s",
                             type(exc).__name__)
    return core


try:  # pragma: no cover - exercised inside the LiteLLM image
    # Tool runners set CORE_ONLY on the module before exec_module(). They
    # supply a profile-specific CaptureConfig explicitly; importing the core
    # must neither import LiteLLM nor create a proxy callback from process env.
    if globals().get("CORE_ONLY", False):
        CustomLogger = object
    else:
        from litellm.integrations.custom_logger import CustomLogger

    class LiteLLMPayloadCapture(CustomLogger):
        def __init__(self, config: CaptureConfig | None = None):
            super().__init__()
            self.core = _build_core(config or CaptureConfig())
            self._prepare_slot = threading.Lock()
            self._failure_claim_lock = threading.Lock()

        def _duplicate_failure_event(self, kwargs) -> bool:
            """True when the sibling failure hook already claimed this event.

            The router's deployment-selection failure runs both hooks
            concurrently, so the claim must be atomic. Failures without an
            exception instance carry no shared identity and are never
            suppressed.
            """
            if not isinstance(kwargs, dict):
                return False
            exception = kwargs.get("exception")
            if exception is None:
                return False
            with self._failure_claim_lock:
                claims = kwargs.setdefault(_FAILURE_CLAIM_KEY, {})
                if claims.get(self) is exception:
                    return True
                claims[self] = exception
                return False

        def _capture(self, kwargs, response_obj, error, payload_id, trace_id, span_id, span):
            try:
                payload = build_payload(kwargs, response_obj, error,
                                        source=self.core.config.service_identity,
                                        payload_id=payload_id, trace_id=trace_id,
                                        span_id=span_id, span=span, redact_values=False)
                self.core.submit(payload)
            except Exception as exc:  # never break inference
                self.core._count("rejected_structure")
                logger.warning("event=payload_capture outcome=error reason=%s",
                               type(exc).__name__)

        def _schedule(self, kwargs, response_obj, error):
            if self.core._uploader is None or self.core._closing:
                return
            trace_id, span_id, span, trace_context = _trace_context_from_kwargs(kwargs)
            payload_id = uuid.uuid4().hex
            trace_identity = kwargs.get("litellm_trace_id")
            if not self._prepare_slot.acquire(blocking=False):
                self.core._count("dropped_prepare_busy")
                fallback_ids = _set_span_attributes(span, payload_id, "failed", "prepare_busy",
                                                    context=trace_context, litellm_trace_id=trace_identity,
                                                    fallback=not (trace_id and span_id))
                self.core._safe_log("prepare", payload_id, "dropped", "prepare_busy")
                return
            # Set the reference while LiteLLM's active request span is still
            # recording. Uploader workers never claim to mutate ended spans.
            fallback_ids = _set_span_attributes(span, payload_id, "pending", context=trace_context,
                                                litellm_trace_id=trace_identity,
                                                fallback=not (trace_id and span_id))
            if not (trace_id and span_id) and fallback_ids[0] and fallback_ids[1]:
                trace_id, span_id = fallback_ids
            def prepare():
                try:
                    self._capture(kwargs, response_obj, error, payload_id,
                                  trace_id, span_id, span)
                finally:
                    self._prepare_slot.release()
                    with self.core._lock:
                        self.core._capture_threads.discard(threading.current_thread())

            thread = threading.Thread(target=prepare, name="payload-capture-prepare", daemon=True)
            try:
                with self.core._lock:
                    if self.core._closing:
                        self._prepare_slot.release()
                        return
                    self.core._capture_threads.add(thread)
                    thread.start()
            except Exception:
                with self.core._lock:
                    self.core._capture_threads.discard(thread)
                self._prepare_slot.release()
                self.core._count("dropped_prepare_busy")
                _set_span_attributes(span, payload_id, "failed", "thread_start_failed",
                                     context=trace_context, litellm_trace_id=trace_identity,
                                     fallback=not (trace_id and span_id))
                self.core._safe_log("prepare", payload_id, "dropped", "thread_start_failed")

        async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
            self._schedule(kwargs, response_obj, None)

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
            if self._duplicate_failure_event(kwargs):
                return
            self._schedule(kwargs, response_obj, kwargs.get("exception") or RuntimeError("llm_failure"))

        def log_success_event(self, kwargs, response_obj, start_time, end_time):
            self._schedule(kwargs, response_obj, None)

        def log_failure_event(self, kwargs, response_obj, start_time, end_time):
            if self._duplicate_failure_event(kwargs):
                return
            self._schedule(kwargs, response_obj, kwargs.get("exception") or RuntimeError("llm_failure"))

    proxy_handler_instance = None if globals().get("CORE_ONLY", False) else LiteLLMPayloadCapture()
except ImportError:  # core-only import (tests, tool-runner contract)
    LiteLLMPayloadCapture = None
    proxy_handler_instance = None
