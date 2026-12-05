"""Bounded SDK delivery with an age check at every HTTP attempt.

Uses the pinned upstream OTLP encoder/exporter. The transport boundary is
version-pinned and tested because exporter retries are otherwise opaque.
Age starts at SDK on_end, so a long-running span is not stale when it finishes.
No wall-clock delivery guarantee is made for OS suspension or a broken network.
"""
from collections import deque
import contextvars
import http.client
import math
import ssl
import threading
import time
from urllib.parse import urlsplit

from opentelemetry.exporter.http.transport._base import BaseHTTPResult, BaseHTTPTransport
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.trace import Link, Status
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.exporter.otlp.common.http import Compression


class _Response(BaseHTTPResult):
    def content(self):
        return b""

    def headers(self):
        return {}


class DeliveryExpired(Exception):
    pass


class TransportFailure(Exception):
    pass


class DeadlineTransport(BaseHTTPTransport):
    """TLS-verified, no redirects/proxies; credentials never appear in errors."""

    def __init__(self, endpoint, *, clock=time.monotonic, ca_file=None, metrics=None):
        self.url = urlsplit(endpoint)
        if (self.url.scheme not in {"http", "https"} or not self.url.hostname
                or self.url.username or self.url.password or self.url.query or self.url.fragment
                or self.url.path != "/v1/traces"):
            raise ValueError("OTLP endpoint must be an origin with /v1/traces")
        # Plain HTTP is allowed for the internal gateway and loopback fixtures;
        # the Hermes plugin imposes the stronger remote HTTPS requirement.
        self.endpoint, self.clock, self.metrics = endpoint, clock, metrics
        self.deadline = 0.0
        self.closed = False
        self.tls = ssl.create_default_context(cafile=ca_file) if self.url.scheme == "https" else None

    def request(self, method, url, *, headers=None, timeout=None, data=None):
        remaining = self.deadline - self.clock()
        if self.closed or remaining <= 0:
            return _Response(error=DeliveryExpired("telemetry batch expired"))
        if url != self.endpoint or method != "POST":
            return _Response(error=TransportFailure("invalid telemetry request"))
        budget = min(float(timeout or 3.0), remaining, 3.0)
        connection = None
        try:
            cls = http.client.HTTPSConnection if self.tls else http.client.HTTPConnection
            kwargs = {"context": self.tls} if self.tls else {}
            connection = cls(self.url.hostname, self.url.port, timeout=budget, **kwargs)
            connection.connect()
            # DNS/TLS may consume the budget. Recheck before writing a body and
            # on every retry made by the real upstream exporter.
            remaining = self.deadline - self.clock()
            if self.closed or remaining <= 0:
                return _Response(error=DeliveryExpired("telemetry batch expired"))
            connection.sock.settimeout(min(budget, remaining))
            if self.metrics:
                self.metrics.attempts.inc()
            connection.request("POST", self.url.path, body=data, headers=dict(headers or {}))
            response = connection.getresponse()
            status = response.status
            # Do not buffer/log a response body or relay its arbitrary reason.
            # Upstream exporter 1.45.0 treats redirects as success; make them a
            # permanent error here. No redirect receives telemetry credentials.
            if 300 <= status < 400:
                status = 400
            return _Response(status_code=status, reason="telemetry_http_status")
        except Exception:
            return _Response(error=TransportFailure("telemetry transport failure"))
        finally:
            if connection:
                connection.close()

    def is_connection_error(self, exception):
        return isinstance(exception, TransportFailure)

    def close(self):
        self.closed = True


def clean_span(span):
    # Never export exception events/status messages or link attributes, even
    # if application code explicitly adds them. Identifiers remain usable.
    links = tuple(Link(link.context) for link in span.links)
    return ReadableSpan(name=span.name, context=span.context, parent=span.parent,
        resource=span.resource, attributes=span.attributes,
        events=(), links=links, kind=span.kind, status=Status(span.status.status_code),
        start_time=span.start_time, end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope)


