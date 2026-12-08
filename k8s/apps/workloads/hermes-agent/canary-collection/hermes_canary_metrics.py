#!/usr/bin/env python3
"""VFO-71 scoped Hermes canary metrics bridge.

Short-lived, explicitly enabled collector half for the real Hermes
foreground canary. It scrapes ONLY the lab-telemetry plugin's loopback
OpenMetrics endpoint (PR56 contract: ``http://127.0.0.1:9465/metrics``,
GET only, loopback-only listener), negotiates
``application/openmetrics-text`` so sampled exemplars are exposed, converts
the bounded PR56 metric families to OTLP/JSON and POSTs them to an
explicitly provided Prometheus native OTLP receiver URL
(``.../api/v1/otlp/v1/metrics``).

Why OTLP and not remote write: the pinned Prometheus 3.1.0 remote-write
receiver is not enabled in the live management values, while the native
OTLP receiver is live (the gateway transport). That receiver stores
exemplars for OTLP Sum and Histogram datapoints but not Gauges, so
counters become Sums, histograms become Histograms and gauges stay
Gauges. Histogram conversion follows the OTLP receiver contract: scraped
cumulative ``_bucket`` values become disjoint ``bucketCounts`` plus one
final overflow element (sum == count), the scraped ``_count`` becomes the
``count`` field the receiver uses for ``+Inf``, and every non-``le``
label set becomes its own datapoint with its own exemplars. Metric names
are sent exactly as scraped; the receiver applies the configured suffix
strategy.

Privacy and boundedness contract:

- The scrape target must be loopback; the listener never leaves the host.
- Trace/span IDs travel only as exemplar attributes, never as series
  labels. The exposition carries no payload bodies, prompts or tool text
  by source contract; this tool adds none and logs no response bodies.
- Resource identity is explicit: host.name, service.name and
  deployment.environment.name are required arguments. No cluster identity
  is invented for this standalone host.
- Retries are finite and in-memory (three attempts, 1s/2s/4s backoff),
  far below the five-minute freshness bound; no persistent queue or WAL.
  A failed cycle after the retry budget exits non-zero with a diagnostic.
- The run is bounded by --duration (hard cap one hour) and a datapoint
  guard; the process exits and leaves no listener, route or daemon.

Diagnostics are single-line JSON events on stderr (optionally mirrored to
--diagnostics-file) and contain no bodies, credentials or URLs with user
info. Exit codes: 0 success, 2 usage/config, 3 export failure, 4
content-type/negotiation failure, 5 scrape failure, 6 datapoint guard.
"""

import argparse
import ipaddress
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SCRAPE_RETRIES = 3
RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)
HTTP_TIMEOUT_SECONDS = 10.0
MAX_DURATION_SECONDS = 3600
MAX_DATA_POINTS = 20000
SCOPE_NAME = "vfo71.hermes.canary.bridge"
AGGREGATION_TEMPORALITY_CUMULATIVE = 2
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
HEX_TRACE_LEN = 32
HEX_SPAN_LEN = 16
SCRAPE_ACCEPT = (
    "application/openmetrics-text;version=1.0.0;q=1.0,"
    "text/plain;version=0.0.4;q=0.9,*/*;q=0.1"
)

_EXIT_OK = 0
_EXIT_USAGE = 2
_EXIT_EXPORT = 3
_EXIT_NEGOTIATION = 4
_EXIT_SCRAPE = 5
_EXIT_GUARD = 6


class CollectorError(Exception):
    def __init__(self, exit_code, diagnostic):
        super().__init__(diagnostic)
        self.exit_code = exit_code
        self.diagnostic = diagnostic


def _die(exit_code, diagnostic):
    raise CollectorError(exit_code, diagnostic)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            newurl, code, "redirects are rejected by the canary collector", headers, fp
        )


_OPENER = urllib.request.build_opener(_NoRedirect)


