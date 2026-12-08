#!/usr/bin/env python3
"""Stdlib fixture exporter for the VFO-71 canary collector rehearsal.

Mimics the lab-telemetry plugin's loopback listener behavior for local
rehearsal without the prometheus_client dependency:

- binds loopback only, serves GET /metrics and nothing else (404 otherwise);
- negotiates OpenMetrics: an ``Accept`` header containing
  ``application/openmetrics-text`` receives the exemplar-carrying fixture
  with an OpenMetrics content type; any other client receives the same
  families with exemplar annotations stripped and a text/plain 0.0.4
  content type, exactly like prometheus_client's exposition;
- keeps cumulative registry state across scrapes like a real process:
  counters increase, histogram observations accumulate and every scrape
  records one fresh observation whose exemplar timestamp is the current
  time;
- records every request's Accept header and served content type to the
  file named by ``FIXTURE_NEG_LOG`` as OpenMetrics-negotiation evidence.

The fixture exposition mirrors the bounded PR56 metric families with the
rehearsal marker trace/span IDs. It contains no payload-like content.
"""

import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MARKER_TRACE = os.environ.get("FIXTURE_TRACE_ID", "deadbeefdeadbeefdeadbeefdeadbeef")
MARKER_SPAN = os.environ.get("FIXTURE_SPAN_ID", "deadbeefdeadbeef")
NEG_LOG = os.environ.get("FIXTURE_NEG_LOG", "")

# Cumulative registry state, as prometheus_client would keep it.
_STARTED = time.time()
_OBSERVATIONS = []  # per-scrape recorded durations (seconds)
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
_LATENCY_CYCLE = (0.42, 1.7, 0.08, 0.9)
_SCRAPE_INDEX = 0

_EXEMPLAR_ANNOTATION = re.compile(r" # \{[^}]*\} [0-9.eE+-]+(?: [0-9.eE+-]+)?")


def _record_observation():
    global _SCRAPE_INDEX
    duration = _LATENCY_CYCLE[_SCRAPE_INDEX % len(_LATENCY_CYCLE)]
    _SCRAPE_INDEX += 1
    _OBSERVATIONS.append((time.time(), duration))
    return duration


def _histogram_lines(now):
    counts = [0] * len(BUCKETS)
    total = 0.0
    last_duration = None
    for _ts, duration in _OBSERVATIONS:
        total += duration
        last_duration = duration
        for i, bound in enumerate(BUCKETS):
            if duration <= bound:
                counts[i] += 1
                break
        else:
            counts[-1] += 1
    lines = [
        "# HELP hermes_agent_operation_duration_seconds Hermes agent operation duration",
        "# TYPE hermes_agent_operation_duration_seconds histogram",
    ]
    latest = _OBSERVATIONS[-1]
    exemplar_bound = None
    for i, bound in enumerate(BUCKETS):
        if last_duration <= bound:
            exemplar_bound = bound
            break
    for i, bound in enumerate(BUCKETS):
        annotation = ""
        if bound == exemplar_bound:
            annotation = (
                f' # {{trace_id="{MARKER_TRACE}"}} {last_duration:.2f} {latest[0]:.6f}'
            )
        lines.append(
            f'hermes_agent_operation_duration_seconds_bucket{{le="{bound}",operation="llm"}} '
            f"{counts[i]}.0{annotation}"
        )
    lines.append(
        f'hermes_agent_operation_duration_seconds_bucket{{le="+Inf",operation="llm"}} '
        f"{len(_OBSERVATIONS)}.0"
    )
    lines.append(f'hermes_agent_operation_duration_seconds_count{{operation="llm"}} {len(_OBSERVATIONS)}.0')
    lines.append(f"hermes_agent_operation_duration_seconds_sum{{operation=\"llm\"}} {total:.6f}")
    lines.append(
        f"hermes_agent_operation_duration_seconds_created{{operation=\"llm\"}} {_STARTED:.16e}"
    )
    return lines


def exposition(openmetrics):
    now = time.time()
    duration = _record_observation() if openmetrics else None
    lines = []
    if openmetrics:
        lines.extend(_histogram_lines(now))
        lines.append("# TYPE hermes_agent_operations counter")
        ok_count = max(1, _SCRAPE_INDEX)
        turn_count = max(1, _SCRAPE_INDEX)
        exemplar_ts = now
        lines.append(
            f'hermes_agent_operations_total{{operation="llm",outcome="ok"}} {ok_count}.0 '
            f'# {{trace_id="{MARKER_TRACE}"}} {duration:.2f} {exemplar_ts:.6f}'
        )
        lines.append(
            f'hermes_agent_operations_total{{operation="turn",outcome="completed"}} {turn_count}.0'
        )
        lines.append("# TYPE lab_otel_queue_spans gauge")
        lines.append("lab_otel_queue_spans 0.0")
        lines.append("# EOF")
        return "\n".join(lines) + "\n", duration
    # text/plain 0.0.4: no exemplar annotations, same cumulative values.
    lines.append("# HELP hermes_agent_operation_duration_seconds Hermes agent operation duration")
    lines.append("# TYPE hermes_agent_operation_duration_seconds histogram")
    counts = [0] * len(BUCKETS)
    total = 0.0
    for _ts, value in _OBSERVATIONS:
        total += value
        for i, bound in enumerate(BUCKETS):
            if value <= bound:
                counts[i] += 1
                break
        else:
            counts[-1] += 1
    for i, bound in enumerate(BUCKETS):
        lines.append(
            f'hermes_agent_operation_duration_seconds_bucket{{le="{bound}",operation="llm"}} '
            f"{counts[i]}.0"
        )
    lines.append(
        f'hermes_agent_operation_duration_seconds_bucket{{le="+Inf",operation="llm"}} '
        f"{len(_OBSERVATIONS)}.0"
    )
    lines.append(
        f'hermes_agent_operation_duration_seconds_count{{operation="llm"}} {len(_OBSERVATIONS)}.0'
    )
    lines.append(f'hermes_agent_operation_duration_seconds_sum{{operation="llm"}} {total:.6f}')
    lines.append("# TYPE hermes_agent_operations_total counter")
    lines.append(f'hermes_agent_operations_total{{operation="llm",outcome="ok"}} {max(1, _SCRAPE_INDEX)}.0')
    lines.append(
        f'hermes_agent_operations_total{{operation="turn",outcome="completed"}} {max(1, _SCRAPE_INDEX)}.0'
    )
    lines.append("# TYPE lab_otel_queue_spans gauge")
    lines.append("lab_otel_queue_spans 0.0")
    return "\n".join(lines) + "\n", None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _record(self, accept, served):
        if not NEG_LOG:
            return
        entry = {
            "method": self.command,
            "path": self.path,
            "accept": accept,
            "served_content_type": served,
        }
        with open(NEG_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def do_GET(self):
        accept = self.headers.get("Accept", "")
        if self.path != "/metrics":
            self._record(accept, None)
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"not found\n")
            return
        if "application/openmetrics-text" in accept:
            body, _duration = exposition(openmetrics=True)
            content_type = (
                "application/openmetrics-text; version=1.0.0; charset=utf-8; escaping=underscores"
            )
        else:
            body, _duration = exposition(openmetrics=False)
            content_type = "text/plain; version=0.0.4; charset=utf-8"
        data = body.encode()
        self._record(accept, content_type)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 19465
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"fixture exporter listening on 127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()