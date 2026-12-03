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
    r"^(authorization|proxy[-_]authorization|api[-_]?key|x[-_]api[-_]?key|"
    r"x[-_]goog[-_]api[-_]key|password|passwd|secret|[-_]?(access|private)[-_]?key|"
    r"session[-_]?(id|token|key)|refresh[-_]token|access[-_]token|id[-_]token|"
    r"set[-_]?cookie|cookie|token|signature|credential[s]?|bearer)$",
    re.IGNORECASE,
)

# Credential-shaped substrings inside string values. Deliberately conservative:
# documented limits in the README. Free-text secrets that do not match these
# shapes are NOT detected.
_SCRUB_PATTERNS = [
    (re.compile(r"(?i)\b(bearer)\s+[a-z0-9._\-]{8,}=*"), r"\1 " + REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{10,}"), REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"(?i)\b(x-??api-??key|authorization)\b(\s*[:=]\s*)(\S+)"), r"\1\2" + REDACTED),
]

_MAX_RECURSION_DEPTH = 32


def scrub_string(value: str) -> str:
    for pattern, repl in _SCRUB_PATTERNS:
        value = pattern.sub(repl, value)
    return value


def redact(value, _depth: int = 0):
    """Recursively redact credential-named fields and credential-shaped text.

    Ordinary (non-credential) content is returned unchanged.
    """
    if _depth > _MAX_RECURSION_DEPTH:
        return "[MAX_DEPTH]"
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and _CREDENTIAL_KEY_RE.match(key.strip().lower()):
                out[key] = REDACTED
            else:
                out[key] = redact(item, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth + 1) for item in value]
    if isinstance(value, str):
        return scrub_string(value)
    return value


# --- payload schema --------------------------------------------------------


def canonical_json(obj) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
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


def _set_span_attributes(span, ref: str, status: str, reason: str | None = None) -> None:
    if span is None:
        return
    try:
        if span.is_recording():
            span.set_attribute("llm.payload.ref", ref)
            span.set_attribute("llm.payload.status", status)
            if reason:
                span.set_attribute("llm.payload.reject_reason", reason)
    except Exception:  # pragma: no cover - never break inference on tracing
        pass


