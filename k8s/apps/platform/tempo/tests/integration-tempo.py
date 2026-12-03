"""Disposable Tempo+Garage integration checks for VFO-67.

Requires GARAGE_BINARY (pinned v2.6.0), TEMPO_BINARY (pinned 2.9.0), and
RENDERED_MANIFEST from the complete Kustomize/Helm render.
Binds only loopback on random ports, uses only temporary directories and
throwaway credentials, and never touches lab endpoints or storage.

The Tempo config under test is read from the rendered `tempo` ConfigMap's
`tempo.yaml`; local endpoints/paths and explicitly documented block timing are adapted to the fixture. S3 credentials are injected through the same
`-config.expand-env=true` mechanism as production.

What this proves on the pinned binaries: OTLP ingest, trace-by-ID and TraceQL
search, graceful-restart durability (flush to Garage), SIGKILL WAL replay,
Garage outage/recovery behavior, observable oversized-trace rejection against
the configured max_bytes_per_trace, and compactor-driven block deletion with a
shortened retention window. It does NOT prove the 168h window itself, CSI
behavior, or live cluster wiring.
"""

import hashlib
import hmac
import json
import os
import pathlib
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
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[5]
GARAGE_BINARY = os.environ["GARAGE_BINARY"]
TEMPO_BINARY = os.environ["TEMPO_BINARY"]
RENDERED_MANIFEST = pathlib.Path(os.environ["RENDERED_MANIFEST"])

# Fail fast if callers accidentally supply a different build than the pins.
garage_version = subprocess.check_output([GARAGE_BINARY, "--version"], text=True).strip()
tempo_version = subprocess.check_output([TEMPO_BINARY, "-version"], stderr=subprocess.STDOUT, text=True).splitlines()[0]
if not garage_version.startswith("garage v2.6.0") or "version 2.9.0" not in tempo_version:
    sys.exit(f"expected Garage 2.6.0 and Tempo 2.9.0; got {garage_version!r}, {tempo_version!r}")

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required for this harness")


def log(msg):
    print(f"[tempo-integration] {msg}", flush=True)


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


