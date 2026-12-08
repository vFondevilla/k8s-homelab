#!/usr/bin/env python3
"""Runtime fixtures for the staged VFO-69 node log collector.

Runs the pinned Alloy executable against the pinned Loki executable using
the *rendered* staged config (only the discovery source, sink URL, path
prefix, and retry/poll timings are rewritten; every processing stage is the
shipped one). Numbered scenarios:

  F1 own-node filtering, stable labels, CRI timestamps
  F2 CRI partial-line reassembly
  F3 JSON line integrity
  F4 multiline folding (stack traces)
  F5 rotation (rename + new file) without duplicates
  F6 restart with persisted positions (no duplicates, gap lines delivered)
  F7 Loki outage: observable retry exhaustion and drops, recovery after
  F8 synthetic secret redaction (generic + source-aware)
  F9 namespace allowlist ownership exclusivity (canary mechanism)
  F10 control-plane static (mirror) pod CRI path: kubelet-published hex
      config.hash/config.mirror annotations select the directory UID;
      non-hex (legacy JSON) values and normal pods fall back to the API UID
  F11 trace/span structured metadata: canonical JSON trace_id/span_id are
      attached as structured metadata (line-filterable), the body is
      preserved, IDs never become stream labels, and non-JSON or key-less
      lines pass through undropped

Event singleton behavior is a render-level check (no API server here); see
check-render.py and MIGRATION.md gates.

Env: ALLOY_BINARY, LOKI_BINARY, RENDER_NODE, WORK.
"""
import json
import os
import re
import shutil
import signal
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ALLOY = os.environ["ALLOY_BINARY"]
LOKI = os.environ["LOKI_BINARY"]
RENDER_NODE = Path(os.environ["RENDER_NODE"])
WORK = Path(os.environ["WORK"])

FAILURES = []
T0 = datetime.now(timezone.utc).replace(microsecond=0)


def cri(ts: datetime, text: str, flag: str = "F", stream: str = "stdout") -> str:
    return f"{ts.strftime('%Y-%m-%dT%H:%M:%S')}.{ts.microsecond:06d}000Z {stream} {flag} {text}\n"


def ts_ns(ts: datetime) -> int:
    import calendar
    return calendar.timegm(ts.timetuple()) * 1_000_000_000 + ts.microsecond * 1000


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)
        print(f"  FAIL: {msg}")
    else:
        print(f"  ok: {msg}")


def http_json(url: str, timeout: float = 10.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"HTTP {exc.code} for {url}\n{exc.read().decode()[:500]}")


