"""Disposable alloy-otlp-gateway integration checks for VFO-68.

Requires ALLOY_BINARY (pinned v1.22.0), TEMPO_BINARY (pinned 2.9.0),
LOKI_BINARY (pinned 3.6.7), PROMETHEUS_BINARY (pinned 3.1.0) and
RENDERED_MANIFEST (the complete Kustomize/Helm render).

Binds only loopback on random ports, uses only temporary directories and
throwaway fake credentials, and never touches lab endpoints or storage.

The gateway config under test is the rendered ConfigMap content with only the
backend endpoints and local receiver ports rewritten. Queue
capacity, batching limits, and production source routing remain unchanged. This
proves on the pinned binaries:

  * all three routing paths use the correct URL/protocol per backend
    (Tempo OTLP/gRPC, Loki native OTLP/HTTP /otlp/v1/logs, Prometheus native
    OTLP/HTTP /api/v1/otlp/v1/metrics) with matching identity/context;
  * authoritative identity stamping overwrites spoofed client cluster/env;
  * credential and LLM-body redaction while opaque payload references survive;
  * cumulative counter/histogram/exemplar semantics end to end;
  * backend outage keeps the gateway responsive, surfaces queue/drop/error
    metrics, recovers after restart, and drops (not retries forever) after a
    finite retry budget; queue overflow is observable;
  * gateway restart is clean and in-memory queues are not durable.

It does NOT prove: live cluster wiring, real Garage-backed backends, or
production timings under live load. The staged proxy snippet is separately
exercised by `test_proxy_source_routing.py` against the pinned PR39 NGINX image
when `NGINX_BINARY` is set. Request/retry clocks, the one-batch queue and batch limits match production.
"""
import atexit
import base64
import gzip
import hashlib
import json
import os
import pathlib
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ALLOY = os.environ["ALLOY_BINARY"]
TEMPO = os.environ["TEMPO_BINARY"]
LOKI = os.environ["LOKI_BINARY"]
PROMETHEUS = os.environ["PROMETHEUS_BINARY"]
RENDERED = pathlib.Path(os.environ["RENDERED_MANIFEST"])

pins = {
    ALLOY: ("alloy", "version v1.22.0"),
    TEMPO: ("tempo", "version 2.9.0"),
    LOKI: ("loki", "version 3.6.7"),
    PROMETHEUS: ("prometheus", "version 3.1.0"),
}
for binary, (name, want) in pins.items():
    out = subprocess.run([binary, "--version"], capture_output=True, text=True).stdout
    assert name in out and want in out, f"{name} pin mismatch: {out.splitlines()[0]!r}"

docs = [d for d in yaml.safe_load_all(RENDERED.read_text()) if d]
CONFIG = next(d["data"]["config.alloy"] for d in docs if d["kind"] == "ConfigMap")


