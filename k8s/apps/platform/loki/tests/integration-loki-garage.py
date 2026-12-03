"""Disposable integration check for the rendered Loki/Garage contract.

Run with LOKI_BINARY, GARAGE_BINARY, and RENDERED_MANIFEST set. It uses only
loopback sockets and a temporary directory. Generated Garage keys are local to
this run and are never printed or written into the repository.
"""
import json
import os
import pathlib
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
import yaml
from botocore.config import Config


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http(url, method="GET", body=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def wait_ready(proc, url, label, log_path=None):
    deadline = time.time() + 40
    while time.time() < deadline:
        if proc.poll() is not None:
            detail = ""
            if log_path:
                lines = pathlib.Path(log_path).read_text(errors="replace").splitlines()
                relevant = [line for line in lines if "level=error" in line or "module failed" in line]
                detail = "; logs: " + " | ".join(relevant[-10:])
            raise RuntimeError(f"{label} exited before readiness{detail}")
        try:
            status, _ = http(url, timeout=1)
            if status == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"{label} readiness timed out")


def admin_call(url, token, operation, body=None, params=None):
    target = f"{url}/v2/{operation}"
    if params:
        target += "?" + urllib.parse.urlencode(params)
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    status, raw = http(target, "POST" if body is not None else "GET", body, headers)
    if status < 200 or status >= 300:
        raise RuntimeError(f"Garage admin operation {operation} failed: HTTP {status}")
    return json.loads(raw) if raw else {}


def launch(binary, args, log_path, env=None):
    log = open(log_path, "w", encoding="utf-8")
    return subprocess.Popen([binary, *args], stdout=log, stderr=subprocess.STDOUT, env=env), log


def rendered_config(path):
    for doc in yaml.safe_load_all(open(path, encoding="utf-8")):
        if doc and doc.get("kind") == "ConfigMap" and doc.get("metadata", {}).get("name") == "loki":
            return yaml.safe_load(doc["data"]["config.yaml"])
    raise RuntimeError("rendered manifest has no Loki config ConfigMap")


