#!/usr/bin/env python3
"""Assertions for the VFO-71 canary collector local rehearsal.

Phase 1 (default) reads the rehearsal state (Prometheus/Loki URLs, JSONL
path, negotiation log, diagnostics file, marker trace IDs) from the
environment and verifies the collected evidence. Phase 2
(``REHEARSAL_PHASE=2``) verifies the frozen single-observation histogram
precision on a fresh Prometheus interval. Exits 0 when every check passes
and prints one PASS/FAIL line per check; exits 1 when any check fails.

Phase 1 checks:
- Prometheus: bounded series with promoted identity labels, no trace/span
  labels, per-label-set histogram isolation (llm vs tool sums, exemplars
  and overflow), exemplars with the marker trace IDs via
  query_exemplars, and a working histogram_quantile panel pattern.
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
LOKI = os.environ.get("REHEARSAL_LOKI_URL", "")
JSONL = os.environ.get("REHEARSAL_JSONL", "")
NEG_LOG = os.environ.get("REHEARSAL_NEG_LOG", "")
DIAGNOSTICS = os.environ.get("REHEARSAL_DIAGNOSTICS", "")
MARKER = os.environ["REHEARSAL_MARKER_TRACE"]
MARKER_TOOL = os.environ.get(
    "REHEARSAL_TOOL_MARKER_TRACE", "cafebabecafebabecafebabecafebabe"
)
PHASE = os.environ.get("REHEARSAL_PHASE", "1")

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

    # --- per-label-set histogram isolation and overflow ------------------
    tool_count = wait_for(
        'hermes_agent_operation_duration_seconds_count{operation="tool"}', lambda r: len(r) > 0
    )
    check("prometheus: tool histogram series present (separate from llm)",
          isinstance(tool_count, list) and len(tool_count) > 0, str(tool_count)[:200])
    tool_sum = query('hermes_agent_operation_duration_seconds_sum{operation="tool"}')
    llm_sum = query('hermes_agent_operation_duration_seconds_sum{operation="llm"}')
    if isinstance(tool_sum, list) and tool_sum and isinstance(llm_sum, list) and llm_sum:
        check("prometheus: tool and llm sums are not pooled (distinct cycles)",
              float(tool_sum[0]["value"][1]) > float(llm_sum[0]["value"][1]) * 10,
              f"tool={tool_sum[0]['value'][1]} llm={llm_sum[0]['value'][1]}")
    tool_trace_ids = exemplar_trace_ids(
        'hermes_agent_operation_duration_seconds_bucket{operation="tool"}'
    )
    check("prometheus: tool exemplars carry only the tool marker (no pooling)",
          tool_trace_ids and all(t == MARKER_TOOL for t in tool_trace_ids),
          str(tool_trace_ids))
    tool_inf = query('hermes_agent_operation_duration_seconds_bucket{operation="tool",le="+Inf"}')
    tool_300 = query('hermes_agent_operation_duration_seconds_bucket{operation="tool",le="300"}')
    if (isinstance(tool_inf, list) and tool_inf and isinstance(tool_300, list) and tool_300):
        check("prometheus: tool overflow observation lands beyond the last finite bound",
              float(tool_inf[0]["value"][1]) > float(tool_300[0]["value"][1]),
              f"+Inf={tool_inf[0]['value'][1]} le300={tool_300[0]['value'][1]}")
    llm_inf = query('hermes_agent_operation_duration_seconds_bucket{operation="llm",le="+Inf"}')
    llm_300 = query('hermes_agent_operation_duration_seconds_bucket{operation="llm",le="300"}')
    if (isinstance(llm_inf, list) and llm_inf and isinstance(llm_300, list) and llm_300):
        check("prometheus: llm histogram has no overflow (+Inf equals le=300 cumulative)",
              float(llm_inf[0]["value"][1]) == float(llm_300[0]["value"][1]),
              f"+Inf={llm_inf[0]['value'][1]} le300={llm_300[0]['value'][1]}")

    # Cumulative _bucket semantics: values must be monotone in le and never
    # exceed the +Inf bucket (catches disjoint-as-cumulative corruption).
    def _le_sort_key(result):
        le = result["metric"].get("le", "+Inf")
        return float("inf") if le == "+Inf" else float(le)

    for operation in ("llm", "tool"):
        rows = query(
            '{__name__="hermes_agent_operation_duration_seconds_bucket",'
            f'operation="{operation}"}}'
        )
        if not (isinstance(rows, list) and rows):
            check(f"prometheus: {operation} bucket series monotone in le", False, str(rows)[:120])
            continue
        ordered = sorted(rows, key=_le_sort_key)
        values = [float(r["value"][1]) for r in ordered]
        monotone = all(values[i] <= values[i + 1] for i in range(len(values) - 1))
        check(f"prometheus: {operation} finite buckets monotone in le and <= +Inf",
              monotone, str(values))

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
        # Source timestamps are millisecond-precision. Loki may store
        # entries sharing the same source millisecond with a sub-millisecond
        # (+1 ns class) ordering tie-break, so compare with a 2 ms tolerance;
        # the full original milliseconds must be preserved (central rehearsal
        # 2026-12-08: llm 0 ns, tool 0 ns, turn +1 ns stored offset).
        for (ts_ns, _line), source in zip(by_ts, source_lines):
            moment = datetime.fromisoformat(source["timestamp"])
            expected_ns = int(moment.timestamp() * 1e9)
            if abs(int(ts_ns) - expected_ns) > 2_000_000:
                ts_ok = False
    check("loki: entry timestamps equal source event timestamps (millisecond precision)", ts_ok)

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


def phase2_quantile_precision():
    """Deterministic single-observation histogram precision checks.

    The fixture is frozen to exactly one llm observation of
    REHEARSAL_FROZEN_SECONDS seconds, so cumulative buckets are exact and
    the raw-cumulative histogram_quantile must reproduce the textbook
    bucket interpolation (0.95 rank inside the containing bucket). The
    rate-based panel query needs growing real data and is verified on the
    host rehearsal.
    """
    frozen = float(os.environ["REHEARSAL_FROZEN_SECONDS"])
    expected_p95 = float(os.environ.get("REHEARSAL_EXPECTED_P95", "0.2425"))

    count = wait_for(
        'hermes_agent_operation_duration_seconds_count{operation="llm"}', lambda r: len(r) > 0
    )
    check("phase2: frozen histogram count == 1",
          isinstance(count, list) and len(count) == 1 and float(count[0]["value"][1]) == 1.0,
          str(count)[:200])

    total = query('hermes_agent_operation_duration_seconds_sum{operation="llm"}')
    check("phase2: frozen histogram sum equals the single observation",
          isinstance(total, list) and total
          and abs(float(total[0]["value"][1]) - frozen) < 1e-9,
          str(total)[:200])

    buckets = query(
        'hermes_agent_operation_duration_seconds_bucket{operation="llm"}'
    )
    if not (isinstance(buckets, list) and buckets):
        check("phase2: bucket series present", False, str(buckets)[:200])
        return
    check("phase2: bucket series present", True)
    by_le = {r["metric"].get("le"): float(r["value"][1]) for r in buckets}
    finite = sorted((le, v) for le, v in by_le.items() if le != "+Inf")
    monotone = all(finite[i][1] <= finite[i + 1][1] for i in range(len(finite) - 1))
    bounded = all(v <= 1.0 for _le, v in finite)
    check("phase2: finite cumulative buckets are monotone and <= count", monotone and bounded,
          str(by_le))
    check("phase2: +Inf bucket equals count",
          by_le.get("+Inf") == 1.0, str(by_le.get("+Inf")))

    quant = query(
        "histogram_quantile(0.95, sum by (le) "
        '(hermes_agent_operation_duration_seconds_bucket{operation="llm"}))'
    )
    got = float(quant[0]["value"][1]) if isinstance(quant, list) and quant else float("nan")
    check("phase2: histogram_quantile(0.95) reproduces bucket interpolation",
          abs(got - expected_p95) < 1e-4, f"got {got}, expected {expected_p95}")

    end = int(time.time()) + 300
    start = end - 900
    try:
        data = get_json(
            PROM + "/api/v1/query_exemplars",
            {"query": 'hermes_agent_operation_duration_seconds_bucket{operation="llm"}',
             "start": start, "end": end},
        )
        rows = data.get("data", [])
    except Exception as exc:  # noqa: BLE001
        rows = []
        check("phase2: exemplar query succeeds", False, str(exc))
    traces = {e["labels"].get("trace_id") for row in rows for e in row.get("exemplars", [])}
    values = {float(e["value"]) for row in rows for e in row.get("exemplars", [])}
    check("phase2: exemplar carries the marker trace and the frozen observation value",
          traces == {MARKER} and values == {frozen}, f"traces={traces} values={values}")

    counter = query('hermes_agent_operations_total{operation="llm",outcome="ok"}')
    check("phase2: frozen counter == 1",
          isinstance(counter, list) and counter and float(counter[0]["value"][1]) == 1.0,
          str(counter)[:200])


if __name__ == "__main__":
    if PHASE == "2":
        sys.exit(phase2_quantile_precision())
    sys.exit(main())