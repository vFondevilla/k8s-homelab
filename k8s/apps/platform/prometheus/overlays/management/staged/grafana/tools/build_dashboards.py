#!/usr/bin/env python3
"""Generate the VFO-75 whole-lab dashboard JSONs.

Every PromQL metric name used here must appear in METRICS below; the builder
fails otherwise. The allowlist is built only from metrics verified in the
reviewed contracts/fixtures (PR52 gateway contract, PR54 network rules,
PR49 reader counters, PR56 Hermes/lab_otel metrics, the existing
litellm-gateway/local-llm dashboards) or standard kube-prometheus-stack
series already scraped in the management cluster. Missing telemetry is shown
as text panels, never as invented zero series.
"""
import json
import os
import re
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dashboards")

PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

METRICS = {
    # kube-prometheus-stack (live management cluster)
    "up", "scrape_duration_seconds", "scrape_samples_scraped",
    "kube_node_status_condition", "kube_pod_info", "kube_pod_status_phase",
    "kube_pod_container_status_restarts_total",
    "kube_pod_container_status_waiting_reason",
    "container_cpu_usage_seconds_total", "container_memory_working_set_bytes",
    "node_cpu_seconds_total", "node_memory_MemAvailable_bytes",
    "node_memory_MemTotal_bytes", "node_filesystem_avail_bytes",
    "node_filesystem_size_bytes", "node_load1", "node_load5",
    "node_network_receive_bytes_total", "node_network_transmit_bytes_total",
    "kubelet_volume_stats_used_bytes", "kubelet_volume_stats_capacity_bytes",
    "prometheus_tsdb_head_series", "prometheus_tsdb_storage_blocks_bytes",
    # LiteLLM (existing litellm-gateway dashboard)
    "litellm_proxy_total_requests_metric_total",
    "litellm_proxy_failed_requests_metric_total",
    "litellm_llm_api_time_to_first_token_metric_bucket",
    "litellm_llm_api_latency_metric_bucket",
    "litellm_request_total_latency_metric_bucket",
    "litellm_input_tokens_metric_total", "litellm_output_tokens_metric_total",
    "litellm_deployment_state", "litellm_deployment_failed_fallbacks_total",
    "litellm_deployment_successful_fallbacks_total",
    # local-llm ScrapeConfig (existing local-llm-inference dashboard)
    "llamacpp:requests_processing", "llamacpp:requests_deferred",
    "llamacpp:prompt_tokens_total", "llamacpp:predicted_tokens_seconds",
    "halogen:requests_total", "halogen:queue_gave_up_total",
    "halogen:prompt_tokens_cached_total",
    "ds4_queue_depth", "ds4_requests_inflight", "ds4_decode_tok_s",
    # Hermes / lab OTel (PR56 corrected contract)
    "hermes_agent_operations_total",
    "hermes_agent_operation_duration_seconds_bucket",
    "hermes_agent_operation_duration_seconds_count",
    "hermes_tool_payload_capture_total",
    "hermes_telemetry_observer_failures_total",
    "lab_otel_spans_dropped_total", "lab_otel_export_batches_total",
    "lab_otel_export_attempts_total", "lab_otel_queue_spans",
    "lab_otel_queue_oldest_age_seconds",
    # payload reader (PR49)
    "llm_payload_reader_served", "llm_payload_reader_served_bytes",
    "llm_payload_reader_expired", "llm_payload_reader_not_found",
    "llm_payload_reader_denied", "llm_payload_reader_malformed",
    "llm_payload_reader_integrity_failure", "llm_payload_reader_upstream_error",
    # gateway + backends (PR52 contract)
    "otelcol_exporter_queue_size", "otelcol_exporter_queue_capacity",
    "http_client_request_body_size_bytes_count",
    "tempo_discarded_spans_total", "loki_discarded_samples_total",
    # network (PR54)
    "snmp_scrape_duration_seconds", "sysUpTime", "ifHCInOctets",
    "ifHCOutOctets", "ifOperStatus",
    "probe_success", "probe_duration_seconds", "probe_http_status_code",
}

FUNCS = {
    "rate", "irate", "increase", "sum", "avg", "min", "max", "count", "topk",
    "bottomk", "histogram_quantile", "time", "vector", "by", "without", "le",
    "on", "ignoring", "and", "or", "unless", "offset", "bool", "label_replace",
    "count_over_time", "sum_over_time", "avg_over_time", "rate", "bytes_rate",
}

# Only label names actually verified in the reviewed contracts/dashboards.
LABELS = {
    "requested_model", "operation", "outcome", "reason", "instance", "phase",
    "namespace", "pod", "container", "mode", "mountpoint", "ifName", "service",
    "error_type", "result", "served_model", "persistentvolumeclaim", "job",
    "model", "condition", "status", "VAR",
}

_id = [0]


def panel(kind, title, grid, **extra):
    _id[0] += 1
    p = {"type": kind, "title": title, "id": _id[0], "gridPos": grid}
    p.update(extra)
    return p


def row(title, y):
    return panel("row", title, {"h": 1, "w": 24, "x": 0, "y": y}, collapsed=False)


def ts(title, targets, unit, x, y, w=8, h=8, ds=PROM):
    return panel(
        "timeseries", title, {"h": h, "w": w, "x": x, "y": y},
        datasource=ds,
        targets=[{"refId": chr(65 + i), "expr": e, "legendFormat": l,
                  "editorMode": "code"} for i, (e, l) in enumerate(targets)],
        fieldConfig={"defaults": {"unit": unit, "custom": {
            "showExemplars": True if unit in ("s", "reqps", "short") else False}},
            "overrides": []},
    )


def stat(title, expr, unit, x, y, w=6, h=4):
    return panel(
        "stat", title, {"h": h, "w": w, "x": x, "y": y},
        datasource=PROM,
        targets=[{"refId": "A", "expr": expr, "instant": True,
                  "editorMode": "code"}],
        fieldConfig={"defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": [
            {"color": "red", "value": None}, {"color": "green", "value": 1}]}},
            "overrides": []},
        options={"reduceOptions": {"calcs": ["lastNotNull"]}},
    )


def table(title, expr, x, y, w=12, h=7):
    return panel(
        "table", title, {"h": h, "w": w, "x": x, "y": y},
        datasource=PROM,
        targets=[{"refId": "A", "expr": expr, "instant": True, "format": "table",
                  "editorMode": "code"}],
        options={"showHeader": True},
    )


def text(title, content, x, y, w=24, h=4):
    return panel("text", title, {"h": h, "w": w, "x": x, "y": y},
                 options={"mode": "markdown", "content": content})


def logql(title, expr, unit, x, y, w=12, h=8):
    return panel(
        "timeseries", title, {"h": h, "w": w, "x": x, "y": y},
        datasource=LOKI,
        targets=[{"refId": "A", "expr": expr, "legendFormat": "{{service}}",
                  "queryType": "range"}],
        fieldConfig={"defaults": {"unit": unit}, "overrides": []},
    )


def query_var(name, label, ds, query, multi=True):
    return {
        "name": name, "label": label, "type": "query", "datasource": ds,
        "query": {"query": query, "refId": "StandardVariableQuery"},
        "refresh": 2, "includeAll": True, "multi": multi,
        "current": {"text": "All", "value": "$__all"},
        "sort": 1,
    }


def dashboard(uid, title, panels, vars_=None, intro=None):
    return {
        "uid": uid, "title": title, "tags": ["lab", "vfo75"],
        "timezone": "", "schemaVersion": 39, "version": 1, "refresh": "1m",
        "time": {"from": "now-6h", "to": "now"},
        "templating": {"list": vars_ or []},
        "panels": panels,
    }


def check(expr):
    expr = re.sub(r"\$\{?[a-zA-Z_][a-zA-Z0-9_]*\}?", " VAR ", expr)
    toks = set(re.findall(r"[a-zA-Z_][a-zA-Z0-9_:]*", expr))
    for t in toks:
        if t in FUNCS or t in LABELS:
            continue
        if "_" in t or ":" in t:
            if t not in METRICS:
                raise SystemExit(f"metric not in allowlist: {t!r} in {expr!r}")


def build():
    dashboards = []

    # ---------------------------------------------------------------- overview
    _id[0] = 0
    p = []
    y = 0
    p.append(text("Scope", (
        "Whole-lab overview. Retention: metrics 30d, logs 14d, traces 7d, "
        "redacted payloads 7d (reader-enforced). Grafana is authenticated "
        "HTTPS on LAN **and** Tailscale only; no public exposure.\n\n"
        "**Not yet collected (visible gaps, never zero-filled):** tenant/VPS "
        "cluster fleet (VFO-70), standalone Linux/GPU hosts (VFO-71), syslog "
        "coverage (VFO-72), Garage internal metrics (not scraped), payload "
        "reader metrics (PR49 G4)."), 0, y, h=5)); y += 5
    p.append(row("Backends", y)); y += 1
    p.append(stat("Prometheus up", 'up{job="kube-prometheus-stack-prometheus",namespace="prom"}', "short", 0, y))
    p.append(stat("Loki up (PR47 gate)", 'min(up{namespace="loki"})', "short", 6, y))
    p.append(stat("Tempo up (PR45 gate)", 'min(up{namespace="tempo"})', "short", 12, y))
    p.append(stat("Alloy gateway up (PR52 gate)", 'min(up{namespace="alloy"})', "short", 18, y)); y += 4
    p.append(row("LLM and agent traffic", y)); y += 1
    p.append(ts("LiteLLM requests/s by model",
                [('sum by (requested_model)(rate(litellm_proxy_total_requests_metric_total[5m]))', "{{requested_model}}")],
                "reqps", 0, y))
    p.append(ts("LiteLLM failed requests/s",
                [("sum(rate(litellm_proxy_failed_requests_metric_total[5m]))", "failed")],
                "reqps", 8, y))
    p.append(ts("Hermes operations/s by outcome",
                [('sum by (operation, outcome)(rate(hermes_agent_operations_total[5m]))', "{{operation}}/{{outcome}}")],
                "reqps", 16, y)); y += 8
    p.append(row("Pipeline drops", y)); y += 1
    p.append(ts("Tempo discarded spans/s",
                [('sum by (reason)(rate(tempo_discarded_spans_total[5m]))', "{{reason}}")],
                "reqps", 0, y))
    p.append(ts("Loki discarded samples/s",
                [('sum by (reason)(rate(loki_discarded_samples_total[5m]))', "{{reason}}")],
                "reqps", 8, y))
    p.append(ts("Gateway exporter queue",
                [("otelcol_exporter_queue_size", "size"),
                 ("otelcol_exporter_queue_capacity", "capacity")],
                "short", 16, y)); y += 8
    p.append(row("Storage", y)); y += 1
    p.append(stat("Max PVC used % (prom)",
                  'max(kubelet_volume_stats_used_bytes{namespace="prom"} / kubelet_volume_stats_capacity_bytes{namespace="prom"})',
                  "percentunit", 0, y, w=6, h=5))
    p.append(ts("Prometheus TSDB blocks bytes",
                [("prometheus_tsdb_storage_blocks_bytes", "blocks")], "bytes", 6, y, w=10, h=5))
    p.append(ts("Gateway failed export attempts/s",
                [('sum by (error_type)(rate(http_client_request_body_size_bytes_count{error_type!=""}[5m]))', "{{error_type}}")],
                "short", 16, y, w=8, h=5))
    dashboards.append(dashboard("lab-overview", "Lab Overview", p))

    # ------------------------------------------------------- fleet / kubernetes
    _id[0] = 0
    p = []
    y = 0
    p.append(text("Fleet scope", (
        "Management cluster only (native scrape). **Tenant and VPS clusters "
        "are not onboarded yet (VFO-70):** their `k8s_cluster_name` series do "
        "not exist and no panel here fabricates them. Panels appear once "
        "cluster collectors deliver metrics under the PR52 contract."), 0, y, h=4)); y += 4
    p.append(row("Cluster", y)); y += 1
    p.append(stat("Nodes Ready", 'count(kube_node_status_condition{condition="Ready",status="true"} == 1)', "short", 0, y, w=6, h=4))
    p.append(stat("Pods Running", "sum(kube_pod_status_phase{phase=\"Running\"})", "short", 6, y, w=6, h=4))
    p.append(ts("CPU utilisation by node",
                [('1 - avg by (instance)(rate(node_cpu_seconds_total{mode="idle"}[5m]))', "{{instance}}")],
                "percentunit", 12, y, w=12, h=6)); y += 6
    p.append(ts("Memory utilisation by node",
                [("1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)", "{{instance}}")],
                "percentunit", 0, y, w=12, h=7))
    p.append(ts("Pods by phase",
                [("sum by (phase)(kube_pod_status_phase)", "{{phase}}")], "short", 12, y, w=12, h=7)); y += 7
    p.append(row("Workloads", y)); y += 1
    p.append(ts("Container restarts (1h)",
                [('sum by (namespace, pod)(increase(kube_pod_container_status_restarts_total[1h])) > 0', "{{namespace}}/{{pod}}")],
                "short", 0, y))
    p.append(ts("Containers waiting",
                [('sum by (reason)(kube_pod_container_status_waiting_reason > 0)', "{{reason}}")],
                "short", 8, y))
    p.append(table("Down scrape targets", "up == 0", 16, y, w=8, h=8)); y += 8
    p.append(ts("Top pods CPU",
                [('topk(10, sum by (namespace, pod)(rate(container_cpu_usage_seconds_total{container!=""}[5m])))', "{{namespace}}/{{pod}}")],
                "short", 0, y))
    p.append(ts("Top pods memory",
                [('topk(10, sum by (namespace, pod)(container_memory_working_set_bytes{container!=""}))', "{{namespace}}/{{pod}}")],
                "bytes", 8, y))
    p.append(ts("PVC used %",
                [('100 * kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes', "{{namespace}}/{{persistentvolumeclaim}}")],
                "percent", 16, y))
    dashboards.append(dashboard("lab-fleet-kubernetes", "Fleet & Kubernetes", p))

    # ------------------------------------------------------ linux / inference
    _id[0] = 0
    p = []
    y = 0
    p.append(text("Host scope", (
        "Management-cluster nodes via node-exporter; inference endpoints via "
        "the `local-llm` ScrapeConfig. **Standalone Linux hosts arrive with "
        "VFO-71 (Ansible Alloy); GPU telemetry (DCGM) has no verified source "
        "in this repo and is intentionally absent.**"), 0, y, h=4)); y += 4
    p.append(row("Linux hosts", y)); y += 1
    p.append(ts("CPU % idle-adjusted",
                [('1 - avg by (instance)(rate(node_cpu_seconds_total{mode="idle",instance=~"$instance"}[5m]))', "{{instance}}")],
                "percentunit", 0, y))
    p.append(ts("Memory used",
                [('node_memory_MemTotal_bytes{instance=~"$instance"} - node_memory_MemAvailable_bytes{instance=~"$instance"}', "{{instance}}")],
                "bytes", 8, y))
    p.append(ts("Load 1 / 5",
                [('node_load1{instance=~"$instance"}', "load1 {{instance}}"),
                 ('node_load5{instance=~"$instance"}', "load5 {{instance}}")],
                "short", 16, y)); y += 8
    p.append(ts("Root filesystem free",
                [('node_filesystem_avail_bytes{instance=~"$instance",mountpoint="/"}', "{{instance}}")],
                "bytes", 0, y))
    p.append(ts("Network",
                [('rate(node_network_receive_bytes_total{instance=~"$instance"}[5m])', "rx {{instance}}"),
                 ('rate(node_network_transmit_bytes_total{instance=~"$instance"}[5m])', "tx {{instance}}")],
                "Bps", 8, y))
    p.append(ts("Node exporter up",
                [('up{job="node-exporter",instance=~"$instance"}', "{{instance}}")],
                "short", 16, y)); y += 8
    p.append(row("Inference endpoints (job=local-llm)", y)); y += 1
    p.append(ts("Endpoint up",
                [('up{job="local-llm"}', "{{instance}} {{served_model}}")], "short", 0, y))
    p.append(ts("llama.cpp requests",
                [("llamacpp:requests_processing", "processing"),
                 ("llamacpp:requests_deferred", "deferred")],
                "short", 8, y))
    p.append(ts("llama.cpp tokens",
                [("rate(llamacpp:prompt_tokens_total[5m])", "prompt/s"),
                 ("llamacpp:predicted_tokens_seconds", "predicted tok/s")],
                "short", 16, y)); y += 8
    p.append(ts("halogen requests",
                [("rate(halogen:requests_total[5m])", "req/s"),
                 ("rate(halogen:queue_gave_up_total[5m])", "gave up/s")],
                "reqps", 0, y))
    p.append(ts("ds4 queue",
                [("ds4_queue_depth", "depth"), ("ds4_requests_inflight", "inflight"),
                 ("ds4_decode_tok_s", "decode tok/s")],
                "short", 8, y))
    p.append(text("GPU", "**GPU telemetry is not collected.** No verified "
                  "DCGM/GPU source exists in the reviewed contracts; panels "
                  "will be added with VFO-71 host onboarding.", 16, y, w=8, h=8))
    dashboards.append(dashboard("lab-linux-inference", "Linux & Inference Hosts", p, vars_=[
        query_var("instance", "Instance", PROM,
                  'label_values(up{job="node-exporter"}, instance)'),
        query_var("model", "Model", PROM,
                  'label_values(up{job="local-llm"}, served_model)'),
    ]))

    # ------------------------------------------------------------------ network
    _id[0] = 0
    p = []
    y = 0
    p.append(text("Network scope (PR54 staged)", (
        "SNMP via `job=snmp-devices` (device label comes from target "
        "relabeling so `up` carries it), blackbox probes via `job=~\"blackbox-.*\"`, "
        "syslog via the network-telemetry Alloy into Loki. **All PR54 overlays "
        "are staged: panels stay empty until activation gates pass** (community "
        "rotation, v3 evidence, syslog TLS, Cilium enforcement). Unpoller "
        "remains the sole UniFi API poll owner."), 0, y, h=5)); y += 5
    p.append(row("SNMP devices", y)); y += 1
    p.append(table("Device up", 'up{job="snmp-devices"}', 0, y, w=8, h=7))
    p.append(ts("SNMP scrape duration",
                [("snmp_scrape_duration_seconds", "{{instance}}")], "s", 8, y))
    p.append(ts("sysUpTime (centiseconds)",
                [("sysUpTime", "{{instance}}")], "short", 16, y)); y += 8
    p.append(ts("Interface bits/s (if_mib, gated)",
                [("rate(ifHCInOctets[5m]) * 8", "in {{ifName}}"),
                 ("rate(ifHCOutOctets[5m]) * 8", "out {{ifName}}")],
                "bps", 0, y))
    p.append(ts("Interface oper status",
                [("ifOperStatus", "{{ifName}}")], "short", 8, y))
    p.append(text("if_mib gating", "Interface metrics depend on the staged "
                  "if_mib walk and the PR54 inventory gates; empty means not "
                  "yet activated, not zero traffic.", 16, y, w=8, h=8)); y += 8
    p.append(row("Probes", y)); y += 1
    p.append(ts("Probe success",
                [('probe_success{job=~"blackbox-.*"}', "{{instance}}")], "short", 0, y))
    p.append(ts("Probe duration",
                [('probe_duration_seconds{job=~"blackbox-.*"}', "{{instance}}")], "s", 8, y))
    p.append(ts("HTTP probe status",
                [("probe_http_status_code", "{{instance}}")], "short", 16, y)); y += 8
    p.append(row("Collectors and syslog", y)); y += 1
    p.append(table("Collector up",
                   'up{job=~"prometheus-snmp-exporter|prometheus-blackbox-exporter|alloy|unpoller"}',
                   0, y, w=8, h=7))
    p.append(logql("Log volume by service (includes syslog senders)",
                   'sum by (service)(count_over_time({service=~"$log_service"}[5m]))',
                   "short", 8, y, w=16))
    dashboards.append(dashboard("lab-network", "Network Devices", p, vars_=[
        query_var("log_service", "Log service", LOKI, "label_values(service)"),
    ]))

    # ---------------------------------------------------------------- app / LLM
    _id[0] = 0
    p = []
    y = 0
    p.append(text("Application RED and LLM", (
        "Hermes agent operations are **not HTTP requests**: "
        "`hermes_agent_operations_total{operation,outcome}` with LLM "
        "`ok|error`, tool `ok|error|blocked|cancelled|unknown`, turn "
        "`completed|abandoned` (turn `completed` means finalization occurred, "
        "not success). Generic instrumented apps expose "
        "`<app>_http_requests_total{route,method,status}` and "
        "`<app>_http_request_duration_seconds{route,method}` per app "
        "namespace; add per-app RED rows when each app opts in. Latency "
        "panels carry trace_id exemplars (Prometheus exemplar storage is the "
        "PR43 stage-c gate). Payload bodies never appear here: opaque refs "
        "open the authenticated reader from log lines."), 0, y, h=6)); y += 6
    p.append(row("Hermes agent", y)); y += 1
    p.append(ts("Operations/s",
                [('sum by (operation, outcome)(rate(hermes_agent_operations_total[5m]))', "{{operation}}/{{outcome}}")],
                "reqps", 0, y))
    p.append(ts("Operation duration p50/p95/p99",
                [('histogram_quantile(0.50, sum by (le, operation)(rate(hermes_agent_operation_duration_seconds_bucket[5m])))', "p50 {{operation}}"),
                 ('histogram_quantile(0.95, sum by (le, operation)(rate(hermes_agent_operation_duration_seconds_bucket[5m])))', "p95 {{operation}}"),
                 ('histogram_quantile(0.99, sum by (le, operation)(rate(hermes_agent_operation_duration_seconds_bucket[5m])))', "p99 {{operation}}")],
                "s", 8, y))
    p.append(ts("Tool payload capture",
                [('sum by (outcome)(increase(hermes_tool_payload_capture_total[15m]))', "{{outcome}}")],
                "short", 16, y)); y += 8
    p.append(ts("Observer failures",
                [("sum by (job)(rate(hermes_telemetry_observer_failures_total[5m]))", "{{job}}")],
                "reqps", 0, y, w=12))
    p.append(ts("Span export drops",
                [('sum by (reason)(rate(lab_otel_spans_dropped_total[5m]))', "{{reason}}")],
                "reqps", 12, y, w=12)); y += 8
    p.append(row("LiteLLM gateway", y)); y += 1
    p.append(ts("Requests/s by model",
                [('sum by (requested_model)(rate(litellm_proxy_total_requests_metric_total[5m]))', "{{requested_model}}")],
                "reqps", 0, y))
    p.append(ts("Failed requests/s",
                [('sum by (requested_model)(rate(litellm_proxy_failed_requests_metric_total[5m]))', "{{requested_model}}")],
                "reqps", 8, y))
    p.append(ts("Time to first token p95",
                [('histogram_quantile(0.95, sum by (le)(rate(litellm_llm_api_time_to_first_token_metric_bucket[5m])))', "p95"),
                 ('histogram_quantile(0.50, sum by (le)(rate(litellm_llm_api_time_to_first_token_metric_bucket[5m])))', "p50")],
                "s", 16, y)); y += 8
    p.append(ts("Total latency p95",
                [('histogram_quantile(0.95, sum by (le)(rate(litellm_request_total_latency_metric_bucket[5m])))', "p95")],
                "s", 0, y))
    p.append(ts("Tokens/s",
                [("sum(rate(litellm_input_tokens_metric_total[5m]))", "input"),
                 ("sum(rate(litellm_output_tokens_metric_total[5m]))", "output")],
                "short", 8, y))
    p.append(table("Deployment state", "litellm_deployment_state", 16, y, w=8, h=8)); y += 8
    p.append(row("Payload reader (PR49 G4 gate)", y)); y += 1
    p.append(ts("Reader outcomes/s",
                [("rate(llm_payload_reader_served[5m])", "served"),
                 ("rate(llm_payload_reader_expired[5m])", "expired (410)"),
                 ("rate(llm_payload_reader_not_found[5m])", "not found (404)"),
                 ("rate(llm_payload_reader_denied[5m])", "denied (401)")],
                "reqps", 0, y))
    p.append(ts("Reader failures/s",
                [("rate(llm_payload_reader_malformed[5m])", "malformed"),
                 ("rate(llm_payload_reader_integrity_failure[5m])", "integrity"),
                 ("rate(llm_payload_reader_upstream_error[5m])", "upstream (Garage)")],
                "reqps", 8, y))
    p.append(text("Reader gates", "Reader scrape and ingress are PR49 gates; "
                  "the reader enforces the 7-day cutoff server-side (410 while "
                  "bytes may still exist). Links carry only the opaque "
                  "reference; the reader host is the pending LAN+Tailscale vs "
                  "Tailscale-only decision.", 16, y, w=8, h=8))
    dashboards.append(dashboard("lab-app-llm", "Applications, Agents & LLM", p))

    # ------------------------------------------------------- pipeline / storage
    _id[0] = 0
    p = []
    y = 0
    p.append(text("Pipeline and storage", (
        "Retention ownership: Prometheus 30d (PR43 staged), Loki 14d (PR47), "
        "Tempo 7d (PR45), payload reader 7d cutoff + Garage async lifecycle "
        "(PR49/PR41). **Not assumed:** Tempo metrics-generator, Loki/Tempo "
        "compactor internals, Garage internal metrics (not scraped). A 2xx "
        "export is not delivery proof: watch discard counters here."), 0, y, h=5)); y += 5
    p.append(row("Gateway (PR52 staged)", y)); y += 1
    p.append(ts("Exporter queue",
                [("otelcol_exporter_queue_size", "size"),
                 ("otelcol_exporter_queue_capacity", "capacity")],
                "short", 0, y))
    p.append(ts("Export request bodies/s",
                [('sum by (error_type)(rate(http_client_request_body_size_bytes_count[5m]))', "{{error_type}}")],
                "Bps", 8, y))
    p.append(ts("Sender queue age (per app)",
                [("lab_otel_queue_oldest_age_seconds", "{{job}}"),
                 ("lab_otel_queue_spans", "spans {{job}}")],
                "s", 16, y)); y += 8
    p.append(row("Backend ingestion", y)); y += 1
    p.append(ts("Tempo discarded spans/s",
                [('sum by (reason)(rate(tempo_discarded_spans_total[5m]))', "{{reason}}")],
                "reqps", 0, y))
    p.append(ts("Loki discarded samples/s",
                [('sum by (reason)(rate(loki_discarded_samples_total[5m]))', "{{reason}}")],
                "reqps", 8, y))
    p.append(ts("Export batches/s by result",
                [('sum by (result)(rate(lab_otel_export_batches_total[5m]))', "{{result}}")],
                "reqps", 16, y)); y += 8
    p.append(row("Storage and expiry", y)); y += 1
    p.append(ts("PVC used % (telemetry namespaces)",
                [('100 * sum by (namespace, persistentvolumeclaim)(kubelet_volume_stats_used_bytes{namespace=~"prom|loki|tempo|garage|llm-payloads"}) / sum by (namespace, persistentvolumeclaim)(kubelet_volume_stats_capacity_bytes{namespace=~"prom|loki|tempo|garage|llm-payloads"})',
                  "{{namespace}}/{{persistentvolumeclaim}}")],
                "percent", 0, y))
    p.append(ts("Prometheus TSDB",
                [("prometheus_tsdb_head_series", "head series"),
                 ("prometheus_tsdb_storage_blocks_bytes", "block bytes")],
                "short", 8, y))
    p.append(ts("Payload expiry signals/s",
                [("rate(llm_payload_reader_expired[15m])", "reader 410/s"),
                 ("rate(llm_payload_reader_served_bytes[15m])", "served bytes/s")],
                "short", 16, y)); y += 8
    p.append(text("Expiry health", (
        "- Payload 410 rate should track capture volume after 7 days; a flat "
        "zero with active capture means the reader is not being exercised.\n"
        "- Garage physical deletion is asynchronous (PR41 lifecycle); reader "
        "denial at 7 days is authoritative, not disk reclamation.\n"
        "- Prometheus/Loki/Tempo retention activation itself is gated by "
        "PR43/PR47/PR45 live acceptance; PVC growth is the interim proxy."),
        0, y, h=5))
    dashboards.append(dashboard("lab-pipeline-storage", "Telemetry Pipeline & Storage", p))

    os.makedirs(OUT, exist_ok=True)
    for d in dashboards:
        for pan in d["panels"]:
            for t in pan.get("targets", []):
                if "expr" in t:
                    check(t["expr"])
        path = os.path.join(OUT, d["uid"] + ".json")
        with open(path, "w") as f:
            json.dump(d, f, indent=1, sort_keys=True)
            f.write("\n")
        print("wrote", path)


if __name__ == "__main__":
    build()
    sys.exit(0)
