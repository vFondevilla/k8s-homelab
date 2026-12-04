#!/usr/bin/env python3
"""Run pinned Alloy against synthetic TCP/TLS syslog and a disposable Loki 3.6.7."""
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
OVERLAY = HERE.parent / "overlays" / "management"
ALLOY_BIN = os.environ.get("ALLOY_BIN")
LOKI_BIN = os.environ.get("LOKI_BIN")
if not ALLOY_BIN or not LOKI_BIN:
    sys.exit("set ALLOY_BIN and LOKI_BIN to the pinned Alloy and Loki binaries")


def run(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def loki_request(port, path, query=None):
    url = f"http://127.0.0.1:{port}{path}"
    if query is not None:
        url += "?" + urllib.parse.urlencode(query)
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read())


def query_loki(port, logql):
    now = time.time_ns()
    return loki_request(port, "/loki/api/v1/query_range", {
        "query": logql, "start": str(now - 48 * 3600 * 10**9), "end": str(now + 60 * 10**9),
        "limit": "1000", "direction": "forward",
    })["data"]["result"]


def send_tcp(port, line, source="127.0.0.1", tls=False, certs=None):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((source, 0))
    sock.settimeout(4)
    sock.connect(("127.0.0.1", port))
    if tls:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(certs / "ca.crt"))
        sock = ctx.wrap_socket(sock, server_hostname="localhost")
    sock.sendall(line + b"\n")
    if tls:
        sock.unwrap().close()
    else:
        sock.shutdown(socket.SHUT_WR)
        sock.close()


def make_certs(path):
    path.mkdir(parents=True, exist_ok=True)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(path / "ca.key"),
        "-out", str(path / "ca.crt"), "-subj", "/CN=VFO72-test-CA", "-days", "1")
    for name, usage, san in (("server", "serverAuth", "subjectAltName=IP:127.0.0.1,DNS:localhost"),
                             ("client", "clientAuth", "subjectAltName=DNS:client")):
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(path / f"{name}.key"),
            "-out", str(path / f"{name}.csr"), "-subj", f"/CN=VFO72-test-{name}")
        ext = path / f"{name}.ext"
        ext.write_text(f"extendedKeyUsage={usage}\n{san}\n")
        run("openssl", "x509", "-req", "-in", str(path / f"{name}.csr"), "-CA", str(path / "ca.crt"),
            "-CAkey", str(path / "ca.key"), "-CAcreateserial", "-out", str(path / f"{name}.crt"),
            "-days", "1", "-extfile", str(ext))


