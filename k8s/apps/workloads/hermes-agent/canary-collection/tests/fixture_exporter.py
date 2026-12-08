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
  counters increase, histogram observations accumulate, the tool operation
  runs its own latency cycle (including one observation beyond the last
  finite bound, exercising overflow) with its own exemplar trace marker,
  and every scrape records one fresh observation whose exemplar timestamp
  is the current time;
- ``FIXTURE_FROZEN_SECONDS=<v>`` freezes the exposition to exactly one
  llm observation of ``<v>`` seconds (counter 1, same exemplar on every
  scrape) for the deterministic quantile-precision phase;
- records every request's Accept header and served content type to the
  file named by ``FIXTURE_NEG_LOG`` as OpenMetrics-negotiation evidence.

The fixture exposition mirrors the bounded PR56 metric families. It
contains no payload-like content.
"""

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MARKER_TRACE = os.environ.get("FIXTURE_TRACE_ID", "deadbeefdeadbeefdeadbeefdeadbeef")
MARKER_TOOL_TRACE = os.environ.get(
    "FIXTURE_TOOL_TRACE_ID", "cafebabecafebabecafebabecafebabe"
)
MARKER_SPAN = os.environ.get("FIXTURE_SPAN_ID", "deadbeefdeadbeef")
FROZEN_SECONDS = os.environ.get("FIXTURE_FROZEN_SECONDS", "")
NEG_LOG = os.environ.get("FIXTURE_NEG_LOG", "")

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
_LL_CYCLE = (0.42, 1.7, 0.08, 0.9)
_TOOL_CYCLE = (0.75, 400.0, 0.2, 2.5)

_STARTED = time.time()
_LL_OBSERVATIONS = []
_TOOL_OBSERVATIONS = []
_SCRAPE_INDEX = 0


def _record():
    global _SCRAPE_INDEX
    if FROZEN_SECONDS:
        frozen = float(FROZEN_SECONDS)
        if not _LL_OBSERVATIONS:
            _LL_OBSERVATIONS.append((time.time(), frozen))
        return
    _LL_OBSERVATIONS.append((time.time(), _LL_CYCLE[_SCRAPE_INDEX % len(_LL_CYCLE)]))
    _TOOL_OBSERVATIONS.append((time.time(), _TOOL_CYCLE[_SCRAPE_INDEX % len(_TOOL_CYCLE)]))
    _SCRAPE_INDEX += 1


def _bucket_lines(metric, observations, operation, marker_trace=None):
    """Emit true cumulative _bucket values (Prometheus semantics).

    Each observation increments the disjoint count of its containing
    bucket; the served bucket values are the running cumulative sums,
    matching what prometheus_client and the real plugin expose.
    """
    disjoint = [0] * len(BUCKETS)
    total = 0.0
    last_value = None
    last_ts = None
    for ts, value in observations:
        total += value
        last_value = value
        last_ts = ts
        for j, bound in enumerate(BUCKETS):
            if value <= bound:
                disjoint[j] += 1
                break
        # Observations beyond the last finite bound belong only to +Inf
        # (len(observations) below), exactly like prometheus_client.
    counts = []
    running = 0
    for value in disjoint:
        running += value
        counts.append(running)
    exemplar_index = None
    if marker_trace is not None:
        for j, bound in enumerate(BUCKETS):
            if last_value is not None and last_value <= bound:
                exemplar_index = j
                break
    lines = []
    for i, bound in enumerate(BUCKETS):
        annotation = ""
        if exemplar_index == i and observations:
            annotation = (
                f' # {{trace_id="{marker_trace}",span_id="{MARKER_SPAN}"}} '
                f"{last_value:.6g} {last_ts:.6f}"
            )
        lines.append(
            f'{metric}_bucket{{le="{bound}",operation="{operation}"}} {counts[i]}.0{annotation}'
        )
    inf_annotation = ""
    if (
        marker_trace is not None
        and observations
        and exemplar_index is None
        and last_value is not None
        and last_value > BUCKETS[-1]
    ):
        inf_annotation = (
            f' # {{trace_id="{marker_trace}",span_id="{MARKER_SPAN}"}} '
            f"{last_value:.6g} {last_ts:.6f}"
        )
    lines.append(
        f'{metric}_bucket{{le="+Inf",operation="{operation}"}} {len(observations)}.0'
        f"{inf_annotation}"
    )
    lines.append(f'{metric}_count{{operation="{operation}"}} {len(observations)}.0')
    lines.append(f'{metric}_sum{{operation="{operation}"}} {total:.6f}')
    return lines


def exposition(openmetrics):
    _record()
    lines = [
        "# HELP hermes_agent_operation_duration_seconds Hermes agent operation duration",
        "# TYPE hermes_agent_operation_duration_seconds histogram",
    ]
    lines.extend(
        _bucket_lines("hermes_agent_operation_duration_seconds", _LL_OBSERVATIONS, "llm",
                      MARKER_TRACE)
    )
    if not FROZEN_SECONDS:
        lines.extend(
            _bucket_lines("hermes_agent_operation_duration_seconds", _TOOL_OBSERVATIONS, "tool",
                          MARKER_TOOL_TRACE)
        )
    if openmetrics:
        lines.append("# TYPE hermes_agent_operations counter")
        if FROZEN_SECONDS:
            lines.append(
                f'hermes_agent_operations_total{{operation="llm",outcome="ok"}} 1.0 '
                f'# {{trace_id="{MARKER_TRACE}"}} {float(FROZEN_SECONDS):.6g} '
                f"{_LL_OBSERVATIONS[-1][0]:.6f}"
            )
            lines.append(
                'hermes_agent_operations_total{operation="turn",outcome="completed"} 1.0'
            )
        else:
            lines.append(
                f'hermes_agent_operations_total{{operation="llm",outcome="ok"}} '
                f"{len(_LL_OBSERVATIONS)}.0 "
                f'# {{trace_id="{MARKER_TRACE}"}} {_LL_OBSERVATIONS[-1][1]:.6g} '
                f"{_LL_OBSERVATIONS[-1][0]:.6f}"
            )
            lines.append(
                f'hermes_agent_operations_total{{operation="turn",outcome="completed"}} '
                f"{len(_TOOL_OBSERVATIONS)}.0"
            )
        lines.append("# TYPE lab_otel_queue_spans gauge")
        lines.append("lab_otel_queue_spans 0.0")
        lines.append("# EOF")
        return "\n".join(lines) + "\n"
    # text/plain 0.0.4: no exemplar annotations, same cumulative values.
    text = [
        "# HELP hermes_agent_operation_duration_seconds Hermes agent operation duration",
        "# TYPE hermes_agent_operation_duration_seconds histogram",
    ]
    text.extend(
        _bucket_lines("hermes_agent_operation_duration_seconds", _LL_OBSERVATIONS, "llm")
    )
    if not FROZEN_SECONDS:
        text.extend(
            _bucket_lines("hermes_agent_operation_duration_seconds", _TOOL_OBSERVATIONS, "tool")
        )
    text.append("# TYPE hermes_agent_operations_total counter")
    text.append(
        f'hermes_agent_operations_total{{operation="llm",outcome="ok"}} '
        f"{len(_LL_OBSERVATIONS)}.0"
    )
    text.append(
        f'hermes_agent_operations_total{{operation="turn",outcome="completed"}} '
        f"{len(_TOOL_OBSERVATIONS)}.0"
    )
    text.append("# TYPE lab_otel_queue_spans gauge")
    text.append("lab_otel_queue_spans 0.0")
    return "\n".join(text) + "\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _record_request(self, accept, served):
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
            self._record_request(accept, None)
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"not found\n")
            return
        if "application/openmetrics-text" in accept:
            body = exposition(openmetrics=True)
            content_type = (
                "application/openmetrics-text; version=1.0.0; charset=utf-8; escaping=underscores"
            )
        else:
            body = exposition(openmetrics=False)
            content_type = "text/plain; version=0.0.4; charset=utf-8"
        data = body.encode()
        self._record_request(accept, content_type)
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