"""Runtime proof: every PromQL expression in the staged dashboards is
executed against a real pinned Prometheus 3.1.0 (the PR43-pinned version)
scraping a fixture target that emits the contract metrics. Proves the queries
parse and evaluate on the actual runtime, and that core contract series
return data. Not a source-regex mirror test.

Binary: $PROMETHEUS_BIN or /tmp/vfo68-tools/prometheus-3.1.0.linux-amd64/prometheus
"""
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DASH_DIR = os.path.join(os.path.dirname(HERE), "dashboards")
PROM_BIN = os.environ.get(
    "PROMETHEUS_BIN",
    "/tmp/vfo68-tools/prometheus-3.1.0.linux-amd64/prometheus")

T0 = time.time()


def _c(base, rate=1.0):
    return base + rate * (time.time() - T0)


def fixture_text():
    return f"""# TYPE up gauge
up{{job="kube-prometheus-stack-prometheus",namespace="prom"}} 1
up{{namespace="loki"}} 1
up{{namespace="tempo"}} 1
up{{namespace="alloy"}} 1
up{{job="node-exporter",instance="node1:9100"}} 1
up{{job="node-exporter",instance="node2:9100"}} 1
up{{job="local-llm",instance="llm01.fondevilla.io:8731",served_model="qwen3"}} 1
up{{job="snmp-devices",device="unifi-gateway",instance="10.1.0.1:9116"}} 1
up{{job="snmp-devices",device="mikrotik-storage-switch",instance="10.1.0.254:9116"}} 1
up{{job="prometheus-snmp-exporter",namespace="prom"}} 1
up{{job="prometheus-blackbox-exporter",namespace="network-telemetry"}} 1
up{{job="alloy",namespace="network-telemetry"}} 1
up{{job="unpoller"}} 1
# TYPE litellm_proxy_total_requests_metric_total counter
litellm_proxy_total_requests_metric_total{{requested_model="qwen3"}} {_c(10)}
# TYPE litellm_proxy_failed_requests_metric_total counter
litellm_proxy_failed_requests_metric_total{{requested_model="qwen3"}} {_c(1, 0.05)}
# TYPE litellm_llm_api_time_to_first_token_metric_bucket histogram
litellm_llm_api_time_to_first_token_metric_bucket{{requested_model="qwen3",le="0.5"}} {_c(5)}
litellm_llm_api_time_to_first_token_metric_bucket{{requested_model="qwen3",le="5"}} {_c(9)}
litellm_llm_api_time_to_first_token_metric_bucket{{requested_model="qwen3",le="+Inf"}} {_c(10)}
# TYPE litellm_request_total_latency_metric_bucket histogram
litellm_request_total_latency_metric_bucket{{requested_model="qwen3",le="5"}} {_c(9)}
litellm_request_total_latency_metric_bucket{{requested_model="qwen3",le="+Inf"}} {_c(10)}
# TYPE litellm_input_tokens_metric_total counter
litellm_input_tokens_metric_total{{requested_model="qwen3"}} {_c(100, 5)}
# TYPE litellm_output_tokens_metric_total counter
litellm_output_tokens_metric_total{{requested_model="qwen3"}} {_c(50, 2)}
# TYPE litellm_deployment_state gauge
litellm_deployment_state{{model="qwen3",state="healthy"}} 1
# TYPE hermes_agent_operations_total counter
hermes_agent_operations_total{{operation="llm",outcome="ok"}} {_c(4)}
hermes_agent_operations_total{{operation="llm",outcome="error"}} {_c(0, 0.01)}
hermes_agent_operations_total{{operation="tool",outcome="blocked"}} {_c(1)}
hermes_agent_operations_total{{operation="turn",outcome="completed"}} {_c(3)}
hermes_agent_operations_total{{operation="turn",outcome="abandoned"}} {_c(0)}
# TYPE hermes_agent_operation_duration_seconds histogram
hermes_agent_operation_duration_seconds_bucket{{operation="llm",le="1"}} {_c(3)}
hermes_agent_operation_duration_seconds_bucket{{operation="llm",le="10"}} {_c(4)}
hermes_agent_operation_duration_seconds_bucket{{operation="llm",le="+Inf"}} {_c(4)}
hermes_agent_operation_duration_seconds_count{{operation="llm"}} {_c(4)}
hermes_agent_operation_duration_seconds_sum{{operation="llm"}} {_c(8)}
# TYPE hermes_tool_payload_capture_total counter
hermes_tool_payload_capture_total{{outcome="available"}} {_c(2)}
# TYPE hermes_telemetry_observer_failures_total counter
hermes_telemetry_observer_failures_total{{job="hermes"}} {_c(0)}
# TYPE lab_otel_spans_dropped_total counter
lab_otel_spans_dropped_total{{reason="queue_full",job="hermes"}} {_c(0)}
# TYPE lab_otel_export_batches_total counter
lab_otel_export_batches_total{{result="success",job="hermes"}} {_c(7)}
# TYPE lab_otel_export_attempts_total counter
lab_otel_export_attempts_total{{job="hermes"}} {_c(7)}
# TYPE lab_otel_queue_spans gauge
lab_otel_queue_spans{{job="hermes"}} 3
# TYPE lab_otel_queue_oldest_age_seconds gauge
lab_otel_queue_oldest_age_seconds{{job="hermes"}} 2.5
# TYPE llm_payload_reader_served counter
llm_payload_reader_served {_c(1)}
llm_payload_reader_served_bytes {_c(1000, 50)}
llm_payload_reader_expired {_c(0, 0.01)}
llm_payload_reader_not_found 0
llm_payload_reader_denied 0
llm_payload_reader_malformed 0
llm_payload_reader_integrity_failure 0
llm_payload_reader_upstream_error 0
# TYPE otelcol_exporter_queue_size gauge
otelcol_exporter_queue_size 0
otelcol_exporter_queue_capacity 1
# TYPE http_client_request_body_size_bytes_count counter
http_client_request_body_size_bytes_count{{error_type=""}} {_c(1000, 10)}
http_client_request_body_size_bytes_count{{error_type="timeout"}} {_c(0, 0.1)}
# TYPE tempo_discarded_spans_total counter
tempo_discarded_spans_total{{reason="trace_too_large"}} {_c(0)}
# TYPE loki_discarded_samples_total counter
loki_discarded_samples_total{{reason="tooldelay"}} {_c(0)}
# TYPE snmp_scrape_duration_seconds gauge
snmp_scrape_duration_seconds{{instance="10.1.0.1:9116"}} 0.4
# TYPE sysUpTime gauge
sysUpTime{{instance="10.1.0.1:9116"}} 5000000
# TYPE ifHCInOctets counter
ifHCInOctets{{ifName="eth1",instance="10.1.0.1:9116"}} {_c(100000, 1000)}
ifHCOutOctets{{ifName="eth1",instance="10.1.0.1:9116"}} {_c(80000, 900)}
# TYPE ifOperStatus gauge
ifOperStatus{{ifName="eth1",instance="10.1.0.1:9116"}} 1
# TYPE probe_success gauge
probe_success{{job="blackbox-icmp",instance="10.1.0.1"}} 1
# TYPE probe_duration_seconds gauge
probe_duration_seconds{{job="blackbox-icmp",instance="10.1.0.1"}} 0.002
# TYPE probe_http_status_code gauge
probe_http_status_code{{job="blackbox-http",instance="grafana.prod.fondevilla.io"}} 200
# TYPE kube_node_status_condition gauge
kube_node_status_condition{{condition="Ready",status="true",node="n1"}} 1
kube_node_status_condition{{condition="Ready",status="true",node="n2"}} 1
# TYPE kube_pod_status_phase gauge
kube_pod_status_phase{{phase="Running"}} 42
# TYPE kube_pod_container_status_restarts_total counter
kube_pod_container_status_restarts_total{{namespace="prom",pod="x-1"}} 2
# TYPE kube_pod_container_status_waiting_reason gauge
kube_pod_container_status_waiting_reason{{namespace="prom",pod="x-1",reason="CrashLoopBackOff"}} 1
# TYPE container_cpu_usage_seconds_total counter
container_cpu_usage_seconds_total{{namespace="prom",pod="x-1",container="c"}} {_c(5)}
# TYPE container_memory_working_set_bytes gauge
container_memory_working_set_bytes{{namespace="prom",pod="x-1",container="c"}} 5e7
# TYPE node_cpu_seconds_total counter
node_cpu_seconds_total{{instance="node1:9100",mode="idle"}} {_c(1000, 1.8)}
node_cpu_seconds_total{{instance="node2:9100",mode="idle"}} {_c(1000, 1.5)}
# TYPE node_memory_MemAvailable_bytes gauge
node_memory_MemAvailable_bytes{{instance="node1:9100"}} 4e9
node_memory_MemTotal_bytes{{instance="node1:9100"}} 8e9
# TYPE node_filesystem_avail_bytes gauge
node_filesystem_avail_bytes{{instance="node1:9100",mountpoint="/"}} 1e11
# TYPE node_load1 gauge
node_load1{{instance="node1:9100"}} 0.5
node_load5{{instance="node1:9100"}} 0.4
# TYPE node_network_receive_bytes_total counter
node_network_receive_bytes_total{{instance="node1:9100",device="eth0"}} {_c(1e6, 1e4)}
node_network_transmit_bytes_total{{instance="node1:9100",device="eth0"}} {_c(1e6, 5e3)}
# TYPE kubelet_volume_stats_used_bytes gauge
kubelet_volume_stats_used_bytes{{namespace="prom",persistentvolumeclaim="grafana"}} 5e9
kubelet_volume_stats_capacity_bytes{{namespace="prom",persistentvolumeclaim="grafana"}} 1e10
# TYPE prometheus_tsdb_head_series gauge
prometheus_tsdb_head_series 1200
prometheus_tsdb_storage_blocks_bytes 3e8
# TYPE llamacpp:requests_processing gauge
llamacpp:requests_processing 2
llamacpp:requests_deferred 0
llamacpp:prompt_tokens_total {_c(1000, 100)}
llamacpp:predicted_tokens_seconds 31.0
halogen:requests_total {_c(10)}
halogen:queue_gave_up_total 0
ds4_queue_depth 1
ds4_requests_inflight 2
ds4_decode_tok_s 28.0
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = fixture_text().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def collect_exprs():
    exprs = []
    for name in sorted(os.listdir(DASH_DIR)):
        d = json.load(open(os.path.join(DASH_DIR, name)))
        for pan in d["panels"]:
            if pan.get("datasource", {}).get("uid") != "prometheus":
                continue
            for t in pan.get("targets", []):
                if "expr" in t:
                    exprs.append((name, t["expr"]))
    return exprs


def collect_var_queries():
    out = []
    for name in sorted(os.listdir(DASH_DIR)):
        d = json.load(open(os.path.join(DASH_DIR, name)))
        for var in d["templating"]["list"]:
            if var.get("datasource", {}).get("uid") != "prometheus":
                continue
            q = var.get("query", {}).get("query", "")
            if q.startswith("label_values("):
                out.append((name, var["name"], q))
    return out


class RuntimePrometheus(unittest.TestCase):
    proc = None
    server = None
    base = None

    @classmethod
    def setUpClass(cls):
        if not os.path.isfile(PROM_BIN):
            raise unittest.SkipTest(f"missing pinned prometheus binary: {PROM_BIN}")
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp(prefix="vfo75-prom-")
        cfg = os.path.join(cls.tmp, "prom.yml")
        with open(cfg, "w") as f:
            f.write(f"""global:
  scrape_interval: 1s
