#!/usr/bin/env python3
"""Loopback end-to-end fixtures for the VFO-71 Alloy host role.

Runs the pinned Alloy binary against the role-rendered loopback config and
a local mock backend. Proves: authenticated native remote-write and Loki
push, credential redaction before the Loki push, host.name stamping with
no fabricated k8s.cluster.name (spoofed input is deleted), local OTLP
forwarding, bounded finite retry with observable loss during an outage,
queue self-monitoring, and drain after recovery. No real host or endpoint
is contacted.
"""
import json
import os
import re
import struct
import subprocess
import sys
import threading
import tempfile
import socket
import secrets
import base64
import shutil
import yaml
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROLE = HERE.parent
ALLOY = os.environ.get("ALLOY_BIN", "/tmp/vfo68-tools/alloy/alloy-linux-amd64")
WORK = Path(tempfile.mkdtemp(prefix="vfo71-loopback-"))
def free_port():
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]; sock.close(); return port
MOCK_PORT = free_port()
GRPC_PORT = free_port()
OTLP_PORT = free_port()
ALLOY_HTTP = f"127.0.0.1:{free_port()}"
AUTH = "Basic " + base64.b64encode(secrets.token_bytes(24)).decode()
SECRET_A = secrets.token_hex(12)
SECRET_B = secrets.token_hex(12)
SPOOF = "spoof-cluster"

requests_seen = []
seen_lock = threading.Lock()


class Mock(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        with seen_lock:
            requests_seen.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "encoding": self.headers.get("Content-Encoding"),
                    "body": body,
                }
            )
        code = 204 if self.path.startswith("/loki/") else 200
        self.send_response(code)
        self.end_headers()

    def log_message(self, *args):
        pass


def snappy_decompress(data: bytes) -> bytes:
    """Minimal pure-Python decoder for the Snappy block format."""
    pos = 0
    out = bytearray()
    expected = 0
    shift = 0
    while True:
        b = data[pos]
        pos += 1
        expected |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            length = tag >> 2
            if length < 60:
                length += 1
            else:
                nbytes = length - 59
                length = int.from_bytes(data[pos : pos + nbytes], "little") + 1
                pos += nbytes
            out += data[pos : pos + length]
            pos += length
        else:
            if kind == 1:
                length = 4 + ((tag >> 2) & 0x7)
                offset = ((tag >> 5) << 8) | data[pos]
                pos += 1
            elif kind == 2:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[pos : pos + 2], "little")
                pos += 2
            else:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[pos : pos + 4], "little")
                pos += 4
            start = len(out) - offset
            for i in range(length):
                out.append(out[start + i])
    assert len(out) == expected, f"snappy length mismatch {len(out)} != {expected}"
    return bytes(out)


def decode_body(rec):
    body = rec["body"]
    if rec.get("encoding") == "gzip":
        return zlib.decompress(body, 16 + zlib.MAX_WBITS)
    if rec["path"] in ("/api/v1/write", "/loki/api/v1/push"):
        return snappy_decompress(body)
    return body


def find(path, needle: bytes, decoded=True):
    with seen_lock:
        for rec in requests_seen:
            if rec["path"] != path:
                continue
            data = decode_body(rec) if decoded else rec["body"]
            if needle in data:
                return rec
    return None


def wait_for(predicate, timeout=30, interval=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return None


class Server:
    def __init__(self):
        self.httpd = None

    def start(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Mock)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def otlp_trace(name):
    return json.dumps(
        {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "k8s.cluster.name", "value": {"stringValue": SPOOF}},
                            {"key": "service.name", "value": {"stringValue": "fixture-app"}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": "0af7651916cd43dd8448eb211c9ad6d7",
                                    "spanId": "b7ad6b7169203331",
                                    "name": name,
                                    "kind": 1,
                                    "startTimeUnixNano": str(int(time.time() * 1e9)),
                                    "endTimeUnixNano": str(int(time.time() * 1e9) + 1000),
                                }
                            ]
                        }
                    ],
                }
            ]
        }
    ).encode()