class DeliveryMetrics:
    def __init__(self, registry):
        from prometheus_client import Counter, Gauge
        self.drops = Counter("lab_otel_spans_dropped_total", "Unsent spans", ["reason"], registry=registry)
        self.attempts = Counter("lab_otel_export_attempts_total", "HTTP export attempts", registry=registry)
        self.batches = Counter("lab_otel_export_batches_total", "Exporter batch outcomes", ["result"], registry=registry)
        self.queue = Gauge("lab_otel_queue_spans", "Waiting completed spans", registry=registry)
        self.age = Gauge("lab_otel_queue_oldest_age_seconds", "Age since oldest waiting span completed", registry=registry)


class FreshSpanProcessor(SpanProcessor):
    """One worker, bounded queue and finite retry; no caller-thread transport."""

    def __init__(self, endpoint, headers, registry, *, timeout=10.0, max_age=300.0,
                 capacity=2048, batch_size=128, clock=time.monotonic, ca_file=None):
        if not (math.isfinite(max_age) and 0 < max_age <= 300 and 0 < timeout <= 10
                and 0 < batch_size <= capacity <= 2048):
            raise ValueError("invalid delivery bounds")
        self.clock, self.max_age = clock, max_age
        self.capacity, self.batch_size = capacity, batch_size
        self.metrics = DeliveryMetrics(registry)
        self.transport = DeadlineTransport(endpoint, clock=clock, ca_file=ca_file, metrics=self.metrics)
        self.exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers,
            timeout=timeout, max_request_size=4 * 1024 * 1024, _transport=self.transport,
            compression=Compression.NONE, meter_provider=NoOpMeterProvider())
        self.pending = deque()
        self.condition = threading.Condition()
        self.stopping = False
        self.busy = False
        self.metrics.age.set_function(self._oldest_age)
        context = contextvars.copy_context()
        self.worker = threading.Thread(target=lambda: context.run(self._run), name="lab-otel-export", daemon=True)
        self.worker.start()

    def _oldest_age(self):
        with self.condition:
            return max(0, self.clock() - self.pending[0][0]) if self.pending else 0

    def on_start(self, span, parent_context=None):
        pass

    def on_end(self, span):
        if not span.context or not span.context.trace_flags.sampled:
            return
        try:
            cleaned = clean_span(span)
        except Exception:
            self.metrics.drops.labels("invalid").inc()
            return
        with self.condition:
            reason = "shutdown" if self.stopping else "queue_full" if len(self.pending) >= self.capacity else None
            if reason:
                self.metrics.drops.labels(reason).inc()
                return
            self.pending.append((self.clock(), cleaned))
            self.metrics.queue.set(len(self.pending))
            self.condition.notify()

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.stopping)
                if self.stopping:
                    return
                now = self.clock()
                batch = []
                while self.pending and len(batch) < self.batch_size:
                    entry = self.pending.popleft()
                    if now - entry[0] >= self.max_age:
                        self.metrics.drops.labels("expired").inc()
                    else:
                        batch.append(entry)
                self.metrics.queue.set(len(self.pending))
                self.busy = bool(batch)
            if batch:
                self.transport.deadline = min(t for t, _ in batch) + self.max_age
                result = SpanExportResult.FAILURE
                try:
                    result = self.exporter.export([span for _, span in batch])
                except Exception:
                    pass  # no exception text or payload in integration logs
                self.metrics.batches.labels("accepted" if result == SpanExportResult.SUCCESS else "failed").inc()
                if result != SpanExportResult.SUCCESS:
                    reason = "expired" if self.clock() >= self.transport.deadline else "export_failed"
                    self.metrics.drops.labels(reason).inc(len(batch))
            with self.condition:
                self.busy = False
                self.condition.notify_all()

    def force_flush(self, timeout_millis=5000):
        with self.condition:
            return self.condition.wait_for(lambda: not self.pending and not self.busy,
                                           max(0, timeout_millis) / 1000)

    def shutdown(self):
        with self.condition:
            if self.stopping:
                return
            self.stopping = True
            if self.pending:
                self.metrics.drops.labels("shutdown").inc(len(self.pending))
                self.pending.clear()
                self.metrics.queue.set(0)
            self.condition.notify_all()
        self.exporter.shutdown()
        self.worker.join(timeout=3.5)
