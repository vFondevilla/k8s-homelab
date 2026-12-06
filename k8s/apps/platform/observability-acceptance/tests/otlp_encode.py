"""OTLP/JSON request builders (stdlib only, protojson-compatible payloads).

Builds exactly the OTLP 1.x ExportTraceServiceRequest /
ExportMetricsServiceRequest / ExportLogsServiceRequest shapes the VFO-78
correlation harness sends as application/json. All three pinned backends
(Prometheus 3.1.0, Loki 3.6.7, Tempo 2.9.0) accept OTLP/HTTP JSON; this is
the same transport the PR43 native-OTLP fixture uses. A test fixture, not a
supported exporter.
"""
import json


def _attrs(d):
    out = []
    for k, v in d.items():
        if isinstance(v, bool):
            out.append({"key": k, "value": {"boolValue": v}})
        elif isinstance(v, int):
            out.append({"key": k, "value": {"intValue": str(v)}})
        else:
            out.append({"key": k, "value": {"stringValue": str(v)}})
    return out


def _resource(d):
    return {"attributes": _attrs(d)}


def span(trace_id, span_id, name, start_ns, end_ns, attrs=None,
         kind=1, status_code=0, status_message="", events=None):
    s = {"traceId": trace_id, "spanId": span_id, "name": name, "kind": kind,
         "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(end_ns),
         "status": {"code": status_code}}
    if status_message:
        s["status"]["message"] = status_message
    if attrs:
        s["attributes"] = _attrs(attrs)
    if events:
        s["events"] = [{"name": n, "timeUnixNano": str(end_ns),
                        "attributes": _attrs(a)} for n, a in events]
    return s


def export_traces(resource_attrs, scope_name, spans):
    return json.dumps({"resourceSpans": [{
        "resource": _resource(resource_attrs),
        "scopeSpans": [{"scope": {"name": scope_name}, "spans": spans}]}]}).encode()


def exemplar(trace_id, span_id, value, time_ns):
    return {"timeUnixNano": str(time_ns), "asDouble": value,
            "traceId": trace_id, "spanId": span_id}


def number_point(attrs, value, time_ns, start_ns, exemplars=None):
    p = {"timeUnixNano": str(time_ns), "startTimeUnixNano": str(start_ns),
         "asDouble": value}
    if attrs:
        p["attributes"] = _attrs(attrs)
    if exemplars:
        p["exemplars"] = exemplars
    return p


def monotonic_sum(name, points):
    return {"name": name, "sum": {"aggregationTemporality": 2,
                                  "isMonotonic": True, "dataPoints": points}}


def export_metrics(resource_attrs, scope_name, metrics):
    return json.dumps({"resourceMetrics": [{
        "resource": _resource(resource_attrs),
        "scopeMetrics": [{"scope": {"name": scope_name}, "metrics": metrics}]}]}).encode()


def log_record(body, time_ns, attrs=None, trace_id=None, span_id=None):
    r = {"timeUnixNano": str(time_ns), "observedTimeUnixNano": str(time_ns),
         "severityNumber": 9, "body": {"stringValue": body}}
    if attrs:
        r["attributes"] = _attrs(attrs)
    if trace_id:
        r["traceId"] = trace_id
    if span_id:
        r["spanId"] = span_id
    return r


def export_logs(resource_attrs, scope_name, records):
    return json.dumps({"resourceLogs": [{
        "resource": _resource(resource_attrs),
        "scopeLogs": [{"scope": {"name": scope_name}, "logRecords": records}]}]}).encode()