scrape_configs:
  - job_name: fixture
    honor_labels: true
    static_configs:
      - targets: ["127.0.0.1:{port}"]
""")
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.prom_port = s.getsockname()[1]
        s.close()
        cls.base = f"http://127.0.0.1:{cls.prom_port}"
        cls.proc = subprocess.Popen(
            [PROM_BIN, f"--config.file={cfg}",
             f"--storage.tsdb.path={cls.tmp}/tsdb",
             f"--web.listen-address=127.0.0.1:{cls.prom_port}",
             "--enable-feature=exemplar-storage"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base + "/-/ready", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("prometheus did not become ready")
        # wait until counters have enough spread for rate() over 5m
        deadline = time.time() + 30
        while time.time() < deadline:
            _, data = cls._get(
                "/api/v1/query?query=rate(hermes_agent_operations_total%5B5m%5D)")
            if data["data"]["result"]:
                break
            time.sleep(1)

    @classmethod
    def tearDownClass(cls):
        if cls.proc:
            cls.proc.terminate()
            cls.proc.wait(timeout=10)
        if cls.server:
            cls.server.shutdown()

    @classmethod
    def _get(cls, path):
        with urllib.request.urlopen(cls.base + path, timeout=10) as r:
            return r.status, json.loads(r.read())

    def test_a_scrape_healthy(self):
        _, data = self._get("/api/v1/query?query=up%7Bjob%3D%22fixture%22%7D")
        self.assertGreaterEqual(len(data["data"]["result"]), 1)

    def test_all_dashboard_queries_execute(self):
        failures = []
        for name, expr in collect_exprs():
            q = re.sub(r'=~"\$\w+"', '=~".*"', expr)
            q = re.sub(r"\$\w+", ".*", q)
            _, data = self._get("/api/v1/query?" +
                                urllib.parse.urlencode({"query": q}))
            if data["status"] != "success":
                failures.append(f"{name}: {expr} -> {data.get('error')}")
        self.assertEqual(failures, [], "\n".join(failures))

    def test_core_contract_series_return_data(self):
        core = [
            'up{job="snmp-devices"}',
            'sum by (operation, outcome)(rate(hermes_agent_operations_total[5m]))',
            'histogram_quantile(0.95, sum by (le, operation)(rate(hermes_agent_operation_duration_seconds_bucket[5m])))',
            'sum by (requested_model)(rate(litellm_proxy_total_requests_metric_total[5m]))',
            "otelcol_exporter_queue_size",
            "lab_otel_queue_oldest_age_seconds",
            "rate(llm_payload_reader_expired[5m])",
            "snmp_scrape_duration_seconds",
            "probe_success",
            "count(kube_node_status_condition{condition=\"Ready\",status=\"true\"} == 1)",
            "prometheus_tsdb_head_series",
            "rate(ifHCInOctets[5m]) * 8",
        ]
        for expr in core:
            _, data = self._get("/api/v1/query?" +
                                urllib.parse.urlencode({"query": expr}))
            self.assertEqual(data["status"], "success", expr)
            self.assertGreater(len(data["data"]["result"]), 0,
                               f"no data for core query: {expr}")

    def test_dashboard_template_variables_resolve(self):
        for name, var, q in collect_var_queries():
            m = re.match(r'label_values\((.+?),\s*(\w+)\)$', q)
            self.assertIsNotNone(m, f"{name}/{var}: unparsed {q}")
            match, label = m.group(1), m.group(2)
            path = (f"/api/v1/label/{label}/values?" +
                    urllib.parse.urlencode({"match[]": match}))
            _, data = self._get(path)
            self.assertEqual(data["status"], "success", q)
            self.assertGreater(len(data["data"]), 0,
                               f"{name}/{var}: variable resolves empty")


if __name__ == "__main__":
    unittest.main()
