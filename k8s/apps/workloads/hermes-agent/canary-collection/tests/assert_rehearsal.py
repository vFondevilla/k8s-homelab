#!/usr/bin/env python3
"""Assertions for the VFO-71 canary collector local rehearsal.

Reads the rehearsal state (Prometheus/Loki URLs, JSONL path, negotiation
log, diagnostics file, marker trace ID) from the environment and verifies
the collected evidence. Exits 0 when every check passes and prints one
PASS/FAIL line per check; exits 1 when any check fails.

Checks:
- Prometheus: bounded series with promoted identity labels, no trace/span
  labels, histogram reconstruction, counter/gauge series, exemplars with
  the marker trace ID via query_exemplars, and a working
  histogram_quantile panel pattern.
- Loki: indexed label set stays bounded (no trace_id/span_id/event/
  filename), three source events with preserved source timestamps,
  unchanged JSON lines and structured metadata trace IDs.
- Negotiation: collector scrapes negotiated application/openmetrics-text
  and received OpenMetrics content types.
- Diagnostics: sanitized cycle events report successful exports with
  exemplars and no parse errors.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

PROM = os.environ["REHEARSAL_PROM_URL"]
LOKI = os.environ["REHEARSAL_LOKI_URL"]
JSONL = os.environ["REHEARSAL_JSONL"]
NEG_LOG = os.environ["REHEARSAL_NEG_LOG"]
DIAGNOSTICS = os.environ["REHEARSAL_DIAGNOSTICS"]
MARKER = os.environ["REHEARSAL_MARKER_TRACE"]

failures = []


def check(name, ok, detail=""):
    line = f"{'PASS' if ok else 'FAIL'}: {name}"
    if detail and not ok:
        line += f" ({detail})"
    print(line, flush=True)
    if not ok:
        failures.append(name)


def get_json(url, params=None):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=15) as resp:
        return json.load(resp)


def query(expr):
    data = get_json(PROM + "/api/v1/query", {"query": expr})
    if data.get("status") != "success":
        raise RuntimeError(data)
    return data["data"]["result"]


def wait_for(expr, predicate, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = query(expr)
            if predicate(last):
                return last
        except Exception as exc:  # noqa: BLE001 - rehearsal reports the error
            last = f"error: {exc}"
        time.sleep(1)
    return last


def exemplar_trace_ids(expr, timeout=15):
    end = int(time.time()) + 300
    start = end - 900
    deadline = time.time() + timeout
    rows = []
    while time.time() < deadline:
        try:
            data = get_json(
                PROM + "/api/v1/query_exemplars",
                {"query": expr, "start": start, "end": end},
            )
            if data.get("status") == "success":
                rows = data["data"]
                if rows:
                    break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return sorted(
        {
            exemplar["labels"].get("trace_id", "")
            for row in rows
            for exemplar in row.get("exemplars", [])
        }
    )


def loki_get(path, params=None):
    data = get_json(LOKI + path, params)
    if data.get("status") != "success":
        raise RuntimeError(data)
    # Loki 3.6.7 omits "data" entirely for empty label stores.
    return data.get("data", [])


def main():
    # --- Prometheus series and labels ---------------------------------
    result = wait_for(
        'hermes_agent_operation_duration_seconds_count{operation="llm"}',
        lambda r: len(r) > 0,
    )
    present = isinstance(result, list) and len(result) > 0
    check("prometheus: duration _count series present", present, str(result)[:200])
    if present:
        labels = result[0]["metric"]
        check("prometheus: host_name promoted", labels.get("host_name") == "hermes-agent", str(labels))
        check("prometheus: service_name promoted", labels.get("service_name") == "hermes-agent", str(labels))
        check("prometheus: deployment_environment_name promoted",
              labels.get("deployment_environment_name") == "homelab", str(labels))
        check("prometheus: no trace/span label on series",
              not any("trace" in k or "span" in k for k in labels), str(labels))

    result = wait_for(
        'hermes_agent_operations_total{operation="llm",outcome="ok"}', lambda r: len(r) > 0
    )
    check("prometheus: counter series present", isinstance(result, list) and len(result) > 0,
          str(result)[:200])

    result = wait_for(
        'hermes_agent_operation_duration_seconds_bucket{le="0.5",operation="llm"}',
        lambda r: len(r) > 0,
    )
    check("prometheus: histogram bucket reconstructed", isinstance(result, list) and len(result) > 0,
          str(result)[:200])

    result = wait_for(
        'hermes_agent_operation_duration_seconds_sum{operation="llm"}', lambda r: len(r) > 0
    )
    check("prometheus: histogram _sum present", isinstance(result, list) and len(result) > 0)

    result = wait_for("lab_otel_queue_spans", lambda r: len(r) > 0)
    check("prometheus: gauge series present", isinstance(result, list) and len(result) > 0)

    # --- exemplars ------------------------------------------------------
    bucket_trace_ids = exemplar_trace_ids(
        'hermes_agent_operation_duration_seconds_bucket{operation="llm"}'
    )
    check("prometheus: query_exemplars returns histogram exemplar", bool(bucket_trace_ids),
          str(bucket_trace_ids))
    check("prometheus: histogram exemplar trace_id equals rehearsal marker",
          bucket_trace_ids == [MARKER], str(bucket_trace_ids))

    counter_trace_ids = exemplar_trace_ids(
        'hermes_agent_operations_total{operation="llm",outcome="ok"}'
    )
    check("prometheus: counter exemplar carries marker trace_id",
          counter_trace_ids == [MARKER], str(counter_trace_ids))

    # --- histogram_quantile panel pattern (VFO-75) -----------------------
    quant = wait_for(
        'histogram_quantile(0.9, sum by (le) (rate(hermes_agent_operation_duration_seconds_bucket[1m])))',
        lambda r: len(r) > 0 and r[0]["value"][1] not in ("NaN", ""),
        timeout=15,
    )
    check("prometheus: histogram_quantile panel pattern returns a value",
          isinstance(quant, list) and len(quant) > 0 and quant[0]["value"][1] not in ("NaN", ""),
          str(quant)[:200])

    # --- Loki indexed labels --------------------------------------------
    labels = loki_get("/loki/api/v1/labels")
    check("loki: bounded indexed labels",
          set(labels) == {"collector", "service_name", "deployment_environment_name"},
          str(labels))

    end_ns = str((int(time.time()) + 300) * 10**9)
    start_ns = str((int(time.time()) - 900) * 10**9)
    data = loki_get(
        "/loki/api/v1/query_range",
        {"query": '{collector="hermes-canary"}', "start": start_ns, "end": end_ns},
    )
    streams = data.get("result", [])
    entries = [entry for stream in streams for entry in stream.get("values", [])]
    check("loki: three canary events collected", len(entries) == 3, str(len(entries)))

    with open(JSONL, encoding="utf-8") as fh:
        source_lines = [json.loads(line) for line in fh if line.strip()]
    check("rehearsal JSONL has three source events", len(source_lines) == 3)

    line_ok = True
    for _ts, line in entries:
        try:
            parsed = json.loads(line)
        except ValueError:
            line_ok = False
            continue
        if parsed.get("trace_id") != MARKER:
            line_ok = False
    check("loki: JSON lines preserved with marker trace_id", line_ok)

    stream_labels_ok = True
    sm_found = False
    for stream_entry in streams:
        stream_map = stream_entry.get("stream", {})
        if not {"collector", "service_name", "deployment_environment_name"} <= set(stream_map):
            stream_labels_ok = False
        unexpected = set(stream_map) - {
            "collector",
            "service_name",
            "deployment_environment_name",
            "trace_id",
            "span_id",
            "event",
            "detected_level",
        }
        if unexpected:
            stream_labels_ok = False
        if stream_map.get("trace_id") == MARKER:
            sm_found = True
    check("loki: stream labels bounded (IDs ride as structured metadata)", stream_labels_ok)
    check("loki: trace_id available as structured metadata", sm_found)

    by_ts = sorted(entries, key=lambda e: int(e[0]))
    ts_ok = len(by_ts) == len(source_lines) > 0
    if ts_ok:
        for (ts_ns, _line), source in zip(by_ts, source_lines):
            moment = datetime.fromisoformat(source["timestamp"])
            expected_ns = int(moment.timestamp() * 1e9)
            if abs(int(ts_ns) - expected_ns) > 2_000_000:
                ts_ok = False
    check("loki: entry timestamps equal source event timestamps", ts_ok)

    # --- negotiation evidence -------------------------------------------
    neg_entries = []
    with open(NEG_LOG, encoding="utf-8") as fh:
        for raw in fh:
            if raw.strip():
                neg_entries.append(json.loads(raw))
    openmetrics_scrapes = [
        e for e in neg_entries
        if e.get("accept") and "application/openmetrics-text" in e["accept"]
    ]
    check("negotiation: collector scraped with OpenMetrics accept",
          len(openmetrics_scrapes) >= 1, str(neg_entries[-3:]))
    check("negotiation: every OpenMetrics scrape got an OpenMetrics content type",
          all(
            (e.get("served_content_type") or "").startswith("application/openmetrics-text")
            for e in openmetrics_scrapes
          ),
          str(neg_entries[-3:]))

    # --- diagnostics -------------------------------------------------------
    events = []
    with open(DIAGNOSTICS, encoding="utf-8") as fh:
        for raw in fh:
            if raw.strip():
                events.append(json.loads(raw))
    cycle_events = [e for e in events if e.get("event") == "cycle"]
    check("diagnostics: at least one cycle recorded", bool(cycle_events), str(events[-3:]))
    check("diagnostics: exports succeeded",
          all(e.get("export_status") == 200 for e in cycle_events), str(cycle_events[-2:]))
    check("diagnostics: exemplars exported",
          any(e.get("exemplars", 0) > 0 for e in cycle_events), str(cycle_events[-2:]))
    check("diagnostics: no parse errors",
          all(e.get("parse_errors", 0) == 0 for e in cycle_events), str(cycle_events[-2:]))
    check("diagnostics: clean stop",
          any(e.get("event") == "stop" and e.get("exit_code") == 0 for e in events),
          str(events[-2:]))

    if failures:
        print(f"\n{len(failures)} check(s) failed: {failures}", file=sys.stderr)
        return 1
    print("\nAll rehearsal checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())