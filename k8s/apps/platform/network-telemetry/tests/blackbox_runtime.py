#!/usr/bin/env python3
"""Exercise the pinned Blackbox Exporter against disposable DNS/HTTP peers."""
import http.server
import json
import os
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
OVERLAY = HERE.parent / "overlays" / "management"
BIN = os.environ.get("BLACKBOX_BIN")
if not BIN:
    raise SystemExit("set BLACKBOX_BIN to the pinned Blackbox Exporter binary")


class Web(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            body = b"healthy"
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/login")
            body = b"redirect"
        else:
            self.send_response(200)
            body = b"login required"
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def qname_end(packet, offset=12):
    labels = []
    while packet[offset]:
        n = packet[offset]
        labels.append(packet[offset + 1:offset + 1 + n])
        offset += n + 1
    return b".".join(labels).decode().lower(), offset + 1


class DNS(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.running = True

    def run(self):
        while self.running:
            try:
                query, peer = self.sock.recvfrom(4096)
            except OSError:
                break
            name, end = qname_end(query)
            question = query[12:end + 4]
            qtype = struct.unpack("!H", query[end:end + 2])[0]
            rcode = 3 if name == "nxdomain.test" else 0
            answer = b""
            count = 0
            if name == "valid.test" and qtype == 1:
                answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + bytes([198, 51, 100, 10])
                count = 1
            elif name == "wrong.test" and qtype == 1:
                target = b"elsewhere" + b"\x04test\x00"
                answer = b"\xc0\x0c" + struct.pack("!HHIH", 5, 1, 60, len(target)) + target
                count = 1
            flags = 0x8180 | rcode
            header = query[:2] + struct.pack("!HHHHH", flags, 1, count, 0, 0)
            self.sock.sendto(header + question + answer, peer)

    def close(self):
        self.running = False
        self.sock.close()


def probe(base, module, target):
    url = f"http://127.0.0.1:{base}/probe?" + urllib.parse.urlencode({"module": module, "target": target})
    with urllib.request.urlopen(url, timeout=8) as response:
        body = response.read().decode()
    for line in body.splitlines():
        if line.startswith("probe_success "):
            return float(line.split()[-1]), body
    raise AssertionError(f"probe_success missing for {module} {target}: {body}")


def main():
    work = Path(os.environ.get("TMPDIR", "/tmp")) / f"vfo72-blackbox-{os.getpid()}"
    work.mkdir()
    cfg = yaml.safe_load((OVERLAY / "blackbox-values.yaml").read_text())["config"]
    for name in ("valid", "empty", "wrong", "nxdomain"):
        mod = json.loads(json.dumps(cfg["modules"]["dns_resolve_grafana"]))
        mod["dns"]["query_name"] = name + ".test"
        cfg["modules"]["test_dns_" + name] = mod
    config = work / "blackbox.yaml"
    config.write_text(yaml.safe_dump({"modules": cfg["modules"]}))
    subprocess.run([BIN, "--config.check", f"--config.file={config}"], check=True,
                   stdout=subprocess.DEVNULL)
    dns = DNS()
    dns.start()
    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    exporter_port = 19115
    proc = subprocess.Popen([BIN, f"--config.file={config}",
                             f"--web.listen-address=127.0.0.1:{exporter_port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{exporter_port}/metrics", timeout=0.2).close()
                break
            except Exception:
                time.sleep(0.25)
        else:
            raise RuntimeError("blackbox exporter did not start")

        checks = [
            ("DNS valid A answer", "test_dns_valid", f"127.0.0.1:{dns.port}", 1),
            ("DNS NOERROR empty answer fails", "test_dns_empty", f"127.0.0.1:{dns.port}", 0),
            ("DNS wrong CNAME answer fails", "test_dns_wrong", f"127.0.0.1:{dns.port}", 0),
            ("DNS NXDOMAIN fails", "test_dns_nxdomain", f"127.0.0.1:{dns.port}", 0),
            ("HTTP direct health endpoint passes", "http_2xx", f"http://127.0.0.1:{web.server_port}/health", 1),
            ("HTTP login redirect fails", "http_2xx", f"http://127.0.0.1:{web.server_port}/redirect", 0),
            ("HTTP 200 login body fails", "http_2xx", f"http://127.0.0.1:{web.server_port}/login", 0),
        ]
        failed = []
        for label, module, target, expected in checks:
            actual, details = probe(exporter_port, module, target)
            passed = actual == expected
            print(("PASS" if passed else "FAIL"), label, f"probe_success={actual:g}")
            if not passed:
                print(details)
                failed.append(label)
        if failed:
            raise SystemExit("failed checks: " + ", ".join(failed))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        web.shutdown()
        dns.close()
        work.unlink(missing_ok=True) if work.is_file() else None
        import shutil
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