def main():
    root = Path("/tmp") / f"vfo72-syslog-{os.getpid()}"
    root.mkdir(mode=0o700)
    certs = root / "certs"
    make_certs(certs)
    loki_port, alloy_http, tcp_port, tls_port = [free_port() for _ in range(4)]
    loki_dir = root / "loki"
    loki_dir.mkdir()
    loki_cfg = root / "loki.yaml"
    loki_cfg.write_text(f"""
auth_enabled: false
server:
  http_listen_address: 127.0.0.1
  http_listen_port: {loki_port}
  grpc_listen_port: 0
  grpc_listen_address: 127.0.0.1
common:
  instance_addr: 127.0.0.1
  path_prefix: {loki_dir}
  replication_factor: 1
  ring:
    kvstore:
      store: inmemory
  storage:
    filesystem:
      chunks_directory: {loki_dir}/chunks
      rules_directory: {loki_dir}/rules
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
  allow_structured_metadata: true
""")
    loki_log = root / "loki.log"
    loki = subprocess.Popen([LOKI_BIN, "-config.file", str(loki_cfg), "-target=all"],
                            stdout=subprocess.DEVNULL, stderr=loki_log.open("w"))
    alloy = None
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{loki_port}/ready", timeout=2).close()
                break
            except Exception:
                time.sleep(0.25)
        else:
            raise RuntimeError("disposable Loki did not become ready: " + loki_log.read_text()[-3000:])

        cfg = (OVERLAY / "alloy-syslog-values.yaml").read_text().split("content: |\n", 1)[1]
        river = "\n".join(line[6:] if line.startswith("      ") else line for line in cfg.splitlines())
        river = river.replace("0.0.0.0:60514", f"127.0.0.1:{tcp_port}")
        river = river.replace("0.0.0.0:60614", f"127.0.0.1:{tls_port}")
        river = river.replace(r"10\\.1\\.0\\.1", r"127\\.0\\.0\\.1")
        river = river.replace("/etc/syslog-tls/tls.crt", str(certs / "server.crt"))
        river = river.replace("/etc/syslog-tls/tls.key", str(certs / "server.key"))
        river = river.replace("http://loki.loki.svc.cluster.local:3100/loki/api/v1/push",
                              f"http://127.0.0.1:{loki_port}/loki/api/v1/push")
        river_path = root / "test.alloy"
        river_path.write_text(river)
        alloy_log = root / "alloy.log"
        alloy = subprocess.Popen([ALLOY_BIN, "run", "--storage.path", str(root / "alloy-data"),
                                  f"--server.http.listen-addr=127.0.0.1:{alloy_http}", str(river_path)],
                                 stdout=subprocess.DEVNULL, stderr=alloy_log.open("w"))
        for _ in range(80):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{alloy_http}/metrics", timeout=0.3).close()
                break
            except Exception:
                if alloy.poll() is not None:
                    raise RuntimeError("pinned Alloy exited: " + alloy_log.read_text()[-3000:])
                time.sleep(0.25)
        else:
            raise RuntimeError("pinned Alloy did not start: " + alloy_log.read_text()[-3000:])

        # Trusted TCP source with deliberately misleading hostname and real dummy secrets.
        send_tcp(tcp_port, b"<34>Dec  4 01:00:00 forged-known-host app: password=bodysecret token=tokensecret")
        # TLS is tested end to end; RFC5424 event time is preserved.
        event_time = datetime.now(timezone.utc) - timedelta(minutes=2)
        event_text = event_time.isoformat(timespec="microseconds").replace("+00:00", "Z")
        try:
            send_tcp(tls_port, f"<13>1 {event_text} tls-gateway app 12 test - token=communitysecret".encode(),
                     tls=True, certs=certs)
        except Exception:
            print(alloy_log.read_text()[-5000:])
            raise
        # A wrong TCP source cannot impersonate an enumerated hostname.
        send_tcp(tcp_port, b"<11>Dec  4 01:00:01 USW-Pro-Max-48 app: community=wrongsource-secret",
                 source="127.0.0.2")
        # Credential-like hostname tests metadata redaction.
        send_tcp(tcp_port, b"<11>Dec  4 01:00:02 password=hostsecret app: harmless message", source="127.0.0.2")
        secret_json = '{"password":"tiny","api_key":"two words","authorization":"Bearer abc"}'
        send_tcp(tls_port, f"<13>1 {event_text} metadata-test token=appsecret secret=pidsecret password=idsecret - {secret_json}".encode(),
                 tls=True, certs=certs)

        result = []
        for _ in range(60):
            try:
                result = query_loki(loki_port, '{service="syslog"}')
                if sum(len(stream["values"]) for stream in result) >= 5:
                    break
            except Exception:
                pass
            time.sleep(0.5)

        entries = []
        for stream in result:
            for value in stream.get("values", []):
                entries.append((stream.get("stream", {}), value))
        checks = []
        checks.append(("five TCP/TLS syslog events accepted by real Loki", len(entries) == 5))
        all_json = json.dumps(result)
        checks.append(("synthetic secrets absent from Loki lines and metadata",
                       not any(secret in all_json for secret in
                               ("bodysecret", "tokensecret", "communitysecret",
                                "wrongsource-secret", "hostsecret", "tiny", "two words",
                                "abc", "appsecret", "pidsecret", "idsecret"))))
        sanitized_json = [value[1] for _, value in entries if value[1].startswith('{"password"')]
        checks.append(("credential redaction retains valid JSON for log parsing",
                       len(sanitized_json) == 1 and
                       set(json.loads(sanitized_json[0]).values()) == {"[REDACTED]"}))
        serialized = json.dumps(result)
        checks.append(("device and severity retained as structured metadata",
                       "syslog_device" in serialized and "syslog_severity" in serialized))
        checks.append(("wrong-source known-host impersonation resolves to unknown",
                       "syslog_device" in serialized and "unknown" in serialized
                       and "USW-Pro-Max-48" in serialized))
        checks.append(("enumerated TCP peer identity ignores self-declared hostname",
                       any(stream.get("syslog_device") == "unifi-gateway"
                           and stream.get("syslog_host") == "forged-known-host"
                           for stream, _ in entries)))
        checks.append(("credential-like declared hostname is redacted in metadata",
                       "[REDACTED]" in serialized and "hostsecret" not in serialized))
        # RFC 5424 event time is preserved by the TLS listener (12:00:00.123 UTC).
        target_ns = str(int(event_time.timestamp()) * 1_000_000_000
                        + event_time.microsecond * 1_000)
        checks.append(("RFC5424 event timestamp preserved", any(v[0] == target_ns for _, v in entries)))
        labels = loki_request(loki_port, "/loki/api/v1/labels")["data"]
        checks.append(("device/severity do not add indexed label cardinality",
                       "device" not in labels and "severity" not in labels and "source_ip" not in labels))
        checks.append(("only bounded native label keys are indexed",
                       set(labels).issubset({"service", "cluster", "environment", "detected_level", "service_name"})))
        # Structured metadata must be queryable through Loki's native API.
        unknown = query_loki(loki_port, '{service="syslog"} | syslog_device="unknown"')
        checks.append(("Loki accepts structured-metadata filter for unknown source", bool(unknown)))
        failures = []
        for label, passed in checks:
            print(("PASS" if passed else "FAIL"), label)
            if not passed:
                failures.append(label)
        if failures:
            print(json.dumps(result, indent=2))
            print(alloy_log.read_text()[-8000:])
            raise SystemExit("failed checks: " + ", ".join(failures))
    finally:
        if alloy and alloy.poll() is None:
            alloy.terminate()
            alloy.wait(timeout=10)
        loki.terminate()
        try:
            loki.wait(timeout=10)
        except subprocess.TimeoutExpired:
            loki.kill()
        import shutil
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