def _to_plain(obj):
    """Best-effort conversion of SDK/pydantic response objects to plain data."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        try:
            return _to_plain(model_dump())
        except Exception:
            pass
    to_dict = getattr(obj, "dict", None)
    if callable(to_dict):
        try:
            return _to_plain(to_dict())
        except Exception:
            pass
    return str(obj)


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


def build_payload(kwargs, response_obj, error=None, source=None) -> dict:
    """Build a schema-version-1 payload object (already redacted)."""
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    litellm_params = kwargs.get("litellm_params") or {}
    metadata = litellm_params.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    trace_id, span_id, span = _otel_context()
    request_id = metadata.get("request_id") or kwargs.get("request_id")
    call_id = kwargs.get("litellm_call_id")

    response_plain = _to_plain(response_obj)
    error_plain = None
    if error is not None:
        error_plain = {
            "type": type(error).__name__,
            "message": scrub_string(str(error))[:4000],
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
        "payload_id": uuid.uuid4().hex,
        "captured_at": _utcnow_iso(),
        "source": source or {},
        "correlation": {
            "trace_id": trace_id,
            "span_id": span_id,
            "request_id": request_id,
            "litellm_call_id": str(call_id) if call_id else None,
            "tool_call_ids": _tool_call_ids(response_plain),
        },
        "request": request_section,
        "response": response_plain,
        "error": error_plain,
        "status": "failure" if error is not None else "success",
    }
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
        self.max_bytes = int(env.get("LLM_PAYLOAD_MAX_BYTES", str(16 * 1024 * 1024)))
        self.queue_max = int(env.get("LLM_PAYLOAD_QUEUE_MAX", "256"))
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

    def __init__(self, config: CaptureConfig, uploader=None):
        self.config = config
        self._queue: queue.Queue = queue.Queue(maxsize=max(config.queue_max, 1))
        self._lock = threading.Lock()
        self._started = False
        self._stopping = threading.Event()
        self._uploader = uploader
        self.counters = {
            "queued": 0,
            "uploaded": 0,
            "failed": 0,
            "dropped_queue_full": 0,
            "rejected_oversize": 0,
            "retries": 0,
        }

    # -- counters / safe logging -------------------------------------------

    def _count(self, name: str) -> None:
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + 1

    @staticmethod
    def _safe_log(event: str, payload_id: str = "-", outcome: str = "-",
                  reason: str = "-", size: int = 0) -> None:
        # Fixed fields only. Never log payload content, credentials or headers.
        logger.info("event=payload_capture id=%s outcome=%s reason=%s bytes=%d",
                    payload_id, outcome, reason, size)

    # -- lifecycle -----------------------------------------------------------

    def _ensure_started(self) -> None:
        if self._started or self._uploader is None:
            return
        with self._lock:
            if self._started:
                return
            for index in range(self.config.workers):
                worker = threading.Thread(
                    target=self._worker, name=f"payload-capture-{index}", daemon=True
                )
                worker.start()
            self._started = True
        atexit.register(self.drain, 5.0)

    def set_uploader(self, uploader) -> None:
        self._uploader = uploader

    def drain(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._queue.empty():
            time.sleep(0.05)
        self._stopping.set()

    # -- enqueue --------------------------------------------------------------

    def submit(self, payload: dict) -> str:
        """Enqueue a built payload. Returns (status, payload_id).

        Statuses: queued | rejected_oversize | dropped_queue_full | disabled.
        """
        span = payload.pop("_span", None)
        payload_id = payload.get("payload_id", "-")
        if self._uploader is None:
            self._safe_log("submit", payload_id, "skipped", "disabled")
            return "disabled", payload_id
        body = canonical_json(payload)
        size = len(body)
        if size > self.config.max_bytes:
            # Explicit admission rejection. No truncation, no upload.
            self._count("rejected_oversize")
            self._safe_log("submit", payload_id, "rejected", "oversize", size)
            _set_span_attributes(span, payload_id, "failed", "oversize")
            return "rejected_oversize", payload_id
        _set_span_attributes(span, payload_id, "pending")
        try:
            self._queue.put_nowait((payload_id, body, size, time.monotonic(), span))
        except queue.Full:
            self._count("dropped_queue_full")
            self._safe_log("submit", payload_id, "dropped", "queue_full", size)
            _set_span_attributes(span, payload_id, "failed", "queue_full")
            return "dropped_queue_full", payload_id
        self._count("queued")
        self._ensure_started()
        return "queued", payload_id

    # -- upload ---------------------------------------------------------------

    def _worker(self) -> None:
        while True:
            try:
                payload_id, body, size, enqueued_at, span = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._stopping.is_set():
                    return
                continue
            attempt = 0
            while True:
                attempt += 1
                try:
                    self._uploader(payload_id, body)
                    self._count("uploaded")
                    self._safe_log("upload", payload_id, "available", "-", size)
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
                        time.sleep(min(2 ** (attempt - 1), 8))
                        continue
                    # Honest terminal state: the object does not exist. No
                    # durable failure manifest is claimed while S3 is down.
                    self._count("failed")
                    self._safe_log("upload", payload_id, "failed",
                                   type(exc).__name__, size)
                    _set_span_attributes(span, payload_id, "failed", "upload_error")
                    break


def make_boto3_uploader(config: CaptureConfig):
    """Real uploader using boto3 (bundled with the LiteLLM image)."""
    import boto3
    from botocore.config import Config as BotoConfig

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
            connect_timeout=config.connect_timeout,
            read_timeout=config.read_timeout,
        ),
    )

    def upload(payload_id: str, body: bytes) -> None:
        digest = hashlib.sha256(body).hexdigest()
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

    return upload


# --- LiteLLM callback wiring -------------------------------------------------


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
    from litellm.integrations.custom_logger import CustomLogger

    class LiteLLMPayloadCapture(CustomLogger):
        def __init__(self, config: CaptureConfig | None = None):
            super().__init__()
            self.core = _build_core(config or CaptureConfig())

        def _capture(self, kwargs, response_obj, error):
            try:
                payload = build_payload(kwargs, response_obj, error,
                                        source=self.core.config.service_identity)
                self.core.submit(payload)
            except Exception as exc:  # never break inference
                logger.warning("event=payload_capture outcome=error reason=%s",
                               type(exc).__name__)

        async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
            self._capture(kwargs, response_obj, None)

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
            self._capture(kwargs, response_obj, kwargs.get("exception") or RuntimeError("llm_failure"))

        def log_success_event(self, kwargs, response_obj, start_time, end_time):
            self._capture(kwargs, response_obj, None)

        def log_failure_event(self, kwargs, response_obj, start_time, end_time):
            self._capture(kwargs, response_obj, kwargs.get("exception") or RuntimeError("llm_failure"))

    proxy_handler_instance = LiteLLMPayloadCapture()
except ImportError:  # core-only import (tests, tool-runner contract)
    LiteLLMPayloadCapture = None
    proxy_handler_instance = None