def _is_loopback(host):
    if host in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_scrape_target(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "http":
        _die(_EXIT_USAGE, f"scrape target must be http:// (got {parsed.scheme!r})")
    if not parsed.hostname or not _is_loopback(parsed.hostname):
        _die(_EXIT_USAGE, "scrape target must be loopback; the plugin listener is loopback-only")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        _die(_EXIT_USAGE, "scrape target must not carry query, fragment or credentials")


def _validate_otlp_url(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        _die(_EXIT_USAGE, "OTLP URL must be http(s)")
    if parsed.username or parsed.password:
        _die(_EXIT_USAGE, "OTLP URL must not carry credentials")
    if parsed.query or parsed.fragment:
        _die(_EXIT_USAGE, "OTLP URL must not carry query or fragment")
    if not parsed.hostname:
        _die(_EXIT_USAGE, "OTLP URL must include a host")


def _unescape(value):
    out = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append({"n": "\n", "\\": "\\", '"': '"'}.get(nxt, "\\" + nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_label_list(text):
    """Parse ``k="v",k2="v2"`` honoring quotes and escapes. Returns dict."""
    labels = {}
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in " ,":
            i += 1
        if i >= n:
            break
        eq = text.find("=", i)
        if eq < 0:
            raise ValueError(f"malformed label list at {i}")
        key = text[i:eq].strip()
        if not key:
            raise ValueError("empty label key")
        i = eq + 1
        while i < n and text[i] == " ":
            i += 1
        if i >= n or text[i] != '"':
            raise ValueError(f"expected quoted value for label {key}")
        i += 1
        buf = []
        closed = False
        while i < n:
            ch = text[i]
            if ch == "\\":
                buf.append(text[i : i + 2])
                i += 2
                continue
            if ch == '"':
                i += 1
                closed = True
                break
            buf.append(ch)
            i += 1
        if not closed:
            raise ValueError(f"unterminated value for label {key}")
        labels[key] = _unescape("".join(buf))
    return labels


def _find_block_end(text, start):
    """Index of the } closing the quote-aware block starting at text[start]=='{'."""
    if start >= len(text) or text[start] != "{":
        return None
    in_quotes = False
    escaped = False
    for pos in range(start + 1, len(text)):
        ch = text[pos]
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if ch == "}" and not in_quotes:
            return pos
    return None


_SAMPLE_HEAD = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)")


def _parse_value(token):
    try:
        return float(token)
    except ValueError:
        return None


def parse_exposition(text):
    """Parse an OpenMetrics/Prometheus text exposition.

    Returns ``(types, samples, errors)``: TYPE-line name -> type, parsed
    samples (``name``, ``labels``, ``value``, optional ``exemplar`` with
    ``attrs``/``value``/``timestamp``), and skipped-line diagnostics.
    """
    types = {}
    samples = []
    errors = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            parts = line.split()
            if len(parts) >= 3 and parts[1] == "TYPE":
                types[parts[2]] = parts[3] if len(parts) > 3 else "unknown"
            continue
        match = _SAMPLE_HEAD.match(line)
        if not match:
            errors.append(f"line {lineno}: unrecognized sample start")
            continue
        name = match.group(1)
        rest = line[match.end() :]
        labels = {}
        if rest.startswith("{"):
            end = _find_block_end(rest, 0)
            if end is None:
                errors.append(f"line {lineno}: unterminated label set")
                continue
            try:
                labels = _parse_label_list(rest[1:end])
            except ValueError as exc:
                errors.append(f"line {lineno}: {exc}")
                continue
            rest = rest[end + 1 :]
        pieces = rest.split(None, 1)
        if not pieces:
            errors.append(f"line {lineno}: missing value")
            continue
        value = _parse_value(pieces[0])
        if value is None:
            errors.append(f"line {lineno}: unparseable value")
            continue
        sample = {"name": name, "labels": labels, "value": value, "exemplar": None}
        remainder = pieces[1].strip() if len(pieces) > 1 else ""
        if remainder.startswith("#"):
            annotation = remainder[1:].strip()
            try:
                if annotation.startswith("{"):
                    brace = _find_block_end(annotation, 0)
                    if brace is None:
                        raise ValueError("unterminated exemplar attributes")
                    attrs_text = annotation[1:brace]
                    after = annotation[brace + 1 :].split()
                else:
                    attrs_text = ""
                    after = annotation.split()
                exemplar_value = _parse_value(after[0]) if after else None
                if exemplar_value is None:
                    raise ValueError("exemplar value missing")
                sample["exemplar"] = {
                    "attrs": _parse_label_list(attrs_text) if attrs_text else {},
                    "value": exemplar_value,
                    "timestamp": _parse_value(after[1]) if len(after) > 1 else None,
                }
            except (ValueError, IndexError) as exc:
                errors.append(f"line {lineno}: malformed exemplar annotation ({exc})")
        samples.append(sample)
    return types, samples, errors


def _is_hex(value, length):
    return len(value) == length and all(ch in "0123456789abcdefABCDEF" for ch in value)


def _key_value(key, value):
    return {"key": key, "value": {"stringValue": str(value)}}


def _attributes(labels):
    return [_key_value(k, v) for k, v in sorted(labels.items())]


def _otlp_exemplar(exemplar, fallback_ts_ns):
    attrs = exemplar.get("attrs") or {}
    out = {
        "timeUnixNano": str(
            int(float(exemplar["timestamp"]) * 1e9) if exemplar.get("timestamp") else fallback_ts_ns
        ),
        "asDouble": float(exemplar["value"]),
    }
    filtered = {}
    for key, value in attrs.items():
        if key == "trace_id" and _is_hex(value, HEX_TRACE_LEN):
            out["traceId"] = value.lower()
        elif key == "span_id" and _is_hex(value, HEX_SPAN_LEN):
            out["spanId"] = value.lower()
        else:
            filtered[key] = value
    if filtered:
        out["filteredAttributes"] = [_key_value(k, v) for k, v in sorted(filtered.items())]
    return out


def _datapoint(labels, ts_ns, value, exemplar=None):
    dp = {
        "timeUnixNano": str(ts_ns),
        "attributes": _attributes(labels),
        "asDouble": float(value),
    }
    if exemplar is not None:
        dp["exemplars"] = [exemplar]
    return dp


def _data_points(metric):
    for key in ("sum", "gauge", "histogram"):
        section = metric.get(key)
        if isinstance(section, dict):
            return section.get("dataPoints", [])
    return []


def group_families(types, samples):
    """Group parsed samples into counter/gauge/histogram buckets.

    Metric names are preserved exactly as scraped. Returns
    ``(counters, gauges, histograms, skipped)`` where counters/gauges map
    wire name -> list of samples and histograms map
    ``(base name, non-le label tuple)`` -> group dict with buckets/sum/
    count/exemplars, so every series label set keeps its own counts,
    sum, bounds and exemplars.
    """
    counters = {}
    gauges = {}
    histograms = {}
    skipped = []

    def histogram_group(base, labels):
        label_key = tuple(sorted((k, v) for k, v in labels.items() if k != "le"))
        return histograms.setdefault(
            (base, label_key),
            {
                "base": base,
                "labels": {k: v for k, v in labels.items() if k != "le"},
                "buckets": {},
                "sum": None,
                "count": None,
                "exemplars": [],
            },
        )

    for sample in samples:
        name = sample["name"]
        if name.endswith("_created"):
            continue
        if name.endswith("_bucket"):
            base = name[: -len("_bucket")]
            if types.get(base) != "histogram":
                skipped.append([name, "bucket without histogram TYPE"])
                continue
            le = sample["labels"].get("le")
            if le is None:
                skipped.append([name, "bucket without le"])
                continue
            try:
                bound = math.inf if le == "+Inf" else float(le)
            except ValueError:
                skipped.append([name, f"unparseable le {le!r}"])
                continue
            group = histogram_group(base, sample["labels"])
            group["buckets"][bound] = sample["value"]
            if sample.get("exemplar") is not None:
                group["exemplars"].append(sample["exemplar"])
            continue
        if name.endswith("_sum") or name.endswith("_count"):
            base = name.rsplit("_", 1)[0]
            if types.get(base) == "histogram":
                group = histogram_group(base, sample["labels"])
                if name.endswith("_sum"):
                    group["sum"] = sample["value"]
                else:
                    group["count"] = sample["value"]
                continue
        if name.endswith("_total") and types.get(name[: -len("_total")]) == "counter":
            counters.setdefault(name, []).append(sample)
            continue
        metric_type = types.get(name)
        if metric_type == "counter":
            counters.setdefault(name, []).append(sample)
            continue
        if metric_type == "gauge":
            gauges.setdefault(name, []).append(sample)
            continue
        if name.endswith("_total") and types.get(name) is None:
            skipped.append([name, "counter sample without TYPE"])
            continue
        skipped.append([name, f"no mapping for TYPE {metric_type!r}"])

    return counters, gauges, histograms, skipped


def build_otlp_payload(counters, gauges, histograms, resource, ts_ns):
    metrics = []
    datapoints = 0
    resource = sorted(resource, key=lambda kv: kv["key"])

    for name in sorted(counters):
        points = []
        for sample in counters[name]:
            exemplar = None
            if sample.get("exemplar") is not None:
                exemplar = _otlp_exemplar(sample["exemplar"], ts_ns)
            points.append(_datapoint(sample["labels"], ts_ns, sample["value"], exemplar))
        datapoints += len(points)
        metrics.append(
            {
                "name": name,
                "sum": {
                    "dataPoints": points,
                    "aggregationTemporality": AGGREGATION_TEMPORALITY_CUMULATIVE,
                    "isMonotonic": True,
                },
            }
        )

    for name in sorted(gauges):
        points = [
            _datapoint(sample["labels"], ts_ns, sample["value"]) for sample in gauges[name]
        ]
        datapoints += len(points)
        metrics.append({"name": name, "gauge": {"dataPoints": points}})

    groups_by_base = {}
    for key in sorted(histograms):
        groups_by_base.setdefault(histograms[key]["base"], []).append(histograms[key])

    for base in sorted(groups_by_base):
        points = []
        for group in groups_by_base[base]:
            # OpenMetrics _bucket samples are cumulative. OTLP
            # bucket_counts are disjoint per-bucket counts with one final
            # overflow element (len(bounds)+1, sum == count), which is what
            # the Prometheus OTLP receiver cumulative-sums back into
            # _bucket{le=...} series and takes +Inf from the count field.
            bounds = sorted(b for b in group["buckets"] if not math.isinf(b))
            disjoint = []
            previous = 0.0
            for bound in bounds:
                cumulative = group["buckets"][bound]
                disjoint.append(int(max(0.0, cumulative - previous)))
                previous = cumulative
            inf_bucket = group["buckets"].get(math.inf)
            count = group["count"]
            if count is None:
                if inf_bucket is not None:
                    count = inf_bucket
                elif bounds:
                    count = group["buckets"][bounds[-1]]
                else:
                    count = 0.0
            last_cumulative = group["buckets"][bounds[-1]] if bounds else 0.0
            overflow = int(max(0.0, count - last_cumulative))
            bucket_counts = [str(value) for value in disjoint] + [str(overflow)]
            point = {
                "timeUnixNano": str(ts_ns),
                "attributes": _attributes(group["labels"]),
                "count": str(int(count)),
                "explicitBounds": bounds,
                "bucketCounts": bucket_counts,
            }
            if group["sum"] is not None:
                point["sum"] = float(group["sum"])
            if group["exemplars"]:
                point["exemplars"] = [_otlp_exemplar(e, ts_ns) for e in group["exemplars"]]
            points.append(point)
        datapoints += len(points)
        metrics.append(
            {
                "name": base,
                "histogram": {
                    "dataPoints": points,
                    "aggregationTemporality": AGGREGATION_TEMPORALITY_CUMULATIVE,
                },
            }
        )

    if datapoints > MAX_DATA_POINTS:
        _die(_EXIT_GUARD, f"datapoint guard tripped: {datapoints} > {MAX_DATA_POINTS}")

    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": resource},
                "scopeMetrics": [{"scope": {"name": SCOPE_NAME}, "metrics": metrics}],
            }
        ]
    }


