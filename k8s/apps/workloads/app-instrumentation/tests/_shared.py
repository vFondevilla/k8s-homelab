"""Shared one-process OTel test environment for this component's tests."""

import os

os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = "http://127.0.0.1:1/v1/traces"
os.environ["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] = ""
os.environ["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] = "http/protobuf"

from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

EXPORTER = InMemorySpanExporter()
from opentelemetry.sdk.resources import Resource  # noqa: E402

PROVIDER = TracerProvider(resource=Resource.create({
    "service.name": "lab-canary", "service.version": "9.9.9",
    "deployment.environment.name": "homelab"}))
PROVIDER.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(PROVIDER)


def finished_spans():
    return EXPORTER.get_finished_spans()