def main():
    loki_binary = os.environ["LOKI_BINARY"]
    garage_binary = os.environ["GARAGE_BINARY"]
    config_path = os.environ["RENDERED_MANIFEST"]
    with tempfile.TemporaryDirectory(prefix="loki-garage-vfo66-") as temp:
        root = pathlib.Path(temp)
        garage_rpc, garage_s3, garage_admin = free_port(), free_port(), free_port()
        loki_http, loki_grpc, memberlist = free_port(), free_port(), free_port()
        rpc_secret, admin_token, metrics_token = (secrets.token_hex(32) for _ in range(3))
        garage_conf = root / "garage.toml"
        garage_conf.write_text(f'''metadata_dir = "{root}/garage-meta"
data_dir = "{root}/garage-data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:{garage_rpc}"
rpc_public_addr = "127.0.0.1:{garage_rpc}"
rpc_secret = "{rpc_secret}"
[s3_api]
api_bind_addr = "127.0.0.1:{garage_s3}"
s3_region = "us-east-1"
root_domain = ".s3.localhost"
[admin]
api_bind_addr = "127.0.0.1:{garage_admin}"
admin_token = "{admin_token}"
metrics_token = "{metrics_token}"
''', encoding="utf-8")
        garage, garage_log = launch(garage_binary, ["-c", str(garage_conf), "server", "--single-node"], root / "garage.log")
        loki = None
        loki_log = None
        try:
            admin_url = f"http://127.0.0.1:{garage_admin}"
            wait_ready(garage, admin_url + "/health", "Garage")
            # The disposable key is created by Garage itself; bucket creation
            # and grants use the local owner token, like the source bootstrap.
            scope = "GetBucketInfo,CreateBucket,GetKeyInfo,AllowBucketKey"
            result = subprocess.check_output(
                [garage_binary, "-c", str(garage_conf), "admin-token", "create", "--scope", scope, "loki-test-bootstrap"],
                text=True, stderr=subprocess.DEVNULL)
            bootstrap = next((line.strip() for line in result.splitlines() if len(line.strip()) >= 32 and " " not in line.strip()), None)
            if not bootstrap:
                raise RuntimeError("Garage did not return a local bootstrap token")
            key_output = subprocess.check_output(
                [garage_binary, "-c", str(garage_conf), "key", "create", "loki-integration"],
                text=True, stderr=subprocess.DEVNULL)
            pairs = {}
            for line in key_output.splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    pairs[key.strip().lower()] = value.strip()
            access_key = pairs.get("key id") or pairs.get("access key id")
            secret_key = pairs.get("secret key") or pairs.get("secret access key")
            if not access_key or not secret_key:
                raise RuntimeError("unrecognized Garage key output shape; credential output suppressed")
            for bucket in ("loki-chunks", "loki-ruler"):
                info = admin_call(admin_url, bootstrap, "CreateBucket", {"globalAlias": bucket})
                bucket_id = info["id"]
                admin_call(admin_url, bootstrap, "AllowBucketKey", {
                    "bucketId": bucket_id,
                    "accessKeyId": access_key,
                    "permissions": {"read": True, "write": True, "owner": False},
                })

            # Keep rendered storage/schema/retention/label settings intact.
            # Only endpoint DNS, local paths, and ports are adapted for this run.
            config = rendered_config(config_path)
            local_endpoint = f"127.0.0.1:{garage_s3}"
            config["common"]["path_prefix"] = str(root / "loki-data")
            config["common"]["compactor_grpc_address"] = f"127.0.0.1:{loki_grpc}"
            config["common"]["ring"] = {
                "instance_addr": "127.0.0.1", "instance_port": loki_grpc,
                "kvstore": {"store": "inmemory"},
            }
            config["common"]["storage"]["s3"]["endpoint"] = local_endpoint
            config["storage_config"]["named_stores"]["aws"]["loki-ruler"]["endpoint"] = local_endpoint
            config["ruler"]["storage"]["s3"]["endpoint"] = local_endpoint
            config["runtime_config"]["file"] = str(root / "runtime-config.yaml")
            (root / "runtime-config.yaml").write_text("{}\n", encoding="utf-8")
            config["server"]["http_listen_address"] = "127.0.0.1"
            config["server"]["http_listen_port"] = loki_http
            config["server"]["grpc_listen_address"] = "127.0.0.1"
            config["server"]["grpc_listen_port"] = loki_grpc
            config["frontend"]["address"] = "127.0.0.1"
            config["memberlist"]["join_members"] = []
            config["memberlist"]["bind_addr"] = ["127.0.0.1"]
            config["memberlist"]["bind_port"] = memberlist
            config["ruler"]["wal"]["dir"] = str(root / "ruler-wal")
            local_config = root / "loki.yaml"
            local_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            env = os.environ.copy()
            env.update({"ACCESS_KEY_ID": access_key, "SECRET_ACCESS_KEY": secret_key})

            def start_loki():
                return launch(loki_binary, ["-config.file=" + str(local_config), "-config.expand-env=true"], root / "loki.log", env)

            loki, loki_log = start_loki()
            base_url = f"http://127.0.0.1:{loki_http}"
            wait_ready(loki, base_url + "/ready", "Loki", root / "loki.log")

            now_ns = time.time_ns()
            native_body = {"streams": [{
                "stream": {"service_name": "native-fixture", "cluster": "test", "namespace": "integration", "environment": "local"},
                "values": [[str(now_ns), "native garage fixture unique-vfo66", {"trace_id": "trace-native-fixture", "request_id": "request-native-fixture"}]],
            }]}
            status, response = http(base_url + "/loki/api/v1/push", "POST", native_body, {"Content-Type": "application/json"})
            if status != 204:
                raise RuntimeError(f"native push returned HTTP {status}: {response[:500].decode(errors='replace')}")
            old_body = {"streams": [{
                "stream": {"service_name": "rejected-fixture"},
                "values": [[str(now_ns - 169 * 60 * 60 * 1_000_000_000), "old sample must be rejected"]],
            }]}
            old_status, _ = http(base_url + "/loki/api/v1/push", "POST", old_body, {"Content-Type": "application/json"})
            if old_status != 400:
                raise RuntimeError(f"too-old fixture returned HTTP {old_status}, expected rejection")

            otlp_body = {"resourceLogs": [{"resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "otlp-fixture"}},
                {"key": "deployment.environment.name", "value": {"stringValue": "local"}},
                {"key": "k8s.cluster.name", "value": {"stringValue": "test"}},
                {"key": "k8s.namespace.name", "value": {"stringValue": "integration"}},
                {"key": "service.instance.id", "value": {"stringValue": "instance-must-not-index"}},
                {"key": "trace_id", "value": {"stringValue": "trace-otlp-fixture"}},
                {"key": "request.id", "value": {"stringValue": "request-must-not-index"}},
            ]}, "scopeLogs": [{"logRecords": [{
                "timeUnixNano": str(now_ns + 1), "body": {"stringValue": "otlp garage fixture unique-vfo66"},
                "attributes": [{"key": "payload_id", "value": {"stringValue": "payload-must-not-index"}}],
            }]}]}]}
            status, _ = http(base_url + "/otlp/v1/logs", "POST", otlp_body, {"Content-Type": "application/json"})
            if status != 204:
                raise RuntimeError(f"OTLP/HTTP push returned HTTP {status}")

            def query(expr):
                params = urllib.parse.urlencode({"query": expr, "start": str(now_ns - 1_000_000_000), "end": str(now_ns + 60_000_000_000), "limit": "100"})
                try:
                    status, raw = http(base_url + "/loki/api/v1/query_range?" + params)
                except Exception as error:
                    lines = (root / "loki.log").read_text(errors="replace").splitlines()
                    relevant = [line for line in lines if "level=error" in line or "level=warn" in line]
                    raise RuntimeError(f"query request failed ({type(error).__name__}); Loki diagnostics: {' | '.join(relevant[-10:])}") from error
                if status != 200:
                    raise RuntimeError(f"query returned HTTP {status}")
                return json.loads(raw)["data"]["result"]

            deadline = time.time() + 60
            results = []
            while time.time() < deadline:
                results = query('{service_name="otlp-fixture"}')
                if results:
                    break
                time.sleep(0.5)
            if not results:
                raise RuntimeError("OTLP fixture was not queryable")
            series_params = urllib.parse.urlencode({
                "match[]": '{service_name="otlp-fixture"}',
                "start": str(now_ns - 1_000_000_000),
                "end": str(now_ns + 60_000_000_000),
            })
            series_status, series_raw = http(base_url + "/loki/api/v1/series?" + series_params)
            if series_status != 200:
                raise RuntimeError(f"series-label query returned HTTP {series_status}")
            series = json.loads(series_raw)["data"]
            labels = series[0] if series else {}
            forbidden = {"service_instance_id", "trace_id", "request_id", "payload_id"}
            if forbidden.intersection(labels):
                raise RuntimeError(f"high-cardinality OTLP metadata became indexed labels: {sorted(labels)}")
            allowed = {"service_name", "deployment_environment_name", "k8s_cluster_name", "k8s_namespace_name"}
            if set(labels) != allowed:
                raise RuntimeError(f"OTLP indexed labels differ from the allowlist: {sorted(labels)}")
            # Loki query-time structured metadata filtering proves trace
            # identifiers remain queryable without becoming stream labels.
            if not query('{service_name="otlp-fixture"} | trace_id="trace-otlp-fixture"'):
                raise RuntimeError("OTLP trace ID was not queryable as structured metadata")
            if not query('{service_name="native-fixture"} | trace_id="trace-native-fixture"'):
                raise RuntimeError("native structured metadata fixture was not queryable")
            rejection_metrics_status, rejection_metrics = http(base_url + "/metrics")
            if rejection_metrics_status != 200 or b"loki_discarded_samples_total" not in rejection_metrics:
                raise RuntimeError("rejected old sample did not expose a discarded-samples metric")

            flush_status, _ = http(base_url + "/flush", "POST")
            if flush_status != 204:
                raise RuntimeError(f"Loki flush endpoint returned HTTP {flush_status}")
            time.sleep(2)

            s3 = boto3.client("s3", endpoint_url=f"http://127.0.0.1:{garage_s3}",
                aws_access_key_id=access_key, aws_secret_access_key=secret_key,
                region_name="us-east-1", config=Config(s3={"addressing_style": "path"}))
            listed = s3.list_objects_v2(Bucket="loki-chunks")
            if not listed.get("KeyCount"):
                raise RuntimeError("Loki did not write objects to Garage loki-chunks")

            # Restart without deleting the local WAL/cache or Garage objects.
            loki.terminate(); loki.wait(timeout=60); loki_log.close()
            loki, loki_log = start_loki()
            wait_ready(loki, base_url + "/ready", "restarted Loki", root / "loki.log")
            if not query('{service_name="otlp-fixture"} | trace_id="trace-otlp-fixture"'):
                raise RuntimeError("fixture was not queryable after Loki restart")
            metrics_status, metrics = http(base_url + "/metrics")
            if metrics_status != 200 or b"loki_" not in metrics:
                raise RuntimeError("Loki metrics endpoint did not return Loki metrics")
            metric_names = sorted({
                line.split("{", 1)[0].split()[0]
                for line in metrics.decode(errors="replace").splitlines()
                if line.startswith("loki_") and line.split()
            })
            metric_types = {}
            for line in metrics.decode(errors="replace").splitlines():
                if line.startswith("# TYPE "):
                    _, _, name, kind = line.split(maxsplit=3)
                    metric_types[name] = kind
            required_types = {
                "loki_ingester_wal_bytes_in_use": "gauge",
                "loki_ingester_wal_disk_full_failures_total": "counter",
                "loki_compactor_apply_retention_last_successful_run_timestamp_seconds": "gauge",
                "loki_boltdb_shipper_retention_sweeper_marker_files_deleted_total": "counter",
                "loki_s3_request_duration_seconds": "histogram",
                "loki_request_duration_seconds": "histogram",
            }
            missing_types = {name: kind for name, kind in required_types.items()
                             if metric_types.get(name) != kind}
            if missing_types:
                raise RuntimeError(f"expected Loki metric families/types missing: {missing_types}")
            observed = sorted(required_types)
            print("PASS: rendered storage config started Loki; native push, OTLP metadata/allowlist, Garage writes, restart/query, and /metrics")
            print("Observed Loki metric family types: " + ", ".join(f"{name}={metric_types[name]}" for name in observed))
            print("LIMIT: retention was configured at 336h; this run does not wait a 24h minimum or prove 14-day deletion")
        finally:
            if loki and loki.poll() is None:
                loki.terminate()
                try: loki.wait(timeout=10)
                except subprocess.TimeoutExpired: loki.kill(); loki.wait()
            if loki_log and not loki_log.closed: loki_log.close()
            if garage.poll() is None:
                garage.terminate()
                try: garage.wait(timeout=10)
                except subprocess.TimeoutExpired: garage.kill(); garage.wait()
            garage_log.close()


if __name__ == "__main__":
    main()