def count_payload(payload):
    metrics = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    points = 0
    exemplars = 0
    for metric in metrics:
        for dp in _data_points(metric):
            points += 1
            exemplars += len(dp.get("exemplars", []))
    return len(metrics), points, exemplars


def scrape(url):
    request = urllib.request.Request(url, headers={"Accept": SCRAPE_ACCEPT})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        content_type = (response.headers.get("Content-Type") or "").lower()
        body = response.read().decode("utf-8", errors="replace")
    return content_type, body


def check_openmetrics(content_type):
    if not content_type.startswith("application/openmetrics-text"):
        _die(
            _EXIT_NEGOTIATION,
            "endpoint did not negotiate application/openmetrics-text; "
            f"got {content_type!r} (exemplars require OpenMetrics)",
        )


def post_otlp(url, payload):
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    last_error = None
    for attempt in range(SCRAPE_RETRIES):
        if attempt:
            time.sleep(RETRY_BACKOFF_SECONDS[attempt - 1])
        request = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                response.read()
                if 200 <= response.status < 300:
                    return response.status, attempt + 1, None
                last_error = f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:200].decode("utf-8", errors="replace")
            last_error = f"HTTP {exc.code}: {detail}"
            if exc.code < 500 and exc.code != 429:
                return exc.code, attempt + 1, last_error
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = str(exc)
    return None, SCRAPE_RETRIES, last_error