def post(url, body, content_type):
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", content_type)
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    for stale in WORK.glob("*"):
        if stale.is_file():
            stale.unlink()
    config = WORK / "config.alloy"
    values = yaml.safe_load((HERE / 'fixtures/loopback.yml').read_text())
    values.update(alloy_remote_write_url=f'http://127.0.0.1:{MOCK_PORT}/api/v1/write',
        alloy_loki_push_url=f'http://127.0.0.1:{MOCK_PORT}/loki/api/v1/push',
        alloy_otlp_endpoint=f'http://127.0.0.1:{MOCK_PORT}',
        alloy_http_listen=ALLOY_HTTP, alloy_otlp_grpc_listen=f'127.0.0.1:{GRPC_PORT}',
        alloy_otlp_http_listen=f'127.0.0.1:{OTLP_PORT}', alloy_telemetry_auth_header=AUTH,
        alloy_container_log_targets=[{'path':str(WORK/'app.log'),'labels':{'service_name':'fixture-app'}}])
    vars_file = WORK / 'vars.json'; vars_file.write_text(json.dumps(values)); vars_file.chmod(0o600)
    subprocess.run(
        [
            os.environ.get("ANSIBLE", "ansible"),
            "localhost", "-c", "local",
            "-e", f"@{ROLE / 'defaults/main.yml'}",
            "-e", f"@{vars_file}",
            "-m", "ansible.builtin.template",
            "-a", f"src={ROLE / 'templates/config.alloy.j2'} dest={config} mode=0644",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    text = config.read_text()
    assert AUTH not in text, "credential must not be rendered into the config"
    assert "sys.env(\"ALLOY_TELEMETRY_AUTH_HEADER\")" in text

    app_log = WORK / "app.log"
    app_log.touch()
    server = Server()
    server.start()

    env = dict(os.environ, ALLOY_TELEMETRY_AUTH_HEADER=AUTH)
    alloy_log = open(WORK / "alloy.log", "wb")
    alloy = subprocess.Popen(
        [
            ALLOY, "run", str(config),
            f"--storage.path={WORK / 'state'}",
            f"--server.http.listen-addr={ALLOY_HTTP}",
        ],
        stdout=alloy_log,
        stderr=subprocess.STDOUT,
        env=env,
    )
    failures = []

    def check(name, ok):
        print(("PASS" if ok else "FAIL") + f": {name}")
        if not ok:
            failures.append(name)

    try:
        ready = wait_for(
            lambda: _get(f"http://{ALLOY_HTTP}/-/ready") if _ok(f"http://{ALLOY_HTTP}/-/ready") else None,
            timeout=30,
        )
        check("alloy ready", ready is not None)

        # 1. Log redaction + host label via native Loki push.
        with app_log.open("a") as fh:
            fh.write(f"login Authorization: Bearer {SECRET_A}\n")
            fh.write(f"db connect password={SECRET_B} ok\n")
            fh.flush()
        loki_rec = wait_for(lambda: find("/loki/api/v1/push", b"fixture-app"))
        check("loki push received", loki_rec is not None)
        if loki_rec:
            body = decode_body(loki_rec)
            check("loki push authenticated", loki_rec["auth"] == AUTH)
            check("credential bearer redacted", SECRET_A.encode() not in body and b"[REDACTED]" in body)
            check("credential password redacted", SECRET_B.encode() not in body)
            check("host_name label stamped", b"host_name" in body and b"fixture-host" in body)

        # Short/escaped JSON credentials must be removed without corrupting JSON.
        expected = json.dumps({'password':'[REDACTED]', 'secret':'[REDACTED]',
            'authorization':'[REDACTED]', 'trace_id':'a'*32})
        with app_log.open('a') as fh:
            fh.write(json.dumps({'password':'q', 'secret':'a"b c',
                'authorization':'Bearer '+SECRET_A, 'trace_id':'a'*32})+'\n')
        check('JSON remains valid with short and escaped credentials redacted',
            wait_for(lambda: find('/loki/api/v1/push', expected.encode())) is not None)

        # 2. Candidate OTLP routing only: the role blocks activation because
        # finite per-request retries do not prove queue-age compliance.
        post(
            f"http://127.0.0.1:{OTLP_PORT}/v1/traces",
            otlp_trace("probe-span"),
            "application/json",
        )
        otlp_rec = wait_for(lambda: find("/v1/traces", b"probe-span"))
        check("otlp trace forwarded", otlp_rec is not None)
        if otlp_rec:
            body = decode_body(otlp_rec)
            check("otlp export authenticated", otlp_rec["auth"] == AUTH)
            check("host.name stamped on otlp", b"fixture-host" in body)
            check("spoofed k8s.cluster.name deleted", SPOOF.encode() not in body)

        # 3. Native remote-write with host_name external label.
        rw_rec = wait_for(lambda: find("/api/v1/write", b"host_name"))
        check("remote-write received", rw_rec is not None)
        if rw_rec:
            check("remote-write authenticated", rw_rec["auth"] == AUTH)
            check("remote-write host label", b"fixture-host" in decode_body(rw_rec))

        # 4. Queue self-monitoring exposed on loopback only.
        metrics = _get(f"http://{ALLOY_HTTP}/metrics")
        check("queue gauges exported", b"otelcol_exporter_queue_size" in metrics)

        # 5. Outage: finite retry drops observably; log tail drains later.
        server.stop()
        with app_log.open("a") as fh:
            fh.write("during-outage line token=Bearer outageTOKEN12345678\n")
            fh.flush()
        post(f"http://127.0.0.1:{OTLP_PORT}/v1/traces", otlp_trace("outage-span"), "application/json")
        time.sleep(9)  # > alloy_otlp_retry_max_elapsed (5s)
        server.start()
        drained = wait_for(lambda: find("/loki/api/v1/push", b"during-outage"), timeout=30)
        check("log tail drains after outage", drained is not None)
        if drained:
            check("outage line redacted", b"outageTOKEN12345678" not in decode_body(drained))
        post(f"http://127.0.0.1:{OTLP_PORT}/v1/traces", otlp_trace("recovered-span"), "application/json")
        recovered = wait_for(lambda: find("/v1/traces", b"recovered-span"), timeout=30)
        check("otlp resumes after outage", recovered is not None)
        alloy_log.flush()
        log_text = (WORK / "alloy.log").read_bytes()
        check(
            "otlp loss observable after finite retry",
            b"Dropping data" in log_text or b"sending queue is full" in log_text,
        )
    finally:
        alloy.terminate()
        alloy.wait(timeout=15)
        server.stop()
        alloy_log.close()
        shutil.rmtree(WORK)

    if failures:
        print(f"{len(failures)} fixture(s) failed")
        sys.exit(1)
    print("All loopback fixtures passed.")


def _ok(url):
    try:
        _get(url)
        return True
    except Exception:
        return False


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.read()


if __name__ == "__main__":
    main()
