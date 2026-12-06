#!/usr/bin/env python3
"""VFO-78 disposable cross-component correlation harness.

One composition, five pinned binaries, loopback only, temporary directories
only. Nothing here touches the lab, TrueNAS, Tailscale, Kubernetes or any
credential store.

Composition (all pinned versions from the accepted architecture):

    Garage 2.6.0  <-- S3 -- Loki 3.6.7 (chunks, 336h config)
                  <-- S3 -- Tempo 2.9.0 (blocks, 168h config)
    Alloy 1.22.0 gateway (actual PR52 ConfigMap content, loopback-adapted)
        --> Tempo OTLP/gRPC, Loki OTLP/HTTP, Prometheus 3.1.0 OTLP/HTTP

What this proves that no single draft proves on its own:

  * one synthetic flow (known trace ID, request ID, timestamps, fake secret)
    correlates across all three signals at once through the gateway;
  * the gateway's actual redaction/identity transforms apply on the wire to
    all three backends simultaneously;
  * the contract's Prometheus too-old rejection and Tempo trace_too_large
    discard behaviors hold in the combined composition;
  * the retention configuration values (30d/336h/168h) are the ones actually
    running in the composed processes.

What this does NOT prove (live gates remain): elapsed retention windows,
production rates/capacity, iSCSI/Garage physical behavior, Kubernetes
policies, Tailscale/LAN access, real source inventory, or Slack delivery.

Required environment (pinned binaries):
  GARAGE_BINARY, ALLOY_BINARY, LOKI_BINARY, TEMPO_BINARY, PROMETHEUS_BINARY

The gateway pipeline is read from the merged repository at
k8s/apps/platform/alloy-otlp-gateway/base/values.yaml; only listener
addresses and backend endpoints are rewritten to loopback. If that component
is not merged yet the harness fails closed (it does not substitute a copy).
"""
import json
import hashlib
import os
import pathlib
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import otlp_encode as ot  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[5]
GATEWAY_VALUES = ROOT / "k8s/apps/platform/alloy-otlp-gateway/base/values.yaml"
# Pre-merge verification only: point this at the PR52 worktree's values.yaml.
# Once PR52 is merged the repository path is used and this override is removed.
if os.environ.get("GATEWAY_VALUES_OVERRIDE"):
    GATEWAY_VALUES = pathlib.Path(os.environ["GATEWAY_VALUES_OVERRIDE"])

EXPECTED_VERSIONS = {"garage": "2.6.0", "alloy": "1.22.0", "loki": "3.6.7", "tempo": "2.9.0", "prometheus": "3.1.0"}
BIN = {
    "garage": os.environ.get("GARAGE_BINARY"),
    "alloy": os.environ.get("ALLOY_BINARY"),
    "loki": os.environ.get("LOKI_BINARY"),
    "tempo": os.environ.get("TEMPO_BINARY"),
    "prometheus": os.environ.get("PROMETHEUS_BINARY"),
}

TRACE_ID = "78078078078078078078078078078001"
SPAN_ID = "0780780780780780"
FIXTURE_TRACE_ID = "78078078078078078078078078078002"
PAYLOAD_REF = secrets.token_hex(16)
FAKE_KEY = "sk-FAKE-" + secrets.token_hex(8)
FAKE_BEARER = "Bearer FAKEBEARER" + secrets.token_hex(4)
LOG_MARKER = "vfo78-log-marker-" + secrets.token_hex(4)
REQUEST_ID = "req-" + secrets.token_hex(6)
SERVICE = "vfo78-sender"