def log(msg):
    print(f"[vfo68-gateway] {msg}", flush=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http(url, method="GET", headers=None, body=None, timeout=30):
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_for(fn, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def attr(key, value):
    return {"key": key, "value": {"stringValue": value}}


def nested_attr(key, value):
    return {"key": key, "value": {"kvlistValue": {"values": [attr("Authorization", value)]}}}


TRACE_ID = "11223344556677889900aabbccddeeff"
SPAN_ID = "1122334455667788"
SECRETS = {
    "prompt": "THE-SECRET-PROMPT-BODY",
    "completion": "THE-SECRET-COMPLETION-BODY",
    "toolarg": "TOOL-ARG-BODY-0123456789",
    "spankey": "SPAN-FAKEKEY-0123456789",
    "resourcekey": "RESOURCE-FAKEKEY-0123456789",
    "eventprompt": "EVENT-PROMPT-BODY",
    "bearer": "SUPERFAKETOKEN0123456789",
    "logprompt": "LOG-PROMPT-BODY",
    "short": "S7Short",
}
RESOURCE_ATTRS = [
    attr("service.name", "vfo68-fixture"),
    attr("service.namespace", "lab-test"),
    attr("service.instance.id", "one"),
    attr("service.version", "1.2.3"),
    attr("deployment.environment.name", "client-env"),      # spoofed
    attr("k8s.cluster.name", "spoofed-cluster"),            # spoofed
    attr("api_key", SECRETS["resourcekey"]),
    attr("request.id", "resource-request-should-not-index"),
]


def traces_payload(resource_attrs=RESOURCE_ATTRS, trace_id=TRACE_ID):
    now = time.time_ns()
    return {"resourceSpans": [{"resource": {"attributes": resource_attrs}, "scopeSpans": [{
        "scope": {"name": "vfo68-test", "attributes": [attr("Authorization", SECRETS["spankey"]), attr("gen_ai.output.messages", SECRETS["completion"])]}, "spans": [{
            "traceId": trace_id, "spanId": SPAN_ID, "name": "fixture-request", "kind": 2,
            "startTimeUnixNano": str(now - 10**8), "endTimeUnixNano": str(now),
            "status": {"code": 2, "message": SECRETS["spankey"]},
            "attributes": [
                attr("Gen_AI.Input.Messages", SECRETS["prompt"]),
                attr("gen_ai.completion", SECRETS["completion"]),
                attr("gen_ai.tool.call.arguments", SECRETS["toolarg"]),
                attr("API_KEY", SECRETS["spankey"]),
                nested_attr("http.request.body", SECRETS["bearer"]),
                attr("llm.payload.ref", "opaque-ref-abc"),
                attr("llm.payload.status", "available"),
            ],
            "events": [{"name": "llm.request", "timeUnixNano": str(now), "attributes": [
                attr("gen_ai.prompt", SECRETS["eventprompt"]), attr("exception.message", SECRETS["bearer"])]}]}]}]}]}


def metrics_payload(count, resource_attrs=RESOURCE_ATTRS, age_ns=0, trace_id=TRACE_ID):
    now = time.time_ns() - age_ns
    return {"resourceMetrics": [{"resource": {"attributes": resource_attrs}, "scopeMetrics": [{
        "scope": {"name": "vfo68-test", "attributes": [attr("password", SECRETS["spankey"]), attr("request.id", "scope-request-should-not-index")]}, "metrics": [
            {"name": "fixture.requests", "sum": {"aggregationTemporality": 2, "isMonotonic": True,
              "dataPoints": [{"startTimeUnixNano": str(now - 10**10), "timeUnixNano": str(now),
                              "asDouble": count, "attributes": [
                                  attr("request.id", "arbitrary-request-123"),
                                  attr("llm.payload.ref", "must-not-be-a-metric-label"),
                                  attr("API_KEY", SECRETS["spankey"]),
                                  attr("http.request.method", "POST"),
                                  attr("http.route", "/fixture/{id}"),
                                  attr("gen_ai.tool.name", "fixture_tool")]}]}},
            {"name": "fixture.duration", "unit": "s", "histogram": {
                "aggregationTemporality": 2, "dataPoints": [{
                    "startTimeUnixNano": str(now - 10**10), "timeUnixNano": str(now),
                    "count": "3", "sum": 1.6, "explicitBounds": [0.1, 1.0],
                    "bucketCounts": ["1", "1", "1"],
                    "attributes": [attr("request.id", "arbitrary-request-123"),
                                   attr("API_KEY", SECRETS["spankey"])],
                    "exemplars": [{"timeUnixNano": str(now), "asDouble": 0.5,
                                   "traceId": trace_id, "spanId": SPAN_ID}]}]}}]}]}]}


def logs_payload(resource_attrs=RESOURCE_ATTRS, trace_id=TRACE_ID, structured_body=False):
    now = time.time_ns()
    return {"resourceLogs": [{"resource": {"attributes": resource_attrs + [attr("Api_Key", SECRETS["resourcekey"])]}, "scopeLogs": [{
        "scope": {"name": "vfo68-test", "attributes": [attr("Secret", SECRETS["spankey"])]}, "logRecords": [{
            "timeUnixNano": str(now), "traceId": trace_id, "spanId": SPAN_ID,
            "body": ({"kvlistValue": {"values": [attr("gen_ai.input.messages", SECRETS["logprompt"]), attr("Api_Key", SECRETS["bearer"])]}}
                     if structured_body else {"stringValue": f"request Authorization: Bearer {SECRETS['bearer']} password={SECRETS['short']} Cookie: session={SECRETS['short']} done"}),
            "attributes": [attr("gen_ai.input.messages", SECRETS["logprompt"]),
                           attr("http.request.body", SECRETS["logprompt"]),
                           attr("llm.payload.ref", "opaque-ref-abc")]}]}]}]}


class Process:
    def __init__(self, name, argv, cwd=None):
        self.name = name
        self.log = open(f"{TMPDIR}/{name}.log", "ab")
        self.proc = subprocess.Popen(argv, stdout=self.log, stderr=subprocess.STDOUT, cwd=cwd)
        procs.append(self)

    def alive(self):
        return self.proc.poll() is None

    def stop(self, kill=False):
        if self.alive():
            self.proc.send_signal(signal.SIGKILL if kill else signal.SIGTERM)
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def tail(self):
        return pathlib.Path(self.log.name).read_text(errors="replace")[-4000:]


TMPDIR = tempfile.mkdtemp(prefix="vfo68-gw-")
procs = []
atexit.register(lambda: [p.stop() for p in reversed(procs)])


def gateway_config(tempo_grpc, loki_http, prom_http, intake_grpc, intake_http, tenant_http, linux_http, codex_http=0, hermes_http=0):
    cfg = CONFIG
    # Fixture-only: loopback intake ports so multiple instances can coexist.
    cfg = cfg.replace('"0.0.0.0:4317"', f'"127.0.0.1:{intake_grpc}"')
    cfg = cfg.replace('"0.0.0.0:4318"', f'"127.0.0.1:{intake_http}"')
    cfg = cfg.replace('"0.0.0.0:4328"', f'"127.0.0.1:{tenant_http}"')
    cfg = cfg.replace('"0.0.0.0:4348"', f'"127.0.0.1:{codex_http}"')
    cfg = cfg.replace('"0.0.0.0:4358"', f'"127.0.0.1:{hermes_http}"')
    cfg = cfg.replace('"0.0.0.0:4338"', f'"127.0.0.1:{linux_http}"')
    cfg = cfg.replace('"tempo.tempo.svc:4317"', f'"127.0.0.1:{tempo_grpc}"')
    cfg = cfg.replace('"http://loki.loki.svc.cluster.local:3100"', f'"{loki_http}"')
    cfg = cfg.replace('"http://loki.loki.svc.cluster.local:3100/otlp/v1/logs"', f'"{loki_http}/otlp/v1/logs"')
    cfg = cfg.replace('"http://kube-prometheus-stack-prometheus.prom.svc:9090"', f'"{prom_http}"')
    cfg = cfg.replace('"http://kube-prometheus-stack-prometheus.prom.svc:9090/api/v1/otlp/v1/metrics"', f'"{prom_http}/api/v1/otlp/v1/metrics"')
    # The fixture rewrites only endpoints; everything else is the
    # shipped config. Comments may still mention the production names.
    code = "\n".join(l for l in cfg.splitlines() if not l.strip().startswith("//"))
    assert "0.0.0.0" not in code, "fixture listener must bind loopback only"
    assert "tempo.tempo.svc" not in code and "loki.loki.svc" not in code and "prom.svc" not in code
    path = pathlib.Path(TMPDIR) / f"gateway-{intake_http}.river"
    path.write_text(cfg)
    return path


def start_alloy(name, config_path, http_port):
    p = Process(name, [ALLOY, "run", str(config_path),
                       f"--server.http.listen-addr=127.0.0.1:{http_port}",
                       f"--storage.path={TMPDIR}/{name}"])
    assert wait_for(lambda: http(f"http://127.0.0.1:{http_port}/-/ready")[0] == 200, 30), p.tail()
    assert "failed to start scheduled component" not in pathlib.Path(p.log.name).read_text(), p.tail()
    return p


def alloy_metric(http_port, pattern):
    status, body = http(f"http://127.0.0.1:{http_port}/metrics")
    assert status == 200
    total = 0.0
    found = False
    for line in body.decode().splitlines():
        if line.startswith("#"):
            continue
        m = re.match(rf"^({pattern}[^ ]*) (\S+)$", line)
        if m:
            found = True
            total += float(m.group(2))
    return found, total


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------
prom_port = free_port()
prom_base = f"http://127.0.0.1:{prom_port}"
prom_config = pathlib.Path(TMPDIR) / "prometheus.yml"
prom_config.write_text("""
global:
  scrape_interval: 1h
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
storage:
  tsdb:
    out_of_order_time_window: 1h
""")


def start_prometheus():
    p = Process("prometheus", [PROMETHEUS, f"--config.file={prom_config}",
                               f"--storage.tsdb.path={TMPDIR}/prom-data",
                               f"--web.listen-address=127.0.0.1:{prom_port}",
                               "--web.enable-otlp-receiver",
                               "--enable-feature=exemplar-storage"])
    assert wait_for(lambda: http(f"{prom_base}/-/ready")[0] == 200, 30), p.tail()
    return p


loki_port = free_port()
loki_base = f"http://127.0.0.1:{loki_port}"
loki_config = pathlib.Path(TMPDIR) / "loki.yml"
loki_ml = free_port()
loki_config.write_text(f"""
auth_enabled: false
server:
  http_listen_address: 127.0.0.1
  http_listen_port: {loki_port}
  grpc_listen_port: {free_port()}
common:
  ring:
    kvstore:
      store: memberlist
  compactor_address: http://127.0.0.1:{loki_port}
  path_prefix: {TMPDIR}/loki
  instance_addr: 127.0.0.1
  replication_factor: 1
  storage:
    filesystem:
      chunks_directory: {TMPDIR}/loki/chunks
      rules_directory: {TMPDIR}/loki/rules
schema_config:
  configs:
    - from: "2024-04-01"
      store: tsdb
      object_store: filesystem
      schema: v13
      index:
        prefix: index_
        period: 24h
limits_config:
  otlp_config:
    resource_attributes:
      ignore_defaults: true
      attributes_config:
        - action: index_label
          attributes: [service.name, deployment.environment.name, k8s.cluster.name, k8s.namespace.name]
        - action: structured_metadata
          regex: ".*"
memberlist:
  bind_addr: [127.0.0.1]
  bind_port: {loki_ml}
  join_members: [127.0.0.1:{loki_ml}]
""")
loki_proc = Process("loki", [LOKI, f"-config.file={loki_config}"])
assert wait_for(lambda: http(f"{loki_base}/ready")[0] == 200, 60), loki_proc.tail()
log("Loki 3.6.7 fixture up")

tempo_grpc = free_port()
tempo_http = free_port()
tempo_query = free_port()
tempo_base = f"http://127.0.0.1:{tempo_query}"
tempo_config = pathlib.Path(TMPDIR) / "tempo.yml"
tempo_ml = free_port()
tempo_config.write_text(f"""
server:
  http_listen_address: 127.0.0.1
  http_listen_port: {tempo_query}
  grpc_listen_address: 127.0.0.1
  grpc_listen_port: {free_port()}
ingester:
  max_block_duration: 5s
distributor:
  receivers:
    otlp:
      protocols:
        grpc:
          endpoint: "127.0.0.1:{tempo_grpc}"
        http:
          endpoint: "127.0.0.1:{tempo_http}"
metrics_generator:
  registry: {{}}
  storage:
    path: {TMPDIR}/registry
storage:
  trace:
    backend: local
    local:
      path: {TMPDIR}/tempo/blocks
    wal:
      path: {TMPDIR}/tempo/wal
memberlist:
  bind_addr: [127.0.0.1]
  bind_port: {tempo_ml}
  join_members: [127.0.0.1:{tempo_ml}]
overrides:
  defaults:
    global:
      max_bytes_per_trace: 5242880
""")
tempo_proc = Process("tempo", [TEMPO, f"-config.file={tempo_config}"])
assert wait_for(lambda: http(f"{tempo_base}/ready")[0] == 200, 60), tempo_proc.tail()
log("Tempo 2.9.0 fixture up")

prom_proc = start_prometheus()
log("Prometheus 3.1.0 fixture up (OTLP receiver, exemplars, 1h OOO window)")

gw_http = free_port()
gw_intake_grpc = free_port()
gw_intake_http = free_port()
gw_tenant_http = free_port()
gw_linux_http = free_port()
gw_codex_http = free_port()
gw_hermes_http = free_port()
gw_config = gateway_config(tempo_grpc, loki_base, prom_base, gw_intake_grpc, gw_intake_http, gw_tenant_http, gw_linux_http, gw_codex_http, gw_hermes_http)
alloy_proc = start_alloy("alloy-main", gw_config, gw_http)
gw = f"http://127.0.0.1:{gw_intake_http}"
procs = [alloy_proc, prom_proc, loki_proc, tempo_proc]


def send(signal_name, payload):
    return http(f"{gw}/v1/{signal_name}", "POST",
                {"Content-Type": "application/json"}, json.dumps(payload).encode())


def check_codex_lan(prom_series):
    # Exercise the shipped proxy and real gateway/exporter using a disposable
    # credential and the downstream address Cilium appends in production.
    port = free_port()
    root = pathlib.Path(TMPDIR)
    conf = (ROOT.parent / "observability-ingress/overlays/codex-agent-lan/nginx.conf").read_text()
    conf = conf.replace("/tmp/", f"{root}/").replace("listen 8080;", f"listen 127.0.0.1:{port};")
    conf = conf.replace("alloy-otlp-gateway.alloy.svc.cluster.local:4348", f"127.0.0.1:{gw_codex_http}")
    conf = conf.replace("alloy-otlp-gateway.alloy.svc.cluster.local:4358", f"127.0.0.1:{gw_hermes_http}")
    conf = conf.replace("/etc/telemetry/auth/htpasswd", str(root / "htpasswd"))
    conf = conf.replace("/etc/telemetry/hermes-auth/htpasswd", str(root / "hermes-htpasswd"))
    (root / "nginx.conf").write_text(conf)
    password = secrets.token_urlsafe(24)
    digest = base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()
    (root / "htpasswd").write_text(f"codex-agent:{{SHA}}{digest}\nother:{{SHA}}{digest}\n")
    # VFO-15: the Hermes traces route uses its own dedicated htpasswd file.
    hermes_password = secrets.token_urlsafe(24)
    hermes_digest = base64.b64encode(hashlib.sha1(hermes_password.encode()).digest()).decode()
    (root / "hermes-htpasswd").write_text(f"hermes:{{SHA}}{hermes_digest}\n")
    proxy = Process("lan-proxy", [os.environ["NGINX_BINARY"], "-p", TMPDIR, "-c", str(root / "nginx.conf"),
                                 "-g", "daemon off;"])
    url = f"http://127.0.0.1:{port}"
    try:
        assert wait_for(lambda: http(url + "/-/healthy")[0] == 200), proxy.tail()

        def post(service="t3code-server", age_ns=0, user="codex-agent", peer="10.244.2.198",
                 path="/v1/metrics", method="POST", secret=None, payload=None):
            credentials = base64.b64encode(f"{user}:{secret or password}".encode()).decode()
            headers = {"Content-Type": "application/json", "Content-Encoding": "gzip",
                       "Authorization": "Basic " + credentials, "X-Forwarded-For": peer,
                       "X-Verified-Source": "codex-agent"}
            if payload is None:
                attrs = [attr("service.name", service), attr("host.name", "untrusted"),
                         attr("k8s.cluster.name", "untrusted")]
                payload = metrics_payload(7, attrs, age_ns=age_ns)
                metric = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
                metric["name"] = "t3_provider_turns_total"
                point = metric["sum"]["dataPoints"][0]
                metric["sum"]["dataPoints"] = [
                    {**point, "attributes": [attr("outcome", outcome), attr("provider", "codex"),
                                         attr("thread_id", "fixture")]}
                    for outcome in ("success", "failure")
                ]
            body = gzip.compress(json.dumps(payload).encode())
            return http(url + path, method, headers, body)[0]

        assert post(user="unknown") == 401
        assert post(user="other") == 403
        assert post(peer="") == 403
        assert post(peer="10.244.2.198, 192.0.2.1") == 403
        assert post(method="GET") == 405
        for path in ("/v1/logs", "/api/v1/write", "/v1/metrics?query=unused"):
            assert post(path=path) == 404, path
        # VFO-15: the two LAN routes are credential-exclusive. The codex
        # user is absent from the Hermes htpasswd and vice versa; a failed
        # password answers 401 on the front listener and never consumes the
        # source rate quota.
        assert post(user="codex-agent", path="/v1/traces") == 401
        assert post(user="hermes", secret=hermes_password, path="/v1/metrics") == 401
        assert post(path="/v1/traces", secret="wrong-hermes-value") == 401
        assert post(service="expired-codex", age_ns=360 * 10**9) == 200
        assert post() == 200
        query = 't3_provider_turns_total{service_name="t3code-server",host_name="codex-agent",provider="codex"}'
        assert wait_for(lambda: bool(prom_series(query))), "LAN metric missing"
        results = prom_series(query)
        assert {r["metric"]["outcome"] for r in results} == {"success", "failure"}, results
        for row in results:
            assert row["value"][1] == "7" and "k8s_cluster_name" not in row["metric"], row
            assert "thread_id" not in row["metric"]
        assert not prom_series('count_over_time(t3_provider_turns_total{service_name="expired-codex"}[15m])')
        assert 429 in [post() for _ in range(8)]
        log("LAN write: auth, private peer, exact route, rate, age and Prometheus host identity verified")

        # VFO-15 Hermes traces route: dedicated credential, exact path,
        # dedicated 4358 receiver. The gateway forces the inventoried
        # identity and strips cluster spoofing; the traces-only receiver
        # cannot duplicate the metrics route.
        hermes_trace_id = "dd153344556677889900aabbccddeeff"
        hermes_attrs = [attr("service.name", "spoofed-hermes"), attr("host.name", "spoofed-host"),
                        attr("k8s.cluster.name", "spoofed")]
        status, body = post(user="hermes", secret=hermes_password, path="/v1/traces",
                            payload=traces_payload(hermes_attrs, hermes_trace_id))
        assert status in (200, 203), (status, body[:300])
        assert wait_for(lambda: http(f"{tempo_base}/api/traces/{hermes_trace_id}")[0] == 200, 30), \
            "hermes trace not retrievable"
        hermes_trace = http(f"{tempo_base}/api/traces/{hermes_trace_id}")[1].decode(errors="replace")
        assert "hermes-agent" in hermes_trace, hermes_trace[:500]
        assert "spoofed" not in hermes_trace, hermes_trace[:500]
        assert not prom_series('fixture_requests_total{service_name="spoofed-hermes"}')
        log("LAN traces: Hermes credential exclusivity, 4358 receiver and forced identity verified")
    finally:
        proxy.stop()


try:
    # -----------------------------------------------------------------------
    # 1. One synthetic request emits all three signals with matching identity.
    # -----------------------------------------------------------------------
    for name, payload in (("traces", traces_payload()),
                          ("metrics", metrics_payload(5)),
                          ("logs", logs_payload())):
        status, body = send(name, payload)
        assert status in (200, 203), (name, status, body[:300])
    log("gateway accepted traces/metrics/logs over OTLP/HTTP")

    # Authenticated proxy identities choose distinct listeners. Client headers,
    # resource cluster values and host values cannot cross-assign source identity.
    tenant_attrs = [attr("service.name", "fixture-tenant"), attr("k8s.cluster.name", "spoofed"), attr("host.name", "spoofed-host")]
    linux_attrs = [attr("service.name", "fixture-linux"), attr("k8s.cluster.name", "spoofed"), attr("host.name", "spoofed-host")]
    tenant_trace_id = "aabb3344556677889900aabbccddeeff"
    linux_trace_id = "ccdd3344556677889900aabbccddeeff"
    for port, attrs, source_trace in ((gw_tenant_http, tenant_attrs, tenant_trace_id), (gw_linux_http, linux_attrs, linux_trace_id)):
        for name, payload in (("traces", traces_payload(attrs, source_trace)), ("metrics", metrics_payload(11, attrs, trace_id=source_trace)), ("logs", logs_payload(attrs, source_trace))):
            status, body = http(f"http://127.0.0.1:{port}/v1/{name}", "POST",
                                {"Content-Type": "application/json", "X-Telemetry-Source": "spoofed-header"},
                                json.dumps(payload).encode())
            assert status in (200, 203), (name, status, body[:300])
        status, body = http(f"http://127.0.0.1:{port}/v1/logs", "POST",
                            {"Content-Type": "application/json"},
                            json.dumps(logs_payload(attrs, source_trace, structured_body=True)).encode())
        assert status in (200, 203), ("structured-log", status, body[:300])

    # Prometheus: cumulative counter + histogram + exemplar, promoted labels,
    # authoritative identity (spoofed cluster/env overwritten).
    def prom_series(metric):
        data = json.loads(http(f"{prom_base}/api/v1/query?" + urllib.parse.urlencode({"query": metric}))[1])
        return data["data"]["result"]

    if os.environ.get("NGINX_BINARY"):
        check_codex_lan(prom_series)

    assert wait_for(lambda: bool(prom_series('fixture_requests_total{service_name="fixture-tenant"}'))), f"tenant fixture metric missing; series={prom_series('fixture_requests_total')}"
    tenant_labels = prom_series('fixture_requests_total{service_name="fixture-tenant"}')[0]["metric"]
    assert tenant_labels.get("k8s_cluster_name") == "tenant-fixture-a" and "host_name" not in tenant_labels, tenant_labels
    assert "request_id" not in tenant_labels and "API_KEY" not in tenant_labels and "api_key" not in tenant_labels
    assert "llm_payload_ref" not in tenant_labels
    assert tenant_labels.get("http_request_method") == "POST", tenant_labels
    assert tenant_labels.get("http_route") == "/fixture/{id}", tenant_labels
    assert tenant_labels.get("gen_ai_tool_name") == "fixture_tool", tenant_labels
    assert wait_for(lambda: bool(prom_series('fixture_requests_total{service_name="fixture-linux"}'))), "linux fixture metric missing"
    linux_labels = prom_series('fixture_requests_total{service_name="fixture-linux"}')[0]["metric"]
    assert linux_labels.get("host_name") == "linux-fixture" and "k8s_cluster_name" not in linux_labels, linux_labels
    assert "request_id" not in linux_labels and "api_key" not in linux_labels
    log("source fixtures: cluster and standalone host identity stamped pre-batch; metric labels allowlisted")

    # Prometheus' permanently too-old response is HTTP 500. An adversarial
    # two-hour-old point must be retried only within the configured finite
    # window, then disappear from the queue without creating a series.
    stale_attrs = [attr("service.name", "fixture-stale")]
    status, body = send("metrics", metrics_payload(9, stale_attrs, age_ns=2 * 60 * 60 * 10**9))
    assert status in (200, 203), (status, body[:300])
    assert wait_for(lambda: "HTTP Status Code 500" in alloy_proc.tail(), 15), \
        "Prometheus too-old HTTP 500 was not reported by the exporter"
    assert "not retryable error" in alloy_proc.tail() and "Dropping data" in alloy_proc.tail(), \
        "permanently too-old sample was not surfaced as an explicit drop"
    assert alloy_metric(gw_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')[1] == 0, \
        "permanently too-old batch remained queued"
    assert not prom_series('fixture_requests_total{service_name="fixture-stale"}'), "too-old datapoint was unexpectedly ingested"
    log("Prometheus too-old HTTP 500: explicitly marked permanent, dropped, queue empty, no series")

    assert wait_for(lambda: prom_series('fixture_requests_total{service_name="vfo68-fixture"}')), "counter missing in Prometheus"
    labels = prom_series('fixture_requests_total{service_name="vfo68-fixture"}')[0]["metric"]
    assert float(prom_series('fixture_requests_total{service_name="vfo68-fixture"}')[0]["value"][1]) == 5
    assert labels["service_name"] == "vfo68-fixture" and labels["service_namespace"] == "lab-test"
    assert labels["service_instance_id"] == "one" and labels["service_version"] == "1.2.3"
    assert labels["k8s_cluster_name"] == "management", labels  # spoof overwritten
    assert labels["deployment_environment_name"] == "homelab", labels
    assert "api_key" not in str(labels) and SECRETS["resourcekey"] not in str(labels)
    assert prom_series('fixture_duration_seconds_bucket{le="1"}')[0]["value"][1] == "2"
    ex = json.loads(http(f"{prom_base}/api/v1/query_exemplars?" + urllib.parse.urlencode(
        {"query": "fixture_duration_seconds_bucket", "start": int(time.time()) - 60,
         "end": int(time.time())}))[1])["data"]
    assert any(e["labels"].get("trace_id") == TRACE_ID for s in ex for e in s["exemplars"]), ex
    target_info = json.dumps(prom_series('target_info{service_name="vfo68-fixture"}'))
    assert "resource-request-should-not-index" not in target_info, target_info
    assert "scope-request-should-not-index" not in json.dumps(prom_series('otel_scope_info')), "metric scope attributes leaked"
    log("Prometheus: cumulative counter/histogram/exemplar + promoted identity verified")

    # Loki: native OTLP path, index labels per PR47 allowlist, redacted body.
    def loki_entries(service_name="vfo68-fixture"):
        q = urllib.parse.quote(f'{{service_name="{service_name}"}}')
        params = f"query={q}&start={int(time.time()*1e9)-300*10**9}&end={int(time.time()*1e9)+10**9}&limit=10"
        status, body = http(f"{loki_base}/loki/api/v1/query_range?{params}")
        assert status == 200, body[:300]
        return json.loads(body)["data"]["result"]

    assert wait_for(lambda: loki_entries()), "log missing in Loki"
    raw = json.dumps(loki_entries())
    assert SECRETS["bearer"] not in raw and "[REDACTED]" in raw, "bearer token not redacted"
    assert SECRETS["logprompt"] not in raw, "LLM body leaked into logs"
    assert "opaque-ref-abc" in raw, "opaque payload reference lost"
    # The gateway must deliver correct identity. The precise index-label vs
    # structured-metadata split is PR47's Loki-side policy, already verified
    # against the real binary in PR47's own fixtures; this fixture only
    # asserts the identity attributes arrived and content was redacted.
    entry_labels = loki_entries()[0]["stream"]
    assert entry_labels.get("k8s_cluster_name") == "management"
    assert entry_labels.get("deployment_environment_name") == "homelab"
    assert entry_labels.get("service_name") == "vfo68-fixture"
    log("Loki: /otlp/v1/logs path, stamped identity arrived, redaction verified")

    # Tempo: gRPC path, redaction, payload refs preserved, identity stamped.
    assert wait_for(lambda: http(f"{tempo_base}/api/traces/{TRACE_ID}")[0] == 200, 90), "trace not retrievable"
    trace_text = http(f"{tempo_base}/api/traces/{TRACE_ID}")[1].decode(errors="replace")
    for secret in SECRETS.values():
        assert secret not in trace_text, f"secret {secret[:12]}... leaked into Tempo"
    assert "opaque-ref-abc" in trace_text and "available" in trace_text
    assert "management" in trace_text and "spoofed-cluster" not in trace_text
    assert "client-env" not in trace_text
    log("Tempo: OTLP/gRPC path, full LLM/credential redaction, payload refs preserved")

    assert wait_for(lambda: http(f"{tempo_base}/api/traces/{tenant_trace_id}")[0] == 200, 30)
    tenant_trace = http(f"{tempo_base}/api/traces/{tenant_trace_id}")[1].decode(errors="replace")
    assert "tenant-fixture-a" in tenant_trace and "spoofed-cluster" not in tenant_trace and "spoofed-host" not in tenant_trace
    assert wait_for(lambda: http(f"{tempo_base}/api/traces/{linux_trace_id}")[0] == 200, 30)
    linux_trace = http(f"{tempo_base}/api/traces/{linux_trace_id}")[1].decode(errors="replace")
    assert "linux-fixture" in linux_trace and "k8s.cluster.name" not in linux_trace and "spoofed-host" not in linux_trace
    tenant_logs = json.dumps(loki_entries("fixture-tenant"))
    linux_logs = json.dumps(loki_entries("fixture-linux"))
    assert "tenant-fixture-a" in tenant_logs and "spoofed-cluster" not in tenant_logs
    assert "linux-fixture" in linux_logs and "spoofed-cluster" not in linux_logs
    assert "[REDACTED structured log body]" in tenant_logs and "[REDACTED structured log body]" in linux_logs
    for secret in SECRETS.values():
        assert secret not in tenant_logs and secret not in linux_logs
    log("tenant and standalone host identity verified in Tempo and Loki; all synthetic secrets absent")

    # Receiver protocol hygiene (auth itself is enforced at the PR39 proxy).
    assert http(f"{gw}/v1/traces")[0] in (405, 400), "GET must be rejected"
    assert http(f"{gw}/v1/traces", "POST", {"Content-Type": "application/json"}, b"{")[0] == 400
    log("receiver rejects non-POST and malformed bodies")

    # -----------------------------------------------------------------------
    # 2. Outage: Prometheus down. Gateway stays responsive, drops are visible,
    #    recovery works, and a finite retry budget bounds stale batches.
    # -----------------------------------------------------------------------
    prom_proc.stop()
    assert not prom_proc.alive()
    t0 = time.monotonic()
    for i in range(5):
        status, body = send("metrics", metrics_payload(6 + i))
        assert status in (200, 203), (status, body[:200])
        assert time.monotonic() - t0 < 10, "gateway blocked application sender during outage"
    log("gateway accepted metrics while Prometheus was down (nonblocking)")

    # Alloy v1.22 uses the new OTel internal telemetry schema: exporter send
    # failures surface as otelcol_exporter_queue_size backlog plus http client
    # request counts labeled with error_type (no per-point send_failed counter).
    assert wait_for(lambda: alloy_metric(gw_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')[1] > 0, 60), \
        "no exporter queue backlog during outage\n" + alloy_proc.tail()
    found_err, errcount = alloy_metric(gw_http, r'http_client_request_body_size_bytes_count\{.*prometheus.*error_type')
    assert found_err and errcount > 0, "no failed http export requests counted during outage"
    log("exporter queue backlog + failed-request error metrics visible during outage")

    prom_proc = start_prometheus()
    procs.append(prom_proc)
    status, body = send("metrics", metrics_payload(7))
    assert status in (200, 203)
    # Queued outage batches (6..10) may arrive after the fresh value 7; the
    # counter must simply have advanced past 5.
    assert wait_for(
        lambda: bool(prom_series('fixture_requests_total{service_name="vfo68-fixture"}')) and
        float(prom_series('fixture_requests_total{service_name="vfo68-fixture"}')[0]["value"][1]) >= 7,
        60), "no recovery after Prometheus restart"
    log("recovered after backend restart; queued/retried batch delivered")

    # -----------------------------------------------------------------------
    # 3. Finite retry + actual overflow under production request/retry settings.
    #    Observe loss as well as occupancy; a saturated queue alone is not loss.
    # -----------------------------------------------------------------------
    # Every intake port is independent and bound to loopback.
    gw2_http = free_port()
    gw2_config = gateway_config(tempo_grpc, loki_base, prom_base,
                                free_port(), free_port(), free_port(), free_port())
    alloy2 = start_alloy("alloy-fastretry", gw2_config, gw2_http)
    procs.append(alloy2)
    prom_proc.stop()
    # intake http port for gw2: read it back from the generated config file.
    gw2_intake = int(re.search(r'http \{\s*endpoint              = "127\.0\.0\.1:(\d+)"', gw2_config.read_text()).group(1))
    gw2 = f"http://127.0.0.1:{gw2_intake}"

    def send2(payload):
        return http(f"{gw2}/v1/metrics", "POST",
                    {"Content-Type": "application/json"}, json.dumps(payload).encode())

    peak = 0.0
    for i in range(20):
        payload = metrics_payload(100 + i)
        counter = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["sum"]
        counter["dataPoints"] *= 600  # force full batches, not only a transient full queue
        send2(payload)
        if i % 2 == 0:
            peak = max(peak, alloy_metric(gw2_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')[1])
        time.sleep(0.02)
    peak = max(peak, alloy_metric(gw2_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')[1])
    _, capacity = alloy_metric(gw2_http, r'otelcol_exporter_queue_capacity\{.*prometheus.*data_type=.metrics.')
    assert capacity == 1, f"unexpected production queue capacity {capacity}"
    assert peak >= capacity, f"queue never saturated (peak {peak}); overflow not exercised"
    assert wait_for(lambda: "sending queue is full" in pathlib.Path(alloy2.log.name).read_text(), 5), \
        "queue capacity was reached but no overflow drop was observed"
    log(f"queue saturated at capacity {capacity:g}; actual queue-full loss recorded")

    time.sleep(34)  # actual production batch/retry/request budgets plus scheduling margin
    _, qsize_now = alloy_metric(gw2_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')
    assert qsize_now == 0, f"queue still holding batches after retry expiry: {qsize_now}"
    _, err_after = alloy_metric(gw2_http, r'http_client_request_body_size_bytes_count\{.*prometheus.*error_type')
    time.sleep(5)
    _, err_later = alloy_metric(gw2_http, r'http_client_request_body_size_bytes_count\{.*prometheus.*error_type')
    assert err_after > 0 and err_later == err_after, "export requests retried beyond finite budget"
    log(f"finite retry budget honored: queue drained to 0, failed-request count stable at {err_after:g}")
    alloy2.stop()

    # -----------------------------------------------------------------------
    # 4. Kill the main gateway with telemetry still queued and the backend
    #    down. A fresh process must not replay that accepted-but-lost batch.
    # -----------------------------------------------------------------------
    pending = metrics_payload(1234)
    pending_metric = pending["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
    pending_metric["name"] = "fixture.crash.pending"
    pending_metric["sum"]["dataPoints"] *= 600
    for _ in range(3):
        status, _ = send("metrics", pending)
        assert status in (200, 203)
    assert wait_for(lambda: alloy_metric(gw_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')[1] > 0, 3), \
        "no pending queue at crash; loss case would be vacuous"
    alloy_proc.stop(kill=True)
    prom_proc = start_prometheus()
    procs.append(prom_proc)
    alloy_proc = start_alloy("alloy-restart", gw_config, gw_http)
    procs.append(alloy_proc)
    restart_trace_id = "ffeeddccbbaa00998877665544332211"
    assert http(f"{tempo_base}/api/traces/{restart_trace_id}")[0] == 404
    status, body = send("traces", traces_payload(trace_id=restart_trace_id))
    assert status in (200, 203)
    assert wait_for(lambda: http(f"{tempo_base}/api/traces/{restart_trace_id}")[0] == 200, 30)
    time.sleep(2)  # healthy exporter plus 1s batch timeout would have flushed replay
    assert not prom_series("fixture_crash_pending_total"), "crash-pending data unexpectedly replayed"
    assert alloy_metric(gw_http, r'otelcol_exporter_queue_size\{.*prometheus.*data_type=.metrics.')[1] == 0
    log("SIGKILL with queued metrics: accepted batch lost; fresh trace delivered after restart")

    print("PASS: routing/protocol paths, source identity, adversarial redaction, "
          "metric-label allowlist, exemplars, outage/recovery, bounded retry, overflow, restart")
finally:
    for p in procs:
        p.stop()
