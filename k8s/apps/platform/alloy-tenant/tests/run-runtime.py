#!/usr/bin/env python3
"""Runtime fixtures for the staged VFO-70 tenant collectors.

Runs the pinned Alloy v1.22.0 against pinned Loki 3.6.7 and pinned
Prometheus 3.1.0 on loopback only, using the *rendered* staged configs.
Only discovery sources, sink URLs, path prefixes and retry/poll timings
are rewritten; every processing stage is the shipped one. Synthetic
payloads and credentials only; no real data or credentials touch these
fixtures. Numbered scenarios:

  F1 node collector: own-node filtering, stable labels, cluster/
     environment external labels, CRI source timestamps
  F2 restart resume from persisted positions (no duplicates, gap lines
     delivered) on the release-isolated state dir
  F3 Loki outage: observable retry-exhaustion drops, recovery after
  F4 redaction: short/quoted/escaped/bearer forms + JSON validity
  F5 cluster collector remote-write: cluster/environment labels arrive
     at real Prometheus; buffering recovers while Alloy stays running.
     Pinned 1.22.0 restart gaps are accepted: samples still in the WAL
     are not delivered after recreation. No restart replay is promised.
  F6 OTLP: in-cluster receiver -> authenticated push. Old log
     timestamps are still exported, demonstrating why the overlay remains
     gated on sender expiry across queues and retries.

Env: ALLOY_BINARY, LOKI_BINARY, PROMETHEUS_BINARY, RENDER_TENANT,
RENDER_TENANT_OTLP, WORK.
"""
import json
import base64
import os
import pathlib
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import yaml

ALLOY = os.environ["ALLOY_BINARY"]
LOKI = os.environ["LOKI_BINARY"]
PROM = os.environ["PROMETHEUS_BINARY"]
PROMTOOL = os.environ.get("PROMTOOL_BINARY", str(pathlib.Path(PROM).with_name("promtool")))
RENDER_TENANT = pathlib.Path(os.environ["RENDER_TENANT"])
RENDER_OTLP = pathlib.Path(os.environ["RENDER_TENANT_OTLP"])
WORK = pathlib.Path(os.environ["WORK"])
WORK.mkdir(parents=True, exist_ok=True)

FAILURES = []
T0 = datetime.now(timezone.utc).replace(microsecond=0)


def check(cond, msg):
    if cond:
        print(f"  ok: {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL: {msg}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http_json(url, timeout=10.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError:
        raise
    except Exception:
        return None


def cri(ts, text, flag="F", stream="stdout"):
    return f"{ts.strftime('%Y-%m-%dT%H:%M:%S')}.{ts.microsecond:06d}000Z {stream} {flag} {text}\n"


def ts_ns(ts):
    import calendar
    return calendar.timegm(ts.timetuple()) * 1_000_000_000 + ts.microsecond * 1000


class Loki:
    def __init__(self, port):
        self.port = port
        self.dir = WORK / f"loki-{port}"
        self.dir.mkdir(exist_ok=True)
        self.cfg = self.dir / "loki.yaml"
        self.cfg.write_text(f"""
auth_enabled: false
server:
  http_listen_address: 127.0.0.1
  http_listen_port: {port}
  grpc_listen_address: 127.0.0.1
  grpc_listen_port: {port + 1}
memberlist:
  bind_addr: [127.0.0.1]
  bind_port: {free_port()}
common:
  instance_addr: 127.0.0.1
  path_prefix: {self.dir}
  replication_factor: 1
  ring: {{ kvstore: {{ store: inmemory }} }}
  storage:
    filesystem:
      chunks_directory: {self.dir}/chunks
      rules_directory: {self.dir}/rules
schema_config:
  configs:
    - from: "2024-01-01"
      store: tsdb
      object_store: filesystem
      schema: v13
      index: {{ prefix: index_, period: 24h }}
limits_config:
  reject_old_samples: false
  ingestion_rate_mb: 16
  ingestion_burst_size_mb: 32
""")
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([LOKI, f"-config.file={self.cfg}"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/ready", timeout=2) as r:
                    if r.read().decode().strip() == "ready":
                        return
            except Exception:
                time.sleep(0.5)
        raise SystemExit("loki not ready")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(timeout=30)

    def query(self, selector, minutes=30):
        end = time.time() + 60
        start = end - minutes * 60
        data = http_json(f"http://127.0.0.1:{self.port}/loki/api/v1/query_range"
                         f"?query={urllib.parse.quote(selector)}&start={int(start)}&end={int(end)}"
                         "&limit=5000&direction=forward")
        out = []
        for stream in data["data"]["result"]:
            for ts, line in stream["values"]:
                out.append((stream["stream"], int(ts), line))
        return out

    def wait_for(self, selector, count, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            entries = self.query(selector)
            if len(entries) >= count:
                return entries
            time.sleep(1)
        return self.query(selector)


class Alloy:
    def __init__(self, config, storage, name, env):
        self.name = name
        self.storage = pathlib.Path(storage)
        self.storage.mkdir(parents=True, exist_ok=True)
        self.cfgpath = self.storage / "config.alloy"
        self.cfgpath.write_text(config)
        self.port = free_port()
        self.env = {**os.environ, **env}
        self.proc = None

    def start(self):
        log = (self.storage / "alloy.log").open("ab")
        self.proc = subprocess.Popen(
            [ALLOY, "run", str(self.cfgpath), f"--storage.path={self.storage}",
             f"--server.http.listen-addr=127.0.0.1:{self.port}",
             "--stability.level=generally-available"],
            stdout=log, stderr=log, env=self.env)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/metrics", timeout=2).read()
                return
            except Exception:
                time.sleep(0.3)
        tail = (self.storage / "alloy.log").read_text(errors="replace")[-2000:]
        raise SystemExit(f"alloy {self.name} did not start:\n{tail}")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(timeout=30)

    def metric(self, name):
        body = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/metrics", timeout=5).read().decode()
        total = 0.0
        for line in body.splitlines():
            if line.startswith(name + "{") or line.startswith(name + " "):
                total += float(line.rsplit(" ", 1)[1])
        return total


class Prometheus:
    def __init__(self, port):
        self.port = port
        self.dir = WORK / f"prom-{port}"
        self.dir.mkdir(exist_ok=True)

    def start(self):
        self.write_config()
        self.log = (self.dir / "prom.log").open("ab")
        self.proc = subprocess.Popen(
            [PROM, f"--config.file={self.dir}/prom.yaml",
             f"--storage.tsdb.path={self.dir}/tsdb",
             "--web.enable-remote-write-receiver",
             f"--web.listen-address=127.0.0.1:{self.port}"],
            stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/-/ready", timeout=2):
                    return
            except Exception:
                time.sleep(0.5)
        raise SystemExit("prometheus not ready:\n" + (self.dir / "prom.log").read_text()[-1500:])

    def write_config(self):
        (self.dir / "prom.yaml").write_text("global:\n  scrape_interval: 60s\n")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(timeout=30)

    def query(self, promql):
        data = http_json(f"http://127.0.0.1:{self.port}/api/v1/query"
                         f"?query={urllib.parse.quote(promql)}")
        return data["data"]["result"]


def render_config(path, release):
    for d in yaml.safe_load_all(pathlib.Path(path).read_text()):
        if d and d.get("kind") == "ConfigMap" and d.get("metadata", {}).get("name") == release:
            return d["data"]["config.alloy"]
    raise SystemExit(f"ConfigMap {release} not found in {path}")


def sub_once(text, old, new, label):
    if text.count(old) != 1:
        raise SystemExit(f"config drift: expected one occurrence of {label!r}")
    return text.replace(old, new)



def _strip_blocks(cfg, header_re):
    out = []
    i = 0
    n = len(cfg)
    import re as _re
    while i < n:
        m = _re.compile(header_re).search(cfg, i)
        if not m:
            out.append(cfg[i:])
            break
        out.append(cfg[i:m.start()])
        j = cfg.index("{", m.start())
        depth = 0
        k = j
        while k < n:
            if cfg[k] == "{":
                depth += 1
            elif cfg[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        i = k + 1
        while i < n and cfg[i] == "\n":
            i += 1
    return "".join(out)


def strip_cluster_scrapes(cfg):
    cfg = _strip_blocks(cfg, r'prometheus\.scrape "(kubelet|cadvisor|ksm)" \{')
    cfg = _strip_blocks(cfg, r'discovery\.(kubernetes|relabel) "(nodes|kubelet|cadvisor|ksm)" \{')
    return strip_events(cfg)


def strip_events(cfg):
    cfg = _strip_blocks(cfg, r'loki\.source\.kubernetes_events "events" \{')
    cfg = _strip_blocks(cfg, r'loki\.process "events" \{')
    cfg = _strip_blocks(cfg, r'loki\.write "loki" \{')
    return cfg


def strip_remote_write(cfg):
    cfg = _strip_blocks(cfg, r'prometheus\.scrape "alloy_self" \{')
    cfg = _strip_blocks(cfg, r'prometheus\.exporter\.self "alloy" \{')
    return _strip_blocks(cfg, r'prometheus\.remote_write "central" \{')


BASE_ENV = {
    "TENANT_CLUSTER_NAME": "fixture-cluster-a",
    "TENANT_ENVIRONMENT": "vps",
    "TELEMETRY_USERNAME": "fixture-cluster-a",
    "TELEMETRY_PASSWORD": "synthetic-fixture-password",
    "ALLOY_TENANT_NAMESPACE_KEEP": ".*",
}


def node_test_config(loki_url, root, remote_url, fast=False):
    cfg = render_config(RENDER_TENANT, "alloy-tenant-logs")
    cfg = sub_once(cfg, 'discovery.kubernetes "pods" {\n  role = "pod"\n}\n', "", "discovery block")
    cfg = sub_once(cfg, "targets = discovery.kubernetes.pods.targets", "targets = __STATIC_TARGETS__", "targets")
    cfg = sub_once(cfg, '"/var/log/pods/', f'"{root}/var/log/pods/', "path prefix")
    cfg = sub_once(cfg, "sys.env(\"TELEMETRY_LOKI_PUSH_URL\")", json.dumps(loki_url), "loki url")
    cfg = sub_once(cfg, "sys.env(\"TELEMETRY_REMOTE_WRITE_URL\")", json.dumps(remote_url), "remote-write url")
    cfg = sub_once(cfg, 'sync_period = "15s"', 'sync_period = "2s"', "sync")
    cfg = sub_once(cfg, 'max_wait_time = "2s"', 'max_wait_time = "1s"', "multiline")
    if fast:
        cfg = cfg.replace('scrape_interval = "30s"',
                          'scrape_interval = "1s"\n  scrape_timeout = "900ms"')
        cfg = sub_once(cfg, "max_backoff_retries = 10", "max_backoff_retries = 2", "retries")
        cfg = sub_once(cfg, 'min_backoff_period  = "500ms"', 'min_backoff_period  = "100ms"', "min backoff")
        cfg = sub_once(cfg, 'max_backoff_period  = "5m"', 'max_backoff_period  = "300ms"', "max backoff")
    return cfg


def inject_targets(cfg, targets):
    def hcl(t):
        return "{ " + ", ".join(f'"{k}" = "{v}"' for k, v in t.items()) + " }"
    rendered = "[\n" + "".join("    " + hcl(t) + ",\n" for t in targets) + "  ]"
    return sub_once(cfg, "__STATIC_TARGETS__", rendered, "static targets")


def pod_target(ns, pod, uid, container, node, path):
    return {
        "__address__": "unused",
        "__meta_kubernetes_pod_node_name": node,
        "__meta_kubernetes_namespace": ns,
        "__meta_kubernetes_pod_name": pod,
        "__meta_kubernetes_pod_uid": uid,
        "__meta_kubernetes_pod_container_name": container,
        "__meta_kubernetes_pod_controller_name": "",
        "__meta_kubernetes_pod_label_app_kubernetes_io_name": "",
        "__meta_kubernetes_pod_label_app": "",
        "__meta_kubernetes_pod_label_release": "",
        "__meta_kubernetes_pod_label_app_kubernetes_io_instance": "",
        "__meta_kubernetes_pod_label_component": "",
        "__meta_kubernetes_pod_label_app_kubernetes_io_component": "",
        "__path__": path,
    }


# ---------------------------------------------------------------- F1-F4
def fixtures_node():
    print("F1-F4 node collector")
    root = WORK / "node"
    if root.exists():
        shutil.rmtree(root)
    (root / "var/log/pods").mkdir(parents=True)
    state = root / "state"
    state.mkdir()

    def write_log(ns, pod, uid, container, lines):
        d = root / f"var/log/pods/{ns}_{pod}_{uid}/{container}"
        d.mkdir(parents=True, exist_ok=True)
        f = d / "0.log"
        f.write_text("".join(lines))
        return str(f)

    mine = write_log("app", "web-1", "u1", "main",
                     [cri(T0, "hello-fixture"),
                      cri(T0 + timedelta(seconds=1), '{"password": "hunter2", "user": "bob"}'),
                      cri(T0 + timedelta(seconds=2), "api_key: short"),
                      cri(T0 + timedelta(seconds=3), "password=\"q\""),
                      cri(T0 + timedelta(seconds=4), "Authorization: Bearer " + ("x" * 24)),
                      cri(T0 + timedelta(seconds=5), "token: t")])
    other = write_log("other", "db-1", "u2", "main", [cri(T0, "foreign-node-line")])
    skipped = write_log("skipme", "x-1", "u3", "main", [cri(T0, "skipped-namespace-line")])

    loki = Loki(free_port())
    loki.start()
    prom = Prometheus(free_port())
    prom.start()
    remote_url = f"http://127.0.0.1:{prom.port}/api/v1/write"
    env = dict(BASE_ENV, NODE_NAME="node-a")
    targets = [pod_target("app", "web-1", "u1", "main", "node-a", mine),
               pod_target("other", "db-1", "u2", "main", "node-b", other),
               pod_target("skipme", "x-1", "u3", "main", "node-a", skipped)]
    cfg = inject_targets(node_test_config(f"http://127.0.0.1:{loki.port}/loki/api/v1/push", root, remote_url), targets)
    env["ALLOY_TENANT_NAMESPACE_KEEP"] = "app|other"
    alloy2 = alloy3 = None
    alloy = Alloy(cfg, state, "node", env)
    alloy.start()
    try:
        entries = loki.wait_for('{cluster="fixture-cluster-a",environment="vps"}', 6, timeout=40)
        lines = {e[2] for e in entries}
        check(any("hello-fixture" in l for l in lines), "F1 own-node line delivered")
        check(not any("foreign-node-line" in l for l in lines), "F1 foreign-node line not tailed")
        check(not any("skipped-namespace-line" in l for l in lines), "F1 namespace allowlist excludes")
        stream = next(e[0] for e in entries if "hello-fixture" in e[2])
        check(stream.get("namespace") == "app" and stream.get("pod") == "web-1"
              and stream.get("container") == "main" and stream.get("node") == "node-a",
              "F1 stable stream labels")
        check(stream.get("cluster") == "fixture-cluster-a" and stream.get("environment") == "vps",
              "F1 cluster/environment external labels")
        deadline = time.time() + 40
        self_up = []
        while time.time() < deadline:
            self_up = prom.query('up{job="integrations/self",cluster="fixture-cluster-a",collector_role="node",node="node-a"}')
            if self_up:
                break
            time.sleep(1)
        check(bool(self_up), "F1 node Alloy self-health arrives centrally with node identity")
        metric_names = prom.query('prometheus_remote_storage_enqueue_retries_total{job="integrations/self",collector_role="node",node="node-a"}')
        check(bool(metric_names),
              "F1 central self-metrics include scrape/remote-write operational series")
        ts = next(int(e[1]) for e in entries if "hello-fixture" in e[2])
        check(abs(ts - ts_ns(T0)) < 2_000_000_000, "F1 CRI source timestamp preserved")

        # F4 redaction + JSON validity
        check('{"password": "[REDACTED]", "user": "bob"}' in lines, "F4 JSON redaction keeps JSON valid")
        json.loads(next(l for l in lines if l.startswith("{")))
        check("api_key: REDACTED" in lines, "F4 short bare credential redacted")
        check('password=REDACTED' in lines, "F4 quoted short credential redacted")
        check("Authorization: REDACTED [REDACTED]" in lines or "Bearer [REDACTED]" in lines,
              "F4 bearer token redacted")
        check("token: REDACTED" in lines, "F4 single-char credential redacted")

        # F2 restart resume
        alloy.stop()
        with open(mine, "a") as f:
            f.write(cri(datetime.now(timezone.utc), "gap-line-while-down"))
        alloy2 = Alloy(cfg, state, "node2", env)
        alloy2.start()
        entries = loki.wait_for('{cluster="fixture-cluster-a"} |= "gap-line-while-down"', 1, timeout=40)
        check(bool(entries), "F2 gap line delivered after restart")
        all_lines = [e[2] for e in loki.query('{cluster="fixture-cluster-a"}')]
        check(all_lines.count("hello-fixture") == 1, "F2 no duplicates after resume")
        alloy2.stop()

        # F3 outage drops + recovery (fast-retry config so the finite
        # retry budget exhausts within the fixture window).
        fast_cfg = node_test_config(f"http://127.0.0.1:{loki.port}/loki/api/v1/push", root, remote_url, fast=True)
        fast_cfg = inject_targets(fast_cfg, targets)
        loki.stop()
        with open(mine, "a") as f:
            for i in range(5):
                f.write(cri(datetime.now(timezone.utc), f"outage-line-{i}"))
        alloy3 = Alloy(fast_cfg, state, "node3", env)
        alloy3.start()
        time.sleep(10)
        drops = alloy3.metric("loki_write_dropped_entries_total")
        check(drops > 0, f"F3 retry exhaustion produces observable drops ({drops})")
        deadline = time.time() + 20
        central_drops = []
        while time.time() < deadline:
            central_drops = prom.query('max(loki_write_dropped_entries_total{collector_role="node",node="node-a"})')
            if central_drops and float(central_drops[0]["value"][1]) > 0:
                break
            time.sleep(1)
        check(bool(central_drops) and float(central_drops[0]["value"][1]) > 0,
              "F3 Loki drop counter reaches central Prometheus through node self-scrape")
        loki.start()
        # Recovery is proven by delivery after the sink returns: the
        # positions file had already advanced past the dropped batch (the
        # honest durability semantics), so new lines flow again.
        with open(mine, "a") as f:
            f.write(cri(datetime.now(timezone.utc), "recovered-line"))
        deadline = time.time() + 40
        lines = []
        while time.time() < deadline:
            lines = [e[2] for e in loki.query('{cluster="fixture-cluster-a"}')]
            if "recovered-line" in lines:
                break
            time.sleep(2)
        check("recovered-line" in lines, "F3 recovery delivers new lines after sink returns")
        check(lines.count("hello-fixture") == 1, "F3 no duplicates across outage")
        alloy3.stop()
    finally:
        for a in (alloy, alloy2, alloy3):
            if a is not None and a.proc and a.proc.poll() is None:
                a.stop()
        loki.stop()
        prom.stop()


# ---------------------------------------------------------------- F5
def fixtures_remote_write():
    print("F5 remote-write buffering and accepted restart gap")
    root = WORK / "rw"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    state = root / "state"
    state.mkdir()

    prom = Prometheus(free_port())
    prom.start()

    # A tiny synthetic scrape target served by python.
    target_port = free_port()
    counter = {"n": 0}
    outage = {"phase": "", "scrapes": 0}
    marker = secrets.token_hex(8)

    class THandler(urllib.request.BaseHTTPRequestHandler if False else __import__("http.server", fromlist=["BaseHTTPRequestHandler"]).BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            counter["n"] += 1
            body = (f"fixture_metric_total{{path=\"{counter['n']}\"}} {counter['n']}\n"
                    f"fixture_stale_source_total 1\n")
            if outage["phase"]:
                # This series never exists before the sink stops and the
                # source will be closed before Alloy is recreated.
                outage["scrapes"] += 1
                body += f'fixture_outage_only_total{{marker="{marker}",phase="{outage["phase"]}"}} 1\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

    srv = __import__("http.server", fromlist=["ThreadingHTTPServer"]).ThreadingHTTPServer(("127.0.0.1", target_port), THandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    cfg = strip_cluster_scrapes(render_config(RENDER_TENANT, "alloy-tenant-cluster"))
    cfg = cfg.replace('scrape_interval = "30s"',
                      'scrape_interval = "1s"\n  scrape_timeout = "900ms"')
    cfg = cfg.replace(
        'prometheus.remote_write "central" {',
        f'prometheus.scrape "fixture" {{\n  job_name = "fixture"\n  targets = [{{ "__address__" = "127.0.0.1:{target_port}" }}]\n  scrape_interval = "1s"\n  scrape_timeout = "1s"\n  forward_to = [prometheus.remote_write.central.receiver]\n}}\n\nprometheus.remote_write "central" {{', 1)
    cfg = cfg.replace('sys.env("TELEMETRY_REMOTE_WRITE_URL")',
                      json.dumps(f"http://127.0.0.1:{prom.port}/api/v1/write"))
    # Prometheus' loopback remote-write receiver fixture has no auth
    # middleware; production keeps the per-cluster basic auth config.
    cfg = sub_once(cfg, '    basic_auth {\n      username = sys.env("TELEMETRY_USERNAME")\n'
                   '      password = sys.env("TELEMETRY_PASSWORD")\n    }\n\n',
                   "", "Prometheus fixture auth block")
    alloy = Alloy(cfg, state, "rw", BASE_ENV)
    alloy.start()
    try:
        # Alloy can spend several seconds replaying the initial WAL before
        # the first scrape batch is forwarded; wait beyond that startup.
        time.sleep(12)
        res = prom.query('fixture_metric_total{cluster="fixture-cluster-a",environment="vps"}')
        unfiltered = prom.query("fixture_metric_total")
        labeled = any(x.get("metric", {}).get("cluster") == "fixture-cluster-a"
                      and x.get("metric", {}).get("environment") == "vps" for x in unfiltered)
        check(bool(res) or labeled,
              f"F5 remote-write series carry cluster/environment identity (unfiltered={unfiltered[:1]})")
        deadline = time.time() + 40
        self_up = []
        op_series = []
        while time.time() < deadline:
            self_up = prom.query('up{job="integrations/self",cluster="fixture-cluster-a",collector_role="cluster"}')
            op_series = prom.query('prometheus_remote_storage_samples_pending{job="integrations/self",collector_role="cluster"}')
            if self_up and op_series:
                break
            time.sleep(1)
        check(bool(self_up), "F5 cluster Alloy self-health arrives at central Prometheus")
        check(bool(op_series), "F5 operational scrape/queue series arrive through native remote-write")

        # First distinguish successful buffering without a collector restart.
        live_query = f'fixture_outage_only_total{{marker="{marker}",phase="live"}}'
        prom.stop()
        live_started = time.time()
        outage.update(phase="live", scrapes=0)
        deadline = time.time() + 20
        while time.time() < deadline and outage["scrapes"] < 3:
            time.sleep(0.25)
        check(outage["scrapes"] >= 3, "F5 running collector scraped outage-only series")
        outage["phase"] = ""
        live_finished = time.time()
        prom.start()
        deadline = time.time() + 40
        buffered = False
        while time.time() < deadline:
            rows = prom.query(live_query + "[15m]")
            buffered = any(live_started <= ts <= live_finished
                           for row in rows for ts, value in row.get("values", [])
                           if value == "1")
            if buffered:
                break
            time.sleep(1)
        check(buffered, "F5 outage-only samples reach Prometheus with original times while Alloy stays running")

        # Then recreate Alloy on the same storage directory. Historical
        # range-vector queries exclude neither old samples nor stale series.
        marker_query = f'fixture_outage_only_total{{marker="{marker}",phase="restart"}}'
        check(not prom.query(marker_query), "F5 outage-only marker absent before sink failure")
        prom.stop()
        outage_started = time.time()
        outage.update(phase="restart", scrapes=0)
        deadline = time.time() + 20
        while time.time() < deadline and outage["scrapes"] < 3:
            time.sleep(0.25)
        check(outage["scrapes"] >= 3, "F5 source served outage-only samples while sink was stopped")
        # Stop and close the source before process recreation. Fresh scrapes
        # and old samples already in the receiver cannot satisfy this probe.
        srv.shutdown()
        srv.server_close()
        source_stopped = time.time()
        # Abruptly kill Alloy to model a pod replacement while the same PVC
        # is reattached; graceful shutdown can block while the sink is down.
        alloy.proc.kill()
        alloy.proc.wait(timeout=10)
        wal_dump = subprocess.run([PROMTOOL, "tsdb", "dump", "--match", marker_query,
                                   str(state / "prometheus.remote_write.central")],
                                  text=True, capture_output=True, timeout=30)
        check(wal_dump.returncode == 0 and "fixture_outage_only_total" in wal_dump.stdout,
              "F5 outage-only samples survive in the retained WAL after the abrupt stop")
        alloy = Alloy(cfg, state, "rw-recreated", BASE_ENV)
        recreated_at = time.time()
        alloy.start()
        time.sleep(5)
        prom.start()
        deadline = time.time() + 30
        replayed = False
        while time.time() < deadline:
            recovered = prom.query(marker_query + "[15m]")
            if any(outage_started <= ts <= source_stopped
                   for row in recovered for ts, value in row.get("values", []) if value == "1"):
                replayed = True
                break
            time.sleep(2)
        check(not replayed, "F5 accepted Alloy 1.22.0 restart gap reproduced: retained outage samples absent from historical query after 30s")
        operational = prom.query('timestamp(prometheus_remote_storage_samples_pending{collector_role="cluster"})')
        check(any(float(row["value"][1]) >= recreated_at for row in operational),
              "F5 fresh post-restart queue-state samples reach central Prometheus despite the historical gap")
    finally:
        alloy.stop()
        srv.shutdown()
        srv.server_close()
        prom.stop()


# ---------------------------------------------------------------- F6
def fixtures_otlp():
    print("F6 OTLP trace/log forwarding/auth + demonstrate missing sender expiry")
    root = WORK / "otlp"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    state = root / "state"
    state.mkdir()

    posts = []

    class H(__import__("http.server", fromlist=["BaseHTTPRequestHandler"]).BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            self.rfile.read(n)
            posts.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    port = free_port()
    srv = __import__("http.server", fromlist=["ThreadingHTTPServer"]).ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    cfg = strip_cluster_scrapes(render_config(RENDER_OTLP, "alloy-tenant-cluster"))
    cfg = strip_events(cfg)
    cfg = strip_remote_write(cfg)
    recv_port = free_port()
    cfg = cfg.replace('grpc { endpoint = "0.0.0.0:4317" }', 'grpc { endpoint = "127.0.0.1:0" }')
    cfg = cfg.replace('http { endpoint = "0.0.0.0:4318" }', f'http {{ endpoint = "127.0.0.1:{recv_port}" }}')
    cfg = cfg.replace('sys.env("TELEMETRY_OTLP_ENDPOINT")', json.dumps(f"http://127.0.0.1:{port}"))

    fixture_auth_header = "Basic " + base64.b64encode(b"runtime-user:runtime-pass").decode()
    env = dict(BASE_ENV, TELEMETRY_OTLP_AUTH_HEADER=fixture_auth_header)
    alloy = Alloy(cfg, state, "otlp", env)
    alloy.start()

    def varint(n):
        out = b""
        while True:
            b7 = n & 0x7F
            n >>= 7
            out += bytes([b7 | (0x80 if n else 0)])
            if not n:
                return out

    def field(num, wire, payload):
        key = varint((num << 3) | wire)
        if wire == 2:
            return key + varint(len(payload)) + payload
        if wire == 1:
            return key + payload
        return key + varint(payload)

    def fixed64(n):
        return __import__("struct").pack("<Q", n)

    now_ns = int(time.time() * 1e9)

    def span(name, ts):
        s = (field(1, 2, b"\x01" * 16) + field(2, 2, b"\x02" * 8)
             + field(5, 2, name.encode()) + field(7, 1, fixed64(ts))
             + field(8, 1, fixed64(ts + 1_000_000)))
        return field(1, 2, field(2, 2, field(2, 2, s)))

    def log(ts):
        return field(1, 2, field(2, 2, field(2, 2, field(1, 1, fixed64(ts)))))

    def post(body, path):
        req = urllib.request.Request(f"http://127.0.0.1:{recv_port}{path}", data=body,
                                     headers={"Content-Type": "application/x-protobuf"})
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except urllib.error.HTTPError as e:
            check(False, f"otlp ingest {path} -> {e.code}")

    try:
        time.sleep(3)
        post(span("fresh-span", now_ns), "/v1/traces")
        time.sleep(3)
        check(any(p == "/v1/traces" for p, _ in posts), "F6 fresh span forwarded")
        check(all(h == fixture_auth_header for _, h in posts), "F6 per-source auth header on push")

        posts.clear()
        post(log(now_ns), "/v1/logs")
        time.sleep(3)
        check(any(p == "/v1/logs" for p, _ in posts), "F6 fresh log forwarded")

        posts.clear()
        post(log(now_ns - 10 * 60 * 10**9), "/v1/logs")
        time.sleep(4)
        check(any(p == "/v1/logs" for p, _ in posts),
              "F6 stale log timestamp is forwarded; receiver has no total-age gate")

    finally:
        alloy.stop()
        srv.shutdown()


def main():
    fixtures_node()
    fixtures_remote_write()
    fixtures_otlp()
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURES")
        return 1
    print("\nall runtime fixtures passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