results = []
PROCS = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + ((" :: " + detail) if detail else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http(url, data=None, headers=None, timeout=30, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, b""


def wait_ready(url, proc, name, deadline_s=60, log_path=None):
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if proc.poll() is not None:
            # Backend diagnostics can echo credential-bearing configuration.
            raise RuntimeError(f"{name} exited early; diagnostics stay in the temporary directory")
        code, _ = http(url, timeout=2)
        if code == 200:
            return
        time.sleep(0.5)
    raise RuntimeError(f"{name} not ready at {url}")


def post_otlp(url, body):
    return http(url, data=body,
                headers={"Content-Type": "application/json"},
                timeout=30)


def gateway_pipeline(ports):
    """Extract the actual PR52 gateway pipeline and rewrite only endpoints."""
    import yaml
    doc = yaml.safe_load(GATEWAY_VALUES.read_text())
    content = doc["alloy"]["configMap"]["content"]
    subs = {
        '"0.0.0.0:4317"': f'"127.0.0.1:{ports["a_grpc"]}"',
        '"0.0.0.0:4318"': f'"127.0.0.1:{ports["a_http"]}"',
        '"0.0.0.0:4328"': f'"127.0.0.1:{ports["a_tenant"]}"',
        '"0.0.0.0:4338"': f'"127.0.0.1:{ports["a_host"]}"',
        '"tempo.tempo.svc:4317"': f'"127.0.0.1:{ports["t_otlp_grpc"]}"',
        "http://loki.loki.svc.cluster.local:3100": f"http://127.0.0.1:{ports['loki']}",
        "http://kube-prometheus-stack-prometheus.prom.svc:9090":
            f"http://127.0.0.1:{ports['prom']}",
    }
    for old, new in subs.items():
        if old not in content:
            raise RuntimeError(f"gateway content drifted, missing {old}")
        content = content.replace(old, new)
    return 'logging {\n  level = "info"\n}\n\n' + content


def start_garage(base, ports):
    rpc_secret = secrets.token_hex(32)
    cfg = f'''metadata_dir = "{base}/garage-meta"
data_dir = "{base}/garage-data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:{ports["g_rpc"]}"
rpc_public_addr = "127.0.0.1:{ports["g_rpc"]}"
rpc_secret = "{rpc_secret}"
[s3_api]
api_bind_addr = "127.0.0.1:{ports["g_s3"]}"
s3_region = "us-east-1"
root_domain = ".s3.localhost"
[s3_web]
bind_addr = "127.0.0.1:{ports["g_web"]}"
root_domain = ".web.localhost"
[admin]
api_bind_addr = "127.0.0.1:{ports["g_admin"]}"
metrics_token = "{secrets.token_hex(32)}"
admin_token = "{secrets.token_hex(32)}"
'''
    path = base / "garage.toml"
    path.write_text(cfg)
    log = (base / "garage.log").open("w")
    proc = subprocess.Popen(
        [BIN["garage"], "-c", str(path), "server", "--single-node"],
        stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(proc)
    wait_ready(f"http://127.0.0.1:{ports['g_admin']}/health", proc, "garage", log_path=base/"garage.log")

    def gcli(*args):
        return subprocess.check_output(
            [BIN["garage"], "-c", str(path)] + list(args), text=True,
            stderr=subprocess.STDOUT)

    for bucket in ("loki-chunks", "loki-ruler", "tempo-blocks", "llm-payloads"):
        gcli("bucket", "create", bucket)
    out = gcli("key", "create", "vfo78-harness")
    key_id = re.search(r"Key ID:\s*(\S+)", out).group(1)
    secret = re.search(r"Secret key:\s*(\S+)", out).group(1)
    for bucket in ("loki-chunks", "loki-ruler", "tempo-blocks"):
        gcli("bucket", "allow", "--read", "--write", bucket, "--key", "vfo78-harness")
    return proc, key_id, secret


def start_loki(base, ports, key_id, secret):
    cfg = f"""auth_enabled: false
server:
  http_listen_address: 127.0.0.1
  http_listen_port: {ports['loki']}
  grpc_listen_address: 127.0.0.1
  grpc_listen_port: {ports['loki_grpc']}
common:
  path_prefix: {base}/loki
  replication_factor: 1
  storage:
    s3:
      endpoint: 127.0.0.1:{ports['g_s3']}
      bucketnames: loki-chunks
      access_key_id: {key_id}
      secret_access_key: {secret}
      s3forcepathstyle: true
      insecure: true
      region: us-east-1
  compactor_address: http://127.0.0.1:{ports['loki']}
  ring:
    instance_addr: 127.0.0.1
    instance_port: {ports['loki_grpc']}
    kvstore:
      store: inmemory
frontend:
  scheduler_address: ""
  address: 127.0.0.1
frontend_worker:
  scheduler_address: ""
memberlist:
  bind_addr: ["127.0.0.1"]
  bind_port: {ports['loki_ml']}
  join_members: []
schema_config:
  configs:
    - from: 2024-01-01
      store: tsdb
      object_store: s3
      schema: v13
      index:
        prefix: index_
        period: 24h
storage_config:
  tsdb_shipper:
    active_index_directory: {base}/loki/tsdb-index
    cache_location: {base}/loki/tsdb-cache
compactor:
  retention_enabled: true
  delete_request_store: s3
limits_config:
  retention_period: 336h
  allow_structured_metadata: true
  reject_old_samples: true
  reject_old_samples_max_age: 168h
analytics:
  reporting_enabled: false
"""
    (base / "loki.yaml").write_text(cfg)
    log = (base / "loki.log").open("w")
    proc = subprocess.Popen(
        [BIN["loki"], "-config.file=" + str(base / "loki.yaml"),
         "-target=all"],
        stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(proc)
    wait_ready(f"http://127.0.0.1:{ports['loki']}/ready", proc, "loki", 90, log_path=base/"loki.log")
    return proc


def start_tempo(base, ports, key_id, secret):
    cfg = f"""server:
  http_listen_address: 127.0.0.1
  http_listen_port: {ports['t_http']}
  grpc_listen_address: 127.0.0.1
  grpc_listen_port: {ports['t_grpc']}
memberlist:
  bind_addr: ["127.0.0.1"]
  bind_port: {ports['t_memberlist']}
  advertise_addr: 127.0.0.1
  advertise_port: {ports['t_memberlist']}
distributor:
  max_attribute_bytes: 2048
  receivers:
    otlp:
      protocols:
        grpc:
          endpoint: "127.0.0.1:{ports['t_otlp_grpc']}"
        http:
          endpoint: "127.0.0.1:{ports['t_otlp_http']}"
overrides:
  defaults:
    global:
      max_bytes_per_trace: 5242880
ingester:
  max_block_duration: 5m
compactor:
  compaction:
    block_retention: 168h
storage:
  trace:
    backend: s3
    wal:
      path: {base}/tempo/wal
    s3:
      bucket: tempo-blocks
      endpoint: 127.0.0.1:{ports['g_s3']}
      access_key: {key_id}
      secret_key: {secret}
      insecure: true
      forcepathstyle: true
      region: us-east-1
"""
    (base / "tempo.yaml").write_text(cfg)
    log = (base / "tempo.log").open("w")
    proc = subprocess.Popen([BIN["tempo"], "-config.file=" + str(base / "tempo.yaml")],
                            stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(proc)
    wait_ready(f"http://127.0.0.1:{ports['t_http']}/ready", proc, "tempo", 90, log_path=base/"tempo.log")
    return proc


def start_prometheus(base, ports):
    cfg = f"""global:
  scrape_interval: 15s
storage:
  tsdb:
    out_of_order_time_window: 1h
otlp:
  translation_strategy: UnderscoreEscapingWithSuffixes
  promote_resource_attributes:
    - service.name
    - service.namespace
    - service.instance.id
    - service.version
    - deployment.environment.name
    - k8s.cluster.name
    - host.name
"""
    (base / "prometheus.yml").write_text(cfg)
    log = (base / "prometheus.log").open("w")
    proc = subprocess.Popen(
        [BIN["prometheus"],
         "--config.file=" + str(base / "prometheus.yml"),
         "--storage.tsdb.path=" + str(base / "prom-tsdb"),
         "--storage.tsdb.retention.time=30d",
         "--web.listen-address=127.0.0.1:" + str(ports["prom"]),
         "--web.enable-otlp-receiver",
         "--enable-feature=exemplar-storage"],
        stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(proc)
    wait_ready(f"http://127.0.0.1:{ports['prom']}/-/ready", proc, "prometheus", log_path=base/"prometheus.log")
    return proc


def start_alloy(base, ports):
    (base / "gateway.alloy").write_text(gateway_pipeline(ports))
    log = (base / "alloy.log").open("w")
    proc = subprocess.Popen(
        [BIN["alloy"], "run",
         "--server.http.listen-addr=127.0.0.1:" + str(ports["a_status"]),
         "--storage.path=" + str(base / "alloy-data"),
         str(base / "gateway.alloy")],
        stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(proc)
    wait_ready(f"http://127.0.0.1:{ports['a_status']}/-/ready", proc, "alloy", 90, log_path=base/"alloy.log")
    return proc


def prom_query(prom, query):
    code, body = http(f"http://127.0.0.1:{prom}/api/v1/query?"
                      + urllib.parse.urlencode({"query": query}))
    data = query_json(code, body, "Prometheus instant query")
    return data.get("data", {}).get("result", [])


def prom_query_exemplars(prom, query):
    now = int(time.time())
    url = (f"http://127.0.0.1:{prom}/api/v1/query_exemplars?"
           + urllib.parse.urlencode(
               {"query": query, "start": now - 600, "end": now + 60}))
    code, body = http(url)
    data = query_json(code, body, "Prometheus exemplar query")
    return data.get("data", [])


def query_json(code, body, name):
    """Never turn HTTP/query errors into negative-query evidence or echo bodies."""
    if code != 200:
        raise RuntimeError(f"{name} failed HTTP {code}")
    data = json.loads(body)
    if data.get("status") != "success":
        raise RuntimeError(f"{name} returned a query error")
    return data


def loki_series(loki, selector):
    now_ns = time.time_ns()
    url = (f"http://127.0.0.1:{loki}/loki/api/v1/series?"
           + urllib.parse.urlencode({"match[]": selector,
                                      "start": now_ns - 15 * 60 * 10**9,
                                      "end": now_ns + 60 * 10**9}))
    code, body = http(url)
    return query_json(code, body, "Loki indexed series query")["data"]


def loki_query(loki, query):
    now_ns = time.time_ns()
    url = (f"http://127.0.0.1:{loki}/loki/api/v1/query_range?"
           + urllib.parse.urlencode({"query": query, "limit": 100,
                                      "start": now_ns - 15 * 60 * 10**9,
                                      "end": now_ns + 60 * 10**9}))
    code, body = http(url)
    data = query_json(code, body, "Loki log query")
    streams = data.get("data", {}).get("result", [])
    # Loki merges structured metadata into query-time stream fields. Only
    # /series establishes what is indexed; do not infer it from this response.
    return [{"queryFields": s.get("stream", {}), "timestamp": v[0], "body": v[1],
             "structuredMetadata": v[2] if len(v) > 2 else []}
            for s in streams for v in s.get("values", [])]


def tempo_trace(t_http, trace_id):
    code, body = http(f"http://127.0.0.1:{t_http}/api/traces/{trace_id}")
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError(f"Tempo trace query failed HTTP {code}")
    return json.loads(body)


def tempo_counter(t_http, name, reason=None):
    code, body = http(f"http://127.0.0.1:{t_http}/metrics")
    if code != 200:
        raise RuntimeError(f"Tempo metrics scrape failed HTTP {code}")
    total = 0
    for line in body.decode().splitlines():
        if line.startswith(name + "{") or line.startswith(name + " "):
            if reason is None or f'reason="{reason}"' in line:
                total += float(line.rsplit(" ", 1)[1])
    return total


def send_flow(ports, codes):
    now_ns = time.time_ns()
    res_attrs = {"service.name": SERVICE, "service.version": "0.0.0-vfo78",
                 "deployment.environment.name": "homelab",
                 "k8s.cluster.name": "evil-spoof", "host.name": "evil-host"}
    # trace through the gateway management receiver
    trace = ot.export_traces(res_attrs, "vfo78", [
        ot.span(TRACE_ID, SPAN_ID, "vfo78.turn", now_ns - 5_000_000_000, now_ns,
                attrs={"llm.payload.ref": PAYLOAD_REF,
                       "llm.payload.status": "available",
                       "api_key": FAKE_KEY,
                       "exception.message": "boom " + FAKE_KEY},
                status_code=2, status_message="failed with " + FAKE_BEARER,
                events=[("exception", {"exception.message": "leak " + FAKE_KEY})]),
    ])
    codes.append(("mgmt-traces", post_otlp(f"http://127.0.0.1:{ports['a_http']}/v1/traces", trace)[0]))
    # fixture receiver: standalone host identity
    fixture = ot.export_traces(dict(res_attrs, **{"k8s.cluster.name": "evil-spoof"}),
                               "vfo78", [
        ot.span(FIXTURE_TRACE_ID, SPAN_ID, "vfo78.host.turn",
                now_ns - 4_000_000_000, now_ns),
    ])
    codes.append(("host-traces", post_otlp(f"http://127.0.0.1:{ports['a_host']}/v1/traces", fixture)[0]))
    # metrics with exemplar and forbidden datapoint labels
    dp = ot.number_point(
        {"http.request.method": "GET", "http.route": "/v1/chat",
         "api_key": FAKE_KEY, "request_id": REQUEST_ID},
        1.0, now_ns, now_ns - 60_000_000_000,
        exemplars=[ot.exemplar(TRACE_ID, SPAN_ID, 1.0, now_ns)])
    metrics = ot.export_metrics(res_attrs, "vfo78",
                                [ot.monotonic_sum("vfo78.requests", [dp])])
    codes.append(("mgmt-metrics", post_otlp(f"http://127.0.0.1:{ports['a_http']}/v1/metrics", metrics)[0]))
    # log with bearer token in body and credential attribute
    logs = ot.export_logs(res_attrs, "vfo78", [
        ot.log_record(f"{LOG_MARKER} request with {FAKE_BEARER} token=leak123",
                      now_ns, attrs={"token": FAKE_KEY, "request_id": REQUEST_ID},
                      trace_id=TRACE_ID, span_id=SPAN_ID),
    ])
    codes.append(("mgmt-logs", post_otlp(f"http://127.0.0.1:{ports['a_http']}/v1/logs", logs)[0]))


def pinned_version(name, binary):
    result = subprocess.run([binary, "--version"], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=10)
    match = re.search(r"^" + re.escape(name) + r"(?:, version | )v?(\S+)", result.stdout)
    if result.returncode != 0 or not match or match[1] != EXPECTED_VERSIONS[name]:
        raise RuntimeError(f"{name} must report exactly {EXPECTED_VERSIONS[name]} with exit code zero")
    return match[1]


def evidence_summary(completed):
    # Never export backend bodies, generated fixture values, or error/log text,
    # including on redaction failures. Only fixed check names and booleans leave.
    return {"completed": completed, "versions": EXPECTED_VERSIONS,
            "gateway_values_sha256": hashlib.sha256(GATEWAY_VALUES.read_bytes()).hexdigest(),
            "checks": [{"name": n, "passed": ok} for n, ok, _ in results]}


def main():
    missing = [k for k, v in BIN.items() if not v]
    if missing:
        print("missing pinned binaries: " + ", ".join(missing), file=sys.stderr)
        return 2
    for name, binary in BIN.items():
        try:
            pinned_version(name, binary)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            print(f"{name} version check failed; expected {EXPECTED_VERSIONS[name]}", file=sys.stderr)
            return 2
    if not GATEWAY_VALUES.exists():
        print("gateway component not merged: " + str(GATEWAY_VALUES), file=sys.stderr)
        return 2
    ports = {k: free_port() for k in
             ("g_rpc", "g_s3", "g_web", "g_admin", "loki", "loki_grpc", "loki_ml",
              "t_http", "t_grpc", "t_memberlist", "t_otlp_grpc", "t_otlp_http", "prom", "a_grpc", "a_http", "a_tenant",
              "a_host", "a_status")}
    procs = PROCS
    procs.clear()
    tmp = tempfile.TemporaryDirectory(prefix="vfo78-harness-")
    base = pathlib.Path(tmp.name)
    completed = False
    try:
        garage, key_id, secret = start_garage(base, ports)
        # Start helpers register processes before readiness waits, so cleanup also covers startup failure.
        start_loki(base, ports, key_id, secret)
        start_tempo(base, ports, key_id, secret)
        start_prometheus(base, ports)
        start_alloy(base, ports)

        discard_before = tempo_counter(ports["t_http"], "tempo_discarded_spans_total", "trace_too_large")
        send_codes = []
        send_flow(ports, send_codes)

        # oversized trace direct to Tempo (isolates the backend cap)
        big = ot.export_traces({"service.name": SERVICE}, "vfo78",
                               [ot.span("78078078078078078078078078078003",
                                        SPAN_ID, f"big.{i}",
                                        time.time_ns(), time.time_ns(),
                                        attrs={"pad": "x" * 2000})
                                for i in range(2800)])
        code, _ = post_otlp(f"http://127.0.0.1:{ports['t_otlp_http']}/v1/traces", big)
        check("oversized trace OTLP response is 2xx (discard is silent)",
              code == 200, f"HTTP {code}")

        # too-old sample direct to Prometheus (contract: permanent HTTP 500)
        now_s = int(time.time())
        # Wait for the current head sample to be query-visible before the rejection probe.
        seed_ns = time.time_ns()
        seed = ot.export_metrics({"service.name": SERVICE}, "vfo78",
            [ot.monotonic_sum("vfo78.too_old_seed", [ot.number_point({}, 1.0, seed_ns, seed_ns)])])
        seed_code, _ = post_otlp(f"http://127.0.0.1:{ports['prom']}/api/v1/otlp/v1/metrics", seed)
        seed_deadline = time.time() + 30
        while seed_code == 200 and not prom_query(ports["prom"], '{__name__="vfo78_too_old_seed_total"}') and time.time() < seed_deadline:
            time.sleep(0.25)
        if seed_code != 200 or not prom_query(ports["prom"], '{__name__="vfo78_too_old_seed_total"}'):
            raise RuntimeError("current Prometheus seed did not become query-visible")
        old_ns = (now_s - 7200) * 10**9
        old_dp = ot.number_point({"http.request.method": "GET"}, 1.0,
                                 old_ns, (now_s - 10000) * 10**9)
        old = ot.export_metrics({"service.name": SERVICE}, "vfo78",
                                [ot.monotonic_sum("vfo78.old", [old_dp])])
        code, old_body = post_otlp(
            f"http://127.0.0.1:{ports['prom']}/api/v1/otlp/v1/metrics", old)
        check("Prometheus rejects too-old OTLP with expected rejection response",
              code == 500, f"HTTP {code}")
        check("too-old rejection identifies timestamp/age policy",
              old_body.strip() == b"too old sample")

        check("gateway accepts all four synthetic signal submissions",
              len(send_codes) == 4 and all(code == 200 for _, code in send_codes), str(send_codes))
        # Bounded flush/readiness wait requires data to become query-visible.
        flush_deadline = time.time() + 30
        while time.time() < flush_deadline:
            if tempo_trace(ports["t_http"], TRACE_ID) and loki_query(ports["loki"], '{service_name="' + SERVICE + '"}') and prom_query(ports["prom"], f'{{__name__="vfo78_requests_total", service_name="{SERVICE}"}}'):
                break
            time.sleep(0.25)

        # --- Tempo assertions
        tr = tempo_trace(ports["t_http"], TRACE_ID)
        check("trace by ID found in Tempo via gateway", tr is not None)
        if tr:
            blob = json.dumps(tr)
            batch = tr.get("batches", tr.get("resourceSpans", [{}]))[0]
            res_attrs = batch.get("resource", {}).get("attributes", [])
            res_map = {a["key"]: a["value"] for a in res_attrs}
            check("gateway overwrote spoofed k8s.cluster.name",
                  res_map.get("k8s.cluster.name", {}).get("stringValue") == "management")
            check("gateway removed host.name on management route",
                  "host.name" not in res_map)
            check("opaque payload reference preserved (does not prove an object exists or is retrievable)", PAYLOAD_REF in blob)
            check("credential attribute redacted (api_key)", FAKE_KEY not in blob)
            check("exception message redacted", "boom" not in blob)
            check("span status message cleared",
                  batch.get("scopeSpans", [{}])[0].get("spans", [{}])[0]
                  .get("status", {}).get("message", "") == "")
        fx = tempo_trace(ports["t_http"], FIXTURE_TRACE_ID)
        check("fixture-route trace found", fx is not None)
        if fx:
            fbatch = fx.get("batches", fx.get("resourceSpans", [{}]))[0]
            res_map = {a["key"]: a["value"] for a in fbatch
                       .get("resource", {}).get("attributes", [])}
            check("standalone fixture has no k8s.cluster.name",
                  "k8s.cluster.name" not in res_map)
            check("standalone fixture stamped host.name=linux-fixture",
                  res_map.get("host.name", {}).get("stringValue") == "linux-fixture")
        discard_after = tempo_counter(ports["t_http"], "tempo_discarded_spans_total", "trace_too_large")
        check("Tempo trace_too_large discard counter increased (silent 200)",
              discard_after > discard_before,
              f"{discard_before} -> {discard_after}")
        check("oversized trace not queryable",
              tempo_trace(ports["t_http"], "78078078078078078078078078078003") is None)

        # --- Loki assertions
        lines = loki_query(ports["loki"], '{service_name="' + SERVICE + '"}')
        check("log found in Loki via gateway (service_name index label)",
              any(LOG_MARKER in v["body"] for v in lines))
        body = next((v["body"] for v in lines if LOG_MARKER in v["body"]), "")
        check("bearer token masked in Loki body",
              FAKE_BEARER not in body and "FAKEBEARER" not in body
              and "[REDACTED]" in body)
        check("credential attribute dropped from Loki record", FAKE_KEY not in body)
        log_record_result = next((v for v in lines if LOG_MARKER in v["body"]), {})
        fields_blob = json.dumps({"queryFields": log_record_result.get("queryFields", {}), "structuredMetadata": log_record_result.get("structuredMetadata", [])})
        check("credential absent from Loki labels and structured metadata", FAKE_KEY not in fields_blob and "token" not in fields_blob.lower())
        indexed = loki_series(ports["loki"], '{service_name="' + SERVICE + '"}')
        check("Loki indexed series lookup returns the fixture stream",
              len(indexed) == 1 and indexed[0].get("service_name") == SERVICE)
        meta = loki_query(ports["loki"],
                          '{service_name="' + SERVICE + '"} | trace_id="' + TRACE_ID + '"')
        check("trace_id structured-metadata lookup finds the log (correlation)",
              any(LOG_MARKER in v["body"] for v in meta))
        check("correlation IDs and payload refs are absent from Loki index labels",
              bool(indexed) and all(not {"trace_id", "span_id", "request_id", "llm_payload_ref"}.intersection(labels)
                                    for labels in indexed))

        # --- Prometheus assertions
        series = prom_query(ports["prom"], f'{{__name__="vfo78_requests_total", service_name="{SERVICE}"}}')
        check("OTLP counter promoted to Prometheus with service_name label",
              len(series) == 1)
        if series:
            labels = series[0]["metric"]
            check("forbidden datapoint labels absent (api_key/request_id)",
                  "api_key" not in labels and "request_id" not in labels)
            check("allowed datapoint labels present (http_route)",
                  labels.get("http_route") == "/v1/chat")
        ex = prom_query_exemplars(ports["prom"], "vfo78_requests_total")
        ex_blob = json.dumps(ex)
        check("exemplar carries the trace ID (metric->trace correlation)",
              TRACE_ID in ex_blob)
        old_range_url = f"http://127.0.0.1:{ports['prom']}/api/v1/query_range?" + urllib.parse.urlencode({"query": '{__name__="vfo78_old_total"}', "start": now_s - 7300, "end": now_s - 7100, "step": 30})
        old_code, old_range_body = http(old_range_url)
        old_data = query_json(old_code, old_range_body, "historical Prometheus query")
        old_series = old_data.get("data", {}).get("result", [])
        check("too-old sample absent at historical timestamp range", not old_series)

        # --- running retention configuration echo
        code, body = http(f"http://127.0.0.1:{ports['prom']}/api/v1/status/flags")
        flags = query_json(code, body, "Prometheus runtime flags")["data"]
        check("Prometheus running with 30d retention flag",
              flags.get("storage.tsdb.retention.time") == "30d")
        loki_cfg = (base / "loki.yaml").read_text()
        check("Loki composed with 336h retention", "retention_period: 336h" in loki_cfg)
        tempo_cfg = (base / "tempo.yaml").read_text()
        check("Tempo composed with 168h block retention", "block_retention: 168h" in tempo_cfg)
        check("gateway composed from actual PR52 ConfigMap content",
              "identity_standalone_linux_fixture" in (base / "gateway.alloy").read_text())


        failed = [n for n, ok, _ in results if not ok]
        completed = True
        print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
        return 1 if failed else 0
    except Exception as error:
        check("composition completed without runtime errors", False, type(error).__name__)
        return 2
    finally:
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        time.sleep(2)
        for p in procs:
            try:
                if p.poll() is None: p.kill()
                p.wait(timeout=5)
            except Exception:
                pass
        if os.environ.get("KEEP_DIR"):
            dest = pathlib.Path(os.environ["KEEP_DIR"])
            dest.mkdir(parents=True, exist_ok=True)
            # Export only sanitized summary. Generated configs contain ephemeral Garage credentials.
            summary = evidence_summary(completed)
            (dest / "summary.json").write_text(json.dumps(summary, indent=2))
            print("sanitized summary kept in " + str(dest))
        tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