def emit(diag_sink, event):
    line = json.dumps(event, separators=(",", ":"), sort_keys=True)
    print(line, file=sys.stderr, flush=True)
    if diag_sink is not None:
        diag_sink.write(line + "\n")
        diag_sink.flush()


def scrape_with_retries(url, diag_sink):
    last_error = None
    for attempt in range(SCRAPE_RETRIES):
        if attempt:
            time.sleep(RETRY_BACKOFF_SECONDS[attempt - 1])
        try:
            return scrape(url)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = str(exc)
    emit(diag_sink, {"event": "scrape_error", "attempts": SCRAPE_RETRIES, "error": last_error})
    _die(_EXIT_SCRAPE, f"scrape failed after {SCRAPE_RETRIES} attempts: {last_error}")


def run_cycle(args, diag_sink):
    content_type, body = scrape_with_retries(args.metrics_target, diag_sink)
    check_openmetrics(content_type)
    types, samples, parse_errors = parse_exposition(body)
    counters, gauges, histograms, skipped = group_families(types, samples)
    ts_ns = int(time.time() * 1e9)
    resource = [
        _key_value("host.name", args.host_name),
        _key_value("service.name", args.service_name),
        _key_value("deployment.environment.name", args.deployment_environment),
    ]
    payload = build_otlp_payload(counters, gauges, histograms, resource, ts_ns)
    metric_count, datapoint_count, exemplar_count = count_payload(payload)
    status, attempts, error = post_otlp(args.otlp_url, payload)
    if status is None:
        emit(diag_sink, {"event": "export_error", "attempts": attempts, "error": error})
        _die(_EXIT_EXPORT, f"OTLP export failed after {attempts} attempts: {error}")
    emit(
        diag_sink,
        {
            "event": "cycle",
            "content_type": content_type,
            "samples": len(samples),
            "metrics": metric_count,
            "datapoints": datapoint_count,
            "exemplars": exemplar_count,
            "parse_errors": len(parse_errors),
            "skipped": len(skipped),
            "export_status": status,
            "export_attempts": attempts,
        },
    )
    if parse_errors:
        emit(diag_sink, {"event": "parse_error_detail", "details": parse_errors[:5]})
    if skipped:
        emit(diag_sink, {"event": "skipped_detail", "details": skipped[:10]})