def sigv4_headers(method, url, region, access_key, secret_key, query_params=(), payload=b""):
    """Minimal SigV4 signer for path-style requests (same approach as VFO-64)."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc
    payload_hash = hashlib.sha256(payload).hexdigest()
    t = datetime.now(timezone.utc)
    amz_date = t.strftime("%Y%m%dT%H%M%SZ")
    datestamp = t.strftime("%Y%m%d")
    qs = urllib.parse.urlencode(sorted(query_params))
    canonical = f"{method}\n{parsed.path}\n{qs}\nhost:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n\nhost;x-amz-content-sha256;x-amz-date\n{payload_hash}"
    scope = f"{datestamp}/{region}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + secret_key).encode()
    for part in (datestamp, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature={signature}",
    }


def s3_list(endpoint, bucket, region, access_key, secret_key):
    url = f"{endpoint}/{bucket}"
    headers = sigv4_headers("GET", url, region, access_key, secret_key, [("list-type", "2")])
    status, body = http(url + "?list-type=2", headers=headers)
    if status != 200:
        raise RuntimeError(f"list {bucket} returned {status}")
    return [seg.split("</Key>")[0] for seg in body.decode().split("<Key>")[1:]]


class Garage:
    def __init__(self, base):
        self.base = base
        self.rpc, self.s3, self.web, self.admin = (free_port() for _ in range(4))
        self.s3_url = f"http://127.0.0.1:{self.s3}"
        self.admin_url = f"http://127.0.0.1:{self.admin}"
        self.region = "us-east-1"
        self.token = secrets.token_hex(32)
        cfg = f'''metadata_dir = "{base}/meta"
data_dir = "{base}/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:{self.rpc}"
rpc_public_addr = "127.0.0.1:{self.rpc}"
rpc_secret = "{secrets.token_hex(32)}"
[s3_api]
api_bind_addr = "127.0.0.1:{self.s3}"
s3_region = "{self.region}"
root_domain = ".s3.localhost"
[s3_web]
bind_addr = "127.0.0.1:{self.web}"
root_domain = ".web.localhost"
[admin]
api_bind_addr = "127.0.0.1:{self.admin}"
admin_token = "{self.token}"
'''
        self.config_path = base / "garage.toml"
        self.config_path.write_text(cfg)
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            [GARAGE_BINARY, "-c", str(self.config_path), "server", "--single-node"],
            stdout=(self.base / "garage.log").open("w"),
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 40
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("garage exited: " + (self.base / "garage.log").read_text()[-2000:])
            try:
                if http(self.admin_url + "/health")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.5)
        raise RuntimeError("garage health timeout")

    def stop(self, timeout=15):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def admin_call(self, op, body=None, params=None):
        url = f"{self.admin_url}/v2/{op}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, raw = http(url, "POST" if body is not None else "GET", headers, payload)
        if status == 404:
            return {}
        if not 200 <= status < 300:
            raise RuntimeError(f"admin {op} -> {status}")
        return json.loads(raw) if raw else {}

    def create_key(self, name):
        out = subprocess.check_output(
            [GARAGE_BINARY, "-c", str(self.config_path), "key", "create", name],
            text=True, stderr=subprocess.DEVNULL,
        )
        pairs = {}
        for line in out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                pairs[k.strip().lower()] = v.strip()
        ak = pairs.get("key id") or pairs.get("access key id")
        sk = pairs.get("secret key") or pairs.get("secret access key")
        if not ak or not sk:
            raise RuntimeError("unrecognized key-create output; credentials suppressed")
        return ak, sk

    def create_bucket(self, alias, key_id):
        info = self.admin_call("GetBucketInfo", params={"globalAlias": alias})
        if not info or info.get("id") is None:
            info = self.admin_call("CreateBucket", {"globalAlias": alias})
        bucket_id = info["id"]
        self.admin_call("AllowBucketKey", {
            "bucketId": bucket_id,
            "accessKeyId": key_id,
            "permissions": {"read": True, "write": True, "owner": False},
        })
        return bucket_id


class Tempo:
    def __init__(self, base, garage, bucket, key, ports_tag):
        self.base = base
        docs = [d for d in yaml.safe_load_all(RENDERED_MANIFEST.read_text()) if d]
        cm = next(d for d in docs if d.get("kind") == "ConfigMap" and d.get("metadata", {}).get("name") == "tempo")
        cfg = yaml.safe_load(cm["data"]["tempo.yaml"])
        self.http_port = free_port()
        self.grpc_port = free_port()
        self.memberlist_port = free_port()
        self.internal_port = free_port()
        self.otlp_grpc = free_port()
        self.otlp_http = free_port()
        self.wal = base / f"wal-{ports_tag}"
        self.wal.mkdir()
        cfg["server"]["http_listen_address"] = "127.0.0.1"
        cfg["server"]["http_listen_port"] = self.http_port
        cfg["server"]["grpc_listen_address"] = "127.0.0.1"
        cfg["server"]["grpc_listen_port"] = self.grpc_port
        cfg["distributor"]["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"] = f"127.0.0.1:{self.otlp_grpc}"
        cfg["distributor"]["receivers"]["otlp"]["protocols"]["http"]["endpoint"] = f"127.0.0.1:{self.otlp_http}"
        cfg["querier"]["frontend_worker"] = {"frontend_address": f"127.0.0.1:{self.grpc_port}"}
        cfg["storage"]["trace"]["s3"].update({
            "endpoint": f"127.0.0.1:{garage.s3}",
            "bucket": bucket,
        })
        cfg["storage"]["trace"]["wal"]["path"] = str(self.wal)
        # Accelerate only local fixture timing so blocks reach Garage quickly.
        cfg["ingester"]["trace_idle_period"] = "1s"
        cfg["ingester"]["flush_check_period"] = "2s"
        cfg["ingester"]["max_block_duration"] = "5s"
        cfg["memberlist"]["bind_addr"] = ["127.0.0.1"]
        cfg["memberlist"]["bind_port"] = self.memberlist_port
        cfg["internal_server"] = {"http_listen_address": "127.0.0.1", "http_listen_port": self.internal_port}
        # The chart always mounts /conf/overrides.yaml; this build fails to
        # start when per_tenant_override_config points at a missing file, so
        # reproduce the chart-managed empty file for the fixture.
        overrides_path = base / f"overrides-{ports_tag}.yaml"
        overrides_path.write_text("overrides: {}\n")
        cfg["overrides"]["per_tenant_override_config"] = str(overrides_path)
        # Prove every fixture TCP listener is confined to loopback.
        addresses = [
            cfg["server"]["http_listen_address"],
            cfg["server"]["grpc_listen_address"],
            cfg["distributor"]["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"].rsplit(":", 1)[0],
            cfg["distributor"]["receivers"]["otlp"]["protocols"]["http"]["endpoint"].rsplit(":", 1)[0],
            cfg["internal_server"]["http_listen_address"],
            *cfg["memberlist"]["bind_addr"],
            cfg["querier"]["frontend_worker"]["frontend_address"].rsplit(":", 1)[0],
        ]
        if any(addr not in ("127.0.0.1", "localhost") for addr in addresses):
            raise RuntimeError(f"fixture has a non-loopback listener: {addresses}")
        self.cfg = cfg
        self.key = key
        self.proc = None
        self.name = ports_tag

    def write_config(self, path):
        path.write_text(yaml.safe_dump(self.cfg))

    def start(self, log_name):
        cfg_path = self.base / f"tempo-{self.name}.yaml"
        self.write_config(cfg_path)
        env = dict(os.environ)
        env["TEMPO_S3_ACCESS_KEY_ID"] = self.key[0]
        env["TEMPO_S3_SECRET_ACCESS_KEY"] = self.key[1]
        self.proc = subprocess.Popen(
            [TEMPO_BINARY, "-config.file", str(cfg_path), "-config.expand-env=true"],
            stdout=(self.base / log_name).open("w"), stderr=subprocess.STDOUT, env=env,
        )
        deadline = time.time() + 120
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"tempo {self.name} exited: " + (self.base / log_name).read_text()[-3000:])
            try:
                if http(f"http://127.0.0.1:{self.http_port}/ready")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(1)
        raise RuntimeError(f"tempo {self.name} not ready: " + (self.base / log_name).read_text()[-3000:])

    def get(self, path, timeout=30):
        return http(f"http://127.0.0.1:{self.http_port}{path}", timeout=timeout)

    def metrics(self):
        status, body = self.get("/metrics")
        assert status == 200
        return body.decode()

    def send_trace(self, services, trace_id, extra_spans=0, fat_bytes=0):
        """OTLP/HTTP JSON push of a multi-service trace sharing one trace id."""
        now = time.time_ns()
        resource_spans = []
        parent = None
        for i, svc in enumerate(services):
            span_id = hashlib.sha256(f"{trace_id}-{svc}".encode()).hexdigest()[:16]
            attrs = [
                {"key": "http.route", "value": {"stringValue": f"/{svc}"}},
                {"key": "llm.payload.ref", "value": {"stringValue": f"payload-{trace_id[:8]}-{i}"}},
                {"key": "llm.payload.status", "value": {"stringValue": "available"}},
            ]
            span = {
                "traceId": trace_id,
                "spanId": span_id,
                "parentSpanId": parent or "",
                "name": f"{svc}-work",
                "kind": 2,
                "startTimeUnixNano": str(now + i * 1_000_000),
                "endTimeUnixNano": str(now + (i + 1) * 1_000_000),
                "attributes": attrs,
                "status": {"code": 1},
            }
            resource_spans.append({
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": svc}}]},
                "scopeSpans": [{"spans": [span]}],
            })
            parent = span_id
        for j in range(extra_spans):
            filler = "x" * 1500
            span_id = hashlib.sha256(f"{trace_id}-fill-{j}".encode()).hexdigest()[:16]
            resource_spans.append({
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "filler"}}]},
                "scopeSpans": [{"spans": [{
                    "traceId": trace_id,
                    "spanId": span_id,
                    "name": f"filler-{j}",
                    "startTimeUnixNano": str(now),
                    "endTimeUnixNano": str(now + 1),
                    "attributes": [{"key": "filler", "value": {"stringValue": filler}}],
                }]}],
            })
        if fat_bytes:
            span_id = hashlib.sha256(f"{trace_id}-fat".encode()).hexdigest()[:16]
            resource_spans.append({
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "fat"}}]},
                "scopeSpans": [{"spans": [{
                    "traceId": trace_id,
                    "spanId": span_id,
                    "name": "fat-span",
                    "startTimeUnixNano": str(now),
                    "endTimeUnixNano": str(now + 1),
                    "attributes": [{"key": "blob", "value": {"stringValue": "y" * fat_bytes}}],
                }]}],
            })
        body = json.dumps({"resourceSpans": resource_spans}).encode()
        return http(
            f"http://127.0.0.1:{self.otlp_http}/v1/traces",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=body,
            timeout=60,
        )

    def stop(self, kill=False):
        if self.proc and self.proc.poll() is None:
            if kill:
                self.proc.kill()
            else:
                self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def wait_for(predicate, timeout, interval=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def main():
    tmp = tempfile.TemporaryDirectory(prefix="tempo-vfo67-")
    base = pathlib.Path(tmp.name)
    garage = Garage(base)
    tempo = None
    reader = None
    wal_fixture = None
    ret = None
    failures = []
    try:
        docs = [d for d in yaml.safe_load_all(RENDERED_MANIFEST.read_text()) if d]
        service = next(d for d in docs if d.get("kind") == "Service" and d.get("metadata", {}).get("name") == "tempo")
        expected_ports = {("tempo-prom-metrics", 3200), ("grpc-tempo-otlp", 4317), ("tempo-otlp-http", 4318)}
        actual_ports = {(p["name"], p["port"]) for p in service["spec"]["ports"]}
        if actual_ports != expected_ports:
            raise RuntimeError(f"rendered Tempo Service ports mismatch: {actual_ports}")
        if service["spec"].get("selector") != {"app.kubernetes.io/instance": "tempo", "app.kubernetes.io/name": "tempo"}:
            raise RuntimeError("rendered Tempo Service selector mismatch")
        sts = next(d for d in docs if d.get("kind") == "StatefulSet" and d.get("metadata", {}).get("name") == "tempo")
        if sts["spec"].get("replicas") != 1:
            raise RuntimeError("rendered Tempo StatefulSet must have one replica")
        log("rendered Service identity, ports and one-replica workload verified")
        garage.start()
        log("garage v2.6.0 fixture healthy")
        key = garage.create_key("tempo-test")
        garage.create_bucket("tempo-blocks", key[0])
        garage.create_bucket("tempo-retention", key[0])
        garage.create_bucket("tempo-wal", key[0])
        log("garage bucket tempo-blocks + tempo-retention ready with a fixture-only key")

        tempo = Tempo(base, garage, "tempo-blocks", key, "main")
        tempo.start("tempo-main.log")
        log("tempo 2.9.0 ready (config from rendered ConfigMap, loopback endpoints only)")

        trace_id = secrets.token_hex(16)
        services = ["frontend", "llm-gateway", "llm-proxy"]
        status, body = tempo.send_trace(services, trace_id)
        if status != 200:
            raise RuntimeError(f"OTLP push returned {status}: {body[:200]}")
        log(f"multi-service trace {trace_id} accepted over OTLP/HTTP")

        ok = wait_for(lambda: tempo.get(f"/api/traces/{trace_id}")[0] == 200, 60)
        if not ok:
            raise RuntimeError("trace not retrievable by id")
        _, body = tempo.get(f"/api/traces/{trace_id}")
        text = body.decode()
        missing = [s for s in services if s not in text]
        if missing:
            raise RuntimeError(f"trace-by-id missing services {missing}")
        log("trace-by-id query returned all three services")

        q = urllib.parse.quote('{ resource.service.name = "llm-proxy" }')
        ok = wait_for(lambda: trace_id in tempo.get(f"/api/search?q={q}&limit=20")[1].decode(), 90)
        if not ok:
            status, diagnostic = tempo.get(f"/api/search?q={q}&limit=20")
            raise RuntimeError(f"TraceQL search did not return the trace (HTTP {status}, body={diagnostic[:1000]!r})")
        log("TraceQL search located the trace by service name")

        # Oversized trace: max_bytes_per_trace is 5 MiB; attribute values are
        # capped at 2048 B, so exceed the trace limit with many spans.
        def counters(text):
            out = {}
            for line in text.splitlines():
                if line and not line.startswith("#"):
                    parts = line.rsplit(" ", 1)
                    if len(parts) == 2:
                        out[parts[0]] = parts[1]
            return out
        before = counters(tempo.metrics())
        big_id = secrets.token_hex(16)
        status, body = tempo.send_trace(["oversized"], big_id, extra_spans=4000)
        after = counters(tempo.metrics())
        def oversized_discards(samples):
            return sum(float(value) for name, value in samples.items()
                       if name.startswith('tempo_discarded_spans_total{')
                       and 'reason="trace_too_large"' in name)
        delta = oversized_discards(after)-oversized_discards(before)
        if delta <= 0:
            raise RuntimeError(f"oversized fixture did not increment trace_too_large discards (HTTP {status})")
        log(f"oversized push HTTP {status}; trace_too_large discarded spans increased by {delta}")
        # Previously accepted spans can form a partial trace; discard evidence,
        # rather than whole-trace absence, establishes the configured limit.

        # Graceful restart: WAL flush to Garage, then query from object storage.
        appeared = wait_for(lambda: bool(s3_list(garage.s3_url, "tempo-blocks", garage.region, *key)), 120, 3)
        if not appeared:
            raise RuntimeError("closed trace block did not flush to Garage; ingester lookup alone is insufficient")
        keys_before_restart = s3_list(garage.s3_url, "tempo-blocks", garage.region, *key)
        log(f"Garage object evidence: {len(keys_before_restart)} object keys before restart")
        tempo.stop()
        # Use a separate empty WAL/cache to prove the trace can be read from
        # Garage, independently of the original ingester's local state.
        reader = Tempo(base, garage, "tempo-blocks", key, "backend-reader")
        reader.start("tempo-backend-reader.log")
        if not wait_for(lambda: reader.get(f"/api/traces/{trace_id}")[0] == 200, 90):
            raise RuntimeError("empty-WAL reader could not retrieve the Garage trace")
        reader.stop(kill=True)
        log("empty-WAL reader retrieved the historical trace from Garage")
        tempo.start("tempo-main-restart.log")
        ok = wait_for(lambda: tempo.get(f"/api/traces/{trace_id}")[0] == 200, 60)
        if not ok:
            raise RuntimeError("trace lost after graceful restart")
        log("graceful restart: trace still queryable (flushed to Garage)")

        # Isolate WAL replay from S3: long block duration, fresh empty bucket,
        # observable WAL growth, and no uploaded objects before the kill.
        wal_fixture = Tempo(base, garage, "tempo-wal", key, "wal-proof")
        wal_fixture.cfg["ingester"]["max_block_duration"] = "1h"
        wal_fixture.start("tempo-wal-proof.log")
        def wal_bytes():
            return sum(p.stat().st_size for p in wal_fixture.wal.rglob("*") if p.is_file())
        before_wal = wal_bytes()
        wal_trace = secrets.token_hex(16)
        if wal_fixture.send_trace(["wal-writer"], wal_trace)[0] != 200:
            raise RuntimeError("WAL fixture trace was not accepted")
        if not wait_for(lambda: wal_bytes() > before_wal, 60, 1):
            raise RuntimeError("WAL did not grow after trace ingestion")
        if s3_list(garage.s3_url, "tempo-wal", garage.region, *key):
            raise RuntimeError("WAL fixture already reached S3; crash test would be ambiguous")
        wal_fixture.stop(kill=True)
        wal_fixture.start("tempo-wal-replay.log")
        if not wait_for(lambda: wal_fixture.get(f"/api/traces/{wal_trace}")[0] == 200, 90):
            raise RuntimeError("unuploaded trace lost after SIGKILL (WAL replay failed)")
        log("SIGKILL: persisted WAL replay recovered a trace with no prior Garage objects")
        wal_fixture.stop(kill=True)

        # Garage outage and recovery.
        garage.stop()
        outage_trace = secrets.token_hex(16)
        status, _ = tempo.send_trace(["during-outage"], outage_trace)
        qstatus, _ = tempo.get(f"/api/traces/{trace_id}", timeout=10)
        log(f"during outage: OTLP push HTTP {status}, trace-by-id HTTP {qstatus}")
        garage.start()
        ok = wait_for(lambda: tempo.get(f"/api/traces/{trace_id}")[0] == 200, 120)
        if not ok:
            raise RuntimeError("queries did not recover after Garage restart")
        ok = wait_for(lambda: tempo.get(f"/api/traces/{outage_trace}")[0] == 200, 120)
        if not ok:
            raise RuntimeError("accepted outage-window trace was not visible after Garage recovery")
        log("after Garage recovery: historical and accepted outage-window traces are visible")

        # Retention deletion with a shortened window (NOT proof of 168h).
        ret = Tempo(base, garage, "tempo-retention", key, "retention")
        ret.cfg["compactor"]["compaction"]["block_retention"] = "1m"
        ret.cfg["compactor"]["compaction"]["compacted_block_retention"] = "10s"
        ret.cfg["storage"]["trace"]["blocklist_poll"] = "10s"
        ret.cfg["compactor"]["compaction"]["compaction_cycle"] = "10s"
        ret.cfg["ingester"]["trace_idle_period"] = "1s"
        ret.cfg["ingester"]["flush_check_period"] = "2s"
        ret.cfg["ingester"]["max_block_duration"] = "5s"
        ret.start("tempo-retention.log")
        ret_trace = secrets.token_hex(16)
        ret.send_trace(["retention-probe"], ret_trace)
        appeared = wait_for(lambda: len(s3_list(garage.s3_url, "tempo-retention", garage.region, *key)) > 0, 120, 5)
        if not appeared:
            raise RuntimeError("no blocks reached the retention bucket")
        log("retention fixture: flushed block visible in Garage")
        gone = wait_for(lambda: len(s3_list(garage.s3_url, "tempo-retention", garage.region, *key)) == 0, 240, 10)
        if not gone:
            raise RuntimeError("compactor did not delete expired blocks")
        log("retention fixture: compactor deleted the expired block (shortened 1m window only)")
        ret.stop()

        # Record actual emitted metric families for alert/dashboard follow-ups.
        metrics = tempo.metrics()
        families = sorted({
            line.split("{")[0].split(" ")[0]
            for line in metrics.splitlines()
            if line and not line.startswith("#")
            and any(t in line for t in ("tempo_", "cortex_", "distributor", "ingester", "overrides"))
        })
        (base / "metrics-families.txt").write_text("\n".join(families))
        log(f"captured {len(families)} tempo-related metric families for VFO-75/76")
        interesting = [f for f in families if any(
            t in f for t in ("reject", "discard", "drop", "push", "ingest", "wal", "block", "s3", "overrides", "query")
        )]
        print("RELEVANT_METRICS: " + ", ".join(interesting))
    finally:
        for instance in (ret, wal_fixture, reader, tempo):
            if instance:
                instance.stop(kill=True)
        garage.stop()
        log("fixture processes stopped; temporary files cleaned")
        tmp.cleanup()
    if failures:
        sys.exit("FAILURES: " + "; ".join(failures))
    log("all disposable integration checks passed")


if __name__ == "__main__":
    main()