# --------------------------------------------------------------------------
# Loki harness
# --------------------------------------------------------------------------
class Loki:
    def __init__(self, port: int):
        self.port = port
        self.dir = WORK / f"loki-{port}"
        self.dir.mkdir(parents=True, exist_ok=True)
        cfg = f"""
auth_enabled: false
server:
  http_listen_port: {port}
  grpc_listen_port: {free_port()}
common:
  instance_addr: 127.0.0.1
  path_prefix: {self.dir}
  replication_factor: 1
  ring:
    kvstore:
      store: inmemory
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
      index:
        prefix: index_
        period: 24h
limits_config:
  reject_old_samples: false
  ingestion_rate_mb: 16
  ingestion_burst_size_mb: 32
compactor:
  working_directory: {self.dir}/compactor
  delete_request_store: filesystem
"""
        self.cfg = self.dir / "loki.yaml"
        self.cfg.write_text(cfg)
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            [LOKI, f"-config.file={self.cfg}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/ready", timeout=2) as r:
                    if r.read().decode().strip() == "ready":
                        return
            except Exception:
                time.sleep(0.5)
        raise SystemExit("loki did not become ready")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(timeout=30)

    def query(self, selector: str, minutes: int = 30):
        end = time.time() + 60
        start = end - minutes * 60
        q = urllib.parse.quote(selector)
        data = http_json(
            f"http://127.0.0.1:{self.port}/loki/api/v1/query_range"
            f"?query={q}&start={int(start)}&end={int(end)}&limit=5000&direction=forward"
        )
        entries = []
        for stream in data["data"]["result"]:
            for ts, line in stream["values"]:
                entries.append((stream["stream"], int(ts), line))
        return entries

    def series(self, selector: str, minutes: int = 30):
        """Index-label sets via the series API (structured metadata absent)."""
        end = time.time() + 60
        start = end - minutes * 60
        q = urllib.parse.quote(selector)
        data = http_json(
            f"http://127.0.0.1:{self.port}/loki/api/v1/series"
            f"?match%5B%5D={q}&start={int(start)}&end={int(end)}"
        )
        return data["data"]

    def wait_for(self, selector: str, count: int, timeout: float = 60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            entries = self.query(selector)
            if len(entries) >= count:
                return entries
            time.sleep(1)
        return self.query(selector)


# --------------------------------------------------------------------------
# Alloy harness
# --------------------------------------------------------------------------
class Alloy:
    def __init__(self, config: str, storage: Path, name: str, env: dict):
        self.name = name
        self.storage = storage
        storage.mkdir(parents=True, exist_ok=True)
        self.cfgpath = storage / "config.alloy"
        self.cfgpath.write_text(config)
        self.port = free_port()
        self.env = {**os.environ, **env}
        self.proc = None

    def start(self):
        log = (self.storage / "alloy.log").open("ab")
        self.proc = subprocess.Popen(
            [ALLOY, "run", str(self.cfgpath),
             f"--storage.path={self.storage}",
             f"--server.http.listen-addr=127.0.0.1:{self.port}",
             "--stability.level=generally-available"],
            stdout=log, stderr=log, env=self.env,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/metrics", timeout=2).read()
                return
            except Exception:
                time.sleep(0.3)
        tail = (self.storage / "alloy.log").read_text(errors="replace")[-2000:]
        raise SystemExit(f"alloy {self.name} http did not come up:\n{tail}")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(timeout=30)

    def metric(self, name: str) -> float:
        body = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/metrics", timeout=5).read().decode()
        total = 0.0
        for line in body.splitlines():
            if line.startswith(name + "{") or line.startswith(name + " "):
                total += float(line.rsplit(" ", 1)[1])
        return total


# --------------------------------------------------------------------------
# Config transformation (test-only rewrites; every stage is the shipped one)
# --------------------------------------------------------------------------
def load_node_config() -> str:
    for d in yaml.safe_load_all(RENDER_NODE.read_text()):
        if d and d["kind"] == "ConfigMap" and d["metadata"]["name"] == "alloy-logs":
            return d["data"]["config.alloy"]
    raise SystemExit("alloy-logs ConfigMap not found in rendered node config")


def sub_once(text: str, old: str, new: str, label: str) -> str:
    if text.count(old) != 1:
        raise SystemExit(f"config drift: expected exactly one occurrence of {label!r}")
    return text.replace(old, new)


def make_test_config(root: Path, loki_url: str, fast_retry: bool = False) -> str:
    cfg = load_node_config()
    cfg = sub_once(cfg, 'discovery.kubernetes "pods" {\n  role = "pod"\n}\n',
                   "", "discovery.kubernetes block")
    cfg = sub_once(cfg, "targets = discovery.kubernetes.pods.targets",
                   "targets = __STATIC_TARGETS__", "discovery targets")
    cfg = sub_once(cfg, '"/var/log/pods/', f'"{root}/var/log/pods/', "path prefix")
    cfg = sub_once(cfg, "http://loki.loki.svc.cluster.local:3100/loki/api/v1/push",
                   loki_url, "loki url")
    cfg = sub_once(cfg, 'sync_period = "15s"', 'sync_period = "2s"', "file_match sync")
    cfg = sub_once(cfg, 'max_wait_time = "2s"', 'max_wait_time = "1s"', "multiline wait")
    if fast_retry:
        cfg = sub_once(cfg, "max_backoff_retries = 10", "max_backoff_retries = 2", "retries")
        cfg = sub_once(cfg, 'min_backoff_period  = "500ms"', 'min_backoff_period  = "100ms"', "min backoff")
        cfg = sub_once(cfg, 'max_backoff_period  = "5m"', 'max_backoff_period  = "300ms"', "max backoff")
    return cfg


def inject_targets(cfg: str, targets: list) -> str:
    def hcl(t: dict) -> str:
        items = ", ".join(f'"{k}" = {json.dumps(str(v))}' for k, v in t.items())
        return "{ " + items + " }"

    rendered = "[\n" + "".join("    " + hcl(t) + ",\n" for t in targets) + "  ]"
    return sub_once(cfg, "__STATIC_TARGETS__", rendered, "static targets placeholder")


def target(ns: str, pod: str, uid: str, container: str, node: str, app: str | None = None) -> dict:
    t = {
        "__meta_kubernetes_namespace": ns,
        "__meta_kubernetes_pod_name": pod,
        "__meta_kubernetes_pod_uid": uid,
        "__meta_kubernetes_pod_container_name": container,
        "__meta_kubernetes_pod_node_name": node,
    }
    if app:
        t["__meta_kubernetes_pod_label_app"] = app
    return t


def pod_file(root: Path, node: str, ns: str, pod: str, uid: str, container: str) -> Path:
    p = root / "var/log/pods" / f"{ns}_{pod}_{uid}" / container
    p.mkdir(parents=True, exist_ok=True)
    return p / "0.log"


def write_lines(path: Path, lines: list) -> None:
    with path.open("a") as fh:
        fh.writelines(lines)



def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    # Single shared mount root: both nodes' CRI files live under the
    # same path layout, so the NODE_NAME keep rule is the only thing that
    # prevents cross-node collection.
    root = WORK / "host-root"

    loki = Loki(free_port())
    loki.start()
    loki_url = f"http://127.0.0.1:{loki.port}/loki/api/v1/push"

    # ---------------- fixtures ----------------
    # F1: 50 numbered lines on node-a, 20 on node-b (must never be collected
    # by the node-a Alloy).
    f1 = pod_file(root, "node-a", "app-a", "web-1", "uid-a1", "main")
    write_lines(f1, [cri(T0 + timedelta(milliseconds=i), f"line-{i:04d}") for i in range(50)])
    f1b = pod_file(root, "node-b", "app-b", "web-2", "uid-b1", "main")
    write_lines(f1b, [cri(T0 + timedelta(milliseconds=i), f"other-node-{i:02d}") for i in range(20)])

    # F2: CRI partial lines reassembled into one entry.
    f2 = pod_file(root, "node-a", "app-a", "partial-1", "uid-a2", "main")
    write_lines(f2, [
        cri(T0 + timedelta(seconds=1), "partial-A", "P"),
        cri(T0 + timedelta(seconds=1), "partial-B", "P"),
        cri(T0 + timedelta(seconds=1), "partial-C", "F"),
    ])

    # F3: JSON lines pass through intact.
    f3 = pod_file(root, "node-a", "app-a", "jsonlog-1", "uid-a3", "main")
    write_lines(f3, [cri(T0 + timedelta(seconds=2),
                         json.dumps({"level": "info", "msg": f"json-ok-{i}", "n": i}))
                     for i in range(3)])

    # F4: multiline stack trace folds into one entry.
    f4 = pod_file(root, "node-a", "app-a", "java-1", "uid-a4", "main")
    write_lines(f4, [
        cri(T0 + timedelta(seconds=3), 'Exception in thread "main" java.lang.RuntimeException: boom'),
        cri(T0 + timedelta(seconds=3), "    at com.example.Foo.bar(Foo.java:1)"),
        cri(T0 + timedelta(seconds=3), "    at com.example.Main.main(Main.java:2)"),
    ])

    # F8: generated fixture secrets (never real credentials or committed tokens).
    fake_key = "sk-" + secrets.token_urlsafe(24)
    fake_llm_key = "sk-" + secrets.token_urlsafe(24)
    fake_bearer = secrets.token_urlsafe(24)
    f8 = pod_file(root, "node-a", "app-a", "secrettest-1", "uid-a5", "main")
    write_lines(f8, [
        cri(T0 + timedelta(seconds=4), "login attempt password=hunter2syntheticvalue"),
        cri(T0 + timedelta(seconds=4), "Authorization: Bearer " + fake_bearer),
        cri(T0 + timedelta(seconds=4), "using key " + fake_key),
    ])
    f8b = pod_file(root, "node-a", "app-a", "litellm-1", "uid-a6", "litellm")
    write_lines(f8b, [
        cri(T0 + timedelta(seconds=4), json.dumps({"api_key": fake_llm_key, "model": "x"})),
        cri(T0 + timedelta(seconds=5), '{"password":"a","trace_id":"trace-123"}'),
        cri(T0 + timedelta(seconds=6), json.dumps({"authorization":"Bearer x", "password":"x, \"y\"", "token":"z", "message":"ordinary", "trace_id":"trace-123"})),
        cri(T0 + timedelta(seconds=7), "password='b' token=c Authorization: Bearer d"),
    ])

    release_pod = target("app-a", "partial-1", "uid-a2", "main", "node-a")
    release_pod["__meta_kubernetes_pod_label_app_kubernetes_io_instance"] = "web-release"
    targets = [
        target("app-a", "web-1", "uid-a1", "main", "node-a", app="web"),
        target("app-b", "web-2", "uid-b1", "main", "node-b", app="web"),
        release_pod,
        target("app-a", "jsonlog-1", "uid-a3", "main", "node-a"),
        target("app-a", "java-1", "uid-a4", "main", "node-a"),
        target("app-a", "secrettest-1", "uid-a5", "main", "node-a"),
        target("app-a", "litellm-1", "uid-a6", "litellm", "node-a"),
    ]

    cfg = inject_targets(make_test_config(root, loki_url), targets)
    env = {"NODE_NAME": "node-a", "ALLOY_LOGS_NAMESPACE_KEEP": ".*",
           "ALLOY_COLLECTOR_ID": "alloy-logs"}

    # ---------------- run 1: F1-F6, F8 ----------------
    print("run 1: F1-F6, F8")
    alloy = Alloy(cfg, WORK / "storage-r1", "r1", env)
    alloy.start()

    entries = loki.wait_for('{cluster="management", pod="web-1"}', 50)
    print("F1 own-node filtering, labels, timestamps")
    check(len(entries) == 50, f"F1: expected 50 entries, got {len(entries)}")
    labels = entries[0][0] if entries else {}
    check(labels.get("namespace") == "app-a" and labels.get("pod") == "web-1"
          and labels.get("container") == "main" and labels.get("node") == "node-a"
          and labels.get("app") == "web" and labels.get("cluster") == "management"
          and labels.get("collector") == "alloy-logs",
          f"F1: stable label set {labels}")
    check("filename" not in labels, "F1: filename label dropped")
    historical = loki.query('{job="loki.source.kubernetes.pods", instance="app-a/web-1:main"}')
    check(len(historical) == 50, "F1: legacy job and generated instance select all 50 lines")
    ts_ok = all(e[1] == ts_ns(T0 + timedelta(milliseconds=i)) for i, e in enumerate(sorted(entries, key=lambda e: e[1])))
    check(ts_ok, "F1: entry timestamps equal CRI timestamps (not collection time)")
    foreign = loki.query('{cluster="management", node="node-b"}')
    check(len(foreign) == 0, f"F1: own-node filter leaked {len(foreign)} foreign-node entries")

    print("F2 CRI partial-line reassembly")
    part = loki.wait_for('{cluster="management", pod="partial-1"}', 1)
    check(len(part) == 1 and part[0][0].get("instance") == "web-release",
          "F2: release instance takes precedence over the generated instance")
    check(len(part) == 1 and part[0][2] == "partial-Apartial-Bpartial-C",
          f"F2: partial reassembly: {part}")

    print("F3 JSON integrity")
    js = loki.wait_for('{cluster="management", pod="jsonlog-1"}', 3)
    check(len(js) == 3 and all(json.loads(e[2]).get("msg", "").startswith("json-ok-") for e in js),
          "F3: JSON lines intact")

    print("F4 multiline folding")
    java = loki.wait_for('{cluster="management", pod="java-1"}', 1, timeout=30)
    merged = [e for e in java if "Exception in thread" in e[2]]
    check(len(merged) == 1 and "at com.example.Foo.bar" in merged[0][2]
          and "at com.example.Main.main" in merged[0][2],
          f"F4: stack trace folded into one entry ({len(java)} entries)")

    print("F5 rotation")
    write_lines(f1, [cri(T0 + timedelta(seconds=10), f"rot-pre-{i:02d}") for i in range(10)])
    loki.wait_for('{cluster="management", pod="web-1"}', 60)
    rotated = f1.with_name("0.log.1")
    f1.rename(rotated)
    write_lines(f1, [cri(T0 + timedelta(seconds=11), f"rot-post-{i:02d}") for i in range(10)])
    deadline = time.time() + 60
    while time.time() < deadline:
        got = {e[2] for e in loki.query('{cluster="management", pod="web-1"}')}
        if all(sum(l.startswith(p) for l in got) == 10 for p in ["rot-pre-", "rot-post-"]):
            break
        time.sleep(1)
    got = [e[2] for e in loki.query('{cluster="management", pod="web-1"}')]
    pres = [l for l in got if l.startswith("rot-pre-")]
    posts = [l for l in got if l.startswith("rot-post-")]
    check(len(pres) == 10 and len(posts) == 10,
          f"F5: rotation delivered pre={len(pres)} post={len(posts)} (want 10/10, no dupes)")

    print("F6 restart with persisted positions")
    write_lines(f1, [cri(T0 + timedelta(seconds=12), f"restart-{i:02d}") for i in range(5)])
    loki.wait_for('{cluster="management", pod="web-1"}', 75)
    alloy.stop()
    write_lines(f1, [cri(T0 + timedelta(seconds=13), f"gap-{i:02d}") for i in range(5)])
    alloy.start()
    got = [e[2] for e in loki.wait_for('{cluster="management", pod="web-1"}', 80, timeout=60)]
    gaps = [l for l in got if l.startswith("gap-")]
    dupes = [l for l in got if l.startswith("rot-pre-00")]
    check(len(gaps) == 5, f"F6: gap lines delivered exactly once after restart ({len(gaps)})")
    check(len(dupes) == 1, f"F6: no duplicate re-read of already-delivered lines ({len(dupes)})")

    print("F8 secret redaction")
    sec = loki.wait_for('{cluster="management", pod="secrettest-1"}', 3)
    lit = loki.wait_for('{cluster="management", pod="litellm-1"}', 4)
    allsec = " ".join(e[2] for e in sec + lit)
    for raw in ("hunter2syntheticvalue", fake_bearer, fake_key, fake_llm_key, "Bearer x", "Bearer d", "password=\'b\'", "token=c"):
        check(raw not in allsec, "F8: fixture credential absent from Loki")
    check("[REDACTED]" in allsec, "F8: redaction marker present")
    json_entries = [e[2] for e in lit if e[2].startswith("{")]
    for line in json_entries:
        try:
            parsed = json.loads(line)
            if "password" in parsed:
                check(parsed["password"] == "[REDACTED]", "F8: short quoted JSON secret redacted")
                check(parsed.get("trace_id") == "trace-123", "F8: trace id preserved")
            if "authorization" in parsed:
                check(parsed["authorization"] == "[REDACTED]", "F8: short bearer token redacted")
                check(parsed["token"] == "[REDACTED]", "F8: one-character token redacted")
                check(parsed["message"] == "ordinary", "F8: ordinary text retained")
            if "api_key" in parsed:
                check(parsed["api_key"] == "[REDACTED]", "F8: quoted api_key redacted")
        except json.JSONDecodeError as exc:
            check(False, f"F8: redaction preserves valid JSON ({exc})")
    alloy.stop()

    # ---------------- run 2: F7 outage/drops ----------------
    print("run 2: F7 outage, retry exhaustion, recovery")
    f7 = pod_file(root, "node-a", "app-a", "outage-1", "uid-a7", "main")
    write_lines(f7, [cri(T0 + timedelta(seconds=20), f"outage-pre-{i:02d}") for i in range(5)])
    targets7 = targets + [target("app-a", "outage-1", "uid-a7", "main", "node-a")]
    cfg7 = inject_targets(make_test_config(root, loki_url, fast_retry=True), targets7)
    alloy7 = Alloy(cfg7, WORK / "storage-r2", "r2", env)
    alloy7.start()
    loki.wait_for('{cluster="management", pod="outage-1"}', 5)
    loki.stop()
    write_lines(f7, [cri(T0 + timedelta(seconds=21), f"outage-mid-{i:02d}") for i in range(30)])
    time.sleep(10)  # retry budget (2 retries, <=300ms backoff) is exhausted
    loki.start()
    write_lines(f7, [cri(T0 + timedelta(seconds=22), f"outage-post-{i:02d}") for i in range(5)])
    got7 = [e[2] for e in loki.wait_for('{cluster="management", pod="outage-1"}', 10, timeout=60)]
    time.sleep(3)
    got7 = [e[2] for e in loki.query('{cluster="management", pod="outage-1"}')]
    dropped = alloy7.metric("loki_write_dropped_entries_total")
    mids = [l for l in got7 if l.startswith("outage-mid-")]
    posts = [l for l in got7 if l.startswith("outage-post-")]
    check(dropped > 0, f"F7: drops are observable via loki_write_dropped_entries_total ({dropped})")
    check(len(mids) < 30, f"F7: outage-window lines are not all delivered (got {len(mids)}/30) — documented gap")
    check(len(posts) >= 1, f"F7: collection recovers after Loki returns ({len(posts)}/5 received)")
    alloy7.stop()

    # ---------------- run 3: F9 allowlist exclusivity ----------------
    print("run 3: F9 namespace allowlist ownership exclusivity")
    fc = pod_file(root, "node-a", "canary", "svc-0", "uid-c1", "app")
    write_lines(fc, [cri(T0 + timedelta(seconds=30), f"canary-{i:02d}") for i in range(3)])
    fo = pod_file(root, "node-a", "other", "svc-0", "uid-o1", "app")
    write_lines(fo, [cri(T0 + timedelta(seconds=30), f"other-{i:02d}") for i in range(3)])
    targets9 = [target("canary", "svc-0", "uid-c1", "app", "node-a"),
                target("other", "svc-0", "uid-o1", "app", "node-a")]
    cfg9 = inject_targets(make_test_config(root, loki_url), targets9)
    alloy9 = Alloy(cfg9, WORK / "storage-r3", "r3",
                   {"NODE_NAME": "node-a", "ALLOY_LOGS_NAMESPACE_KEEP": "^canary$"})
    alloy9.start()
    can = loki.wait_for('{cluster="management", namespace="canary"}', 3, timeout=45)
    check(len(can) == 3, f"F9: allowlisted namespace collected ({len(can)}/3)")
    time.sleep(5)
    oth = loki.query('{cluster="management", namespace="other"}')
    check(len(oth) == 0, f"F9: non-allowlisted namespace not collected ({len(oth)} entries) — exclusivity mechanism")
    alloy9.stop()

    # ---------------- run 4: F10 static-pod path, F11 trace metadata -------
    # Promotion shape: NODE_NAME of a control-plane node and the promoted
    # allowlist value (all namespaces).
    print("run 4: F10 static-pod CRI path, F11 trace/span structured metadata")
    static_hash = "0123456789abcdef0123456789abcdef"
    mirror_hex = "fedcba9876543210fedcba9876543210"
    legacy_mirror_json = '{"path":"/etc/kubernetes/manifests/etcd.yaml","kind":"ETCD"}'

    # A mirror pod whose API UID drifted from the kubelet-local UID: the CRI
    # directory is named with the config.hash value, not the API UID. Only
    # the annotation-driven path rule finds it.
    f10a = pod_file(root, "cp2", "kube-system", "kube-apiserver-cp2", static_hash, "kube-apiserver")
    write_lines(f10a, [cri(T0 + timedelta(seconds=40), f"static-hash-{i:02d}") for i in range(3)])
    t10a = target("kube-system", "kube-apiserver-cp2", "api-uid-drift", "kube-apiserver", "cp2")
    t10a["__meta_kubernetes_pod_annotation_kubernetes_io_config_hash"] = static_hash

    # config.mirror carrying a hex kubelet UID selects the directory even
    # without config.hash.
    f10b = pod_file(root, "cp2", "kube-system", "etcd-cp2", mirror_hex, "etcd")
    write_lines(f10b, [cri(T0 + timedelta(seconds=40), f"static-mirror-{i:02d}") for i in range(3)])
    t10b = target("kube-system", "etcd-cp2", "api-uid-2", "etcd", "cp2")
    t10b["__meta_kubernetes_pod_annotation_kubernetes_io_config_mirror"] = mirror_hex

    # Legacy JSON mirror blob is not hexadecimal: rejected, falls back to the
    # plain API UID directory.
    f10c = pod_file(root, "cp2", "kube-system", "scheduler-cp2", "api-uid-3", "kube-scheduler")
    write_lines(f10c, [cri(T0 + timedelta(seconds=40), f"static-fallback-{i:02d}") for i in range(3)])
    t10c = target("kube-system", "scheduler-cp2", "api-uid-3", "kube-scheduler", "cp2")
    t10c["__meta_kubernetes_pod_annotation_kubernetes_io_config_mirror"] = legacy_mirror_json

    # F11: JSON with canonical IDs, JSON without them, and a non-JSON line.
    trace_id = "11112222333344445555666677778888"
    span_id = "9999888877776666"
    f11a = pod_file(root, "cp2", "app-t", "traced-1", "uid-t1", "main")
    write_lines(f11a, [
        cri(T0 + timedelta(seconds=41),
            json.dumps({"level": "info", "msg": "handled", "trace_id": trace_id, "span_id": span_id})),
    ])
    f11b = pod_file(root, "cp2", "app-t", "plain-1", "uid-t2", "main")
    write_lines(f11b, [
        cri(T0 + timedelta(seconds=41), json.dumps({"level": "info", "msg": "no-ids-here"})),
        cri(T0 + timedelta(seconds=41), "not json at all {"),
    ])

    targets10 = [t10a, t10b, t10c,
                 target("app-t", "traced-1", "uid-t1", "main", "cp2"),
                 target("app-t", "plain-1", "uid-t2", "main", "cp2")]
    cfg10 = inject_targets(make_test_config(root, loki_url), targets10)
    alloy10 = Alloy(cfg10, WORK / "storage-r4", "r4",
                    {"NODE_NAME": "cp2", "ALLOY_LOGS_NAMESPACE_KEEP": ".*",
                     "ALLOY_COLLECTOR_ID": "alloy-logs-canary"})
    alloy10.start()

    print("F10 static-pod CRI path selection")
    got10a = loki.wait_for('{cluster="management", pod="kube-apiserver-cp2"}', 3, timeout=60)
    check(len(got10a) == 3 and all(e[2].startswith("static-hash-") for e in got10a),
          f"F10: config.hash hex annotation selected the drifted-UID directory ({len(got10a)}/3)")
    got10b = loki.wait_for('{cluster="management", pod="etcd-cp2"}', 3, timeout=30)
    check(len(got10b) == 3 and all(e[2].startswith("static-mirror-") for e in got10b),
          f"F10: hex config.mirror annotation selected the directory ({len(got10b)}/3)")
    got10c = loki.wait_for('{cluster="management", pod="scheduler-cp2"}', 3, timeout=30)
    check(len(got10c) == 3 and all(e[2].startswith("static-fallback-") for e in got10c),
          f"F10: non-hex legacy mirror JSON fell back to the API UID ({len(got10c)}/3)")

    print("F11 trace/span structured metadata")
    traced = loki.wait_for('{cluster="management", pod="traced-1"}', 1, timeout=30)
    check(len(traced) == 1, f"F11: traced line delivered ({len(traced)})")
    if traced:
        check(json.loads(traced[0][2]).get("trace_id") == trace_id,
              "F11: original JSON body preserved untouched")
    # Loki 3.x merges structured metadata into the query response's stream
    # map, so label exclusion is proven at the index instead: a stream
    # selector on the IDs must match nothing, the series API must not list
    # them, and only the line filters may resolve them.
    sel = loki.query(f'{{cluster="management", pod="traced-1", trace_id="{trace_id}"}}')
    check(len(sel) == 0, f"F11: trace_id is not an index label (selector matched {len(sel)})")
    series = loki.series('{cluster="management", pod="traced-1"}')
    series_keys = {k for s in series for k in s}
    check("trace_id" not in series_keys and "span_id" not in series_keys,
          f"F11: IDs absent from index labels {sorted(series_keys)}")
    by_meta = loki.query(f'{{cluster="management", pod="traced-1"}} | trace_id = "{trace_id}"')
    check(len(by_meta) == 1, "F11: trace_id is queryable as structured metadata")
    by_span = loki.query(f'{{cluster="management", pod="traced-1"}} | span_id = "{span_id}"')
    check(len(by_span) == 1, "F11: span_id is queryable as structured metadata")
    plain = loki.wait_for('{cluster="management", pod="plain-1"}', 2, timeout=30)
    check(len(plain) == 2, f"F11: key-less JSON and non-JSON lines pass through undropped ({len(plain)}/2)")
    no_meta = loki.query(f'{{cluster="management", pod="plain-1"}} | trace_id != ""')
    check(len(no_meta) == 0, f"F11: no empty/absent trace_id metadata invented ({len(no_meta)})")
    alloy10.stop()

    loki.stop()

    if FAILURES:
        print(f"\n{len(FAILURES)} runtime failures")
        return 1
    print("\nrun-runtime: all runtime fixtures passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