def parse_args(argv):
    parser = argparse.ArgumentParser(description="VFO-71 scoped Hermes canary metrics bridge")
    parser.add_argument("--metrics-target", required=True,
                        help="loopback OpenMetrics URL, e.g. http://127.0.0.1:9465/metrics")
    parser.add_argument("--otlp-url", required=True,
                        help="Prometheus native OTLP receiver full URL including /api/v1/otlp/v1/metrics")
    parser.add_argument("--duration", required=True, type=float,
                        help=f"bounded run duration in seconds (cap {MAX_DURATION_SECONDS})")
    parser.add_argument("--interval", type=float, default=10.0,
                        help="scrape interval in seconds (default 10)")
    parser.add_argument("--host-name", required=True)
    parser.add_argument("--service-name", required=True)
    parser.add_argument("--deployment-environment", required=True)
    parser.add_argument("--diagnostics-file", default=None)
    args = parser.parse_args(argv)
    if not 0 < args.duration <= MAX_DURATION_SECONDS:
        parser.error(f"--duration must be in (0, {MAX_DURATION_SECONDS}]")
    if args.interval <= 0:
        parser.error("--interval must be positive")
    try:
        _validate_scrape_target(args.metrics_target)
        _validate_otlp_url(args.otlp_url)
    except CollectorError as exc:
        parser.error(exc.diagnostic)
    for name, value in (
        ("--host-name", args.host_name),
        ("--service-name", args.service_name),
        ("--deployment-environment", args.deployment_environment),
    ):
        if not value or len(value) > 128 or any(ord(c) < 32 for c in value):
            parser.error(f"{name} must be a bounded printable string")
    return args


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    diag_sink = None
    if args.diagnostics_file:
        diag_sink = open(args.diagnostics_file, "a", encoding="utf-8")
    started = time.time()
    emit(
        diag_sink,
        {
            "event": "start",
            "scrape_target": args.metrics_target,
            "otlp_endpoint": args.otlp_url,
            "duration": args.duration,
            "interval": args.interval,
            "host_name": args.host_name,
            "service_name": args.service_name,
            "deployment_environment_name": args.deployment_environment,
            "pid": os.getpid(),
        },
    )
    deadline = started + args.duration
    exit_code = _EXIT_OK
    try:
        while True:
            cycle_started = time.time()
            try:
                run_cycle(args, diag_sink)
            except CollectorError as exc:
                emit(diag_sink, {"event": "fatal", "exit_code": exc.exit_code,
                                 "diagnostic": exc.diagnostic})
                exit_code = exc.exit_code
                break
            now = time.time()
            if now >= deadline:
                break
            time.sleep(min(max(0.0, args.interval - (now - cycle_started)), deadline - now))
    except KeyboardInterrupt:
        emit(diag_sink, {"event": "interrupted"})
        exit_code = 130
    emit(diag_sink, {"event": "stop", "exit_code": exit_code,
                     "cycles_runtime_seconds": round(time.time() - started, 3)})
    if diag_sink is not None:
        diag_sink.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())