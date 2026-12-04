#!/usr/bin/env python3
"""Synthetic syslog pipeline test for VFO-72 (no live devices required).

Runs the staged Alloy syslog config against a local Loki-push capture and
asserts normalization: severity names, trusted device identity mapping,
unknown-source collapse, timestamp handling, and label hygiene.

Requires: ALLOY_BIN=/path/to/alloy (any Alloy >= 1.7 with loki.source.syslog
relabel_rules). Python deps: cramjam (snappy).
"""
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import cramjam

HERE = Path(__file__).resolve().parent
OVERLAY = HERE.parent / "overlays" / "management"
ALLOY_BIN = os.environ.get("ALLOY_BIN")
if not ALLOY_BIN:
    sys.exit("set ALLOY_BIN to an Alloy binary")

pushes = []


class Capture(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        pushes.append(self.rfile.read(n))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


def desnap(data):
    if data[:4] == bytes([0xFF, 0x06, 0, 0]) + b"sNaPpY":
        out = bytearray()
        i = 4
        while i < len(data):
            t = data[i]
            ln = int.from_bytes(data[i + 1:i + 4], "little")
            if t == 0x00:
                out += data[i + 4:i + 4 + ln]
            elif t == 0x01:
                out += bytes(cramjam.snappy.decompress_raw(data[i + 4:i + 4 + ln]))
            else:
                raise ValueError(hex(t))
            i += 4 + ln
        return bytes(out)
    return bytes(cramjam.snappy.decompress_raw(data))


def rv(b, i):
    v = s = 0
    while True:
        x = b[i]
        i += 1
        v |= (x & 0x7F) << s
        s += 7
        if not x & 0x80:
            return v, i


def fields(b):
    i = 0
    while i < len(b):
        k, i = rv(b, i)
        wt, fn = k & 7, k >> 3
        if wt == 2:
            ln, i = rv(b, i)
            yield fn, b[i:i + ln]
            i += ln
        elif wt == 0:
            v, i = rv(b, i)
            yield fn, v
        else:
            raise ValueError(f"wiretype {wt}")


def decode_all():
    entries = []
    for blob in pushes:
        wr = desnap(blob)
        for _, stream in fields(wr):
            labels = ""
            for f2, p2 in fields(stream):
                if f2 == 1:
                    labels = p2.decode()
                elif f2 == 2:
                    ts = line = None
                    md = []
                    for f3, p3 in fields(p2):
                        if f3 == 1:
                            ts = next(v for f, v in fields(p3) if f == 1)
                        elif f3 == 2:
                            line = p3.decode()
                        elif f3 == 3:
                            kv = [p4.decode() for _, p4 in fields(p3)]
                            md.append(kv)
                    entries.append((labels, ts, line, md))
    return entries


def main():
    work = Path("/tmp/vfo72-syslog-test")
    work.mkdir(exist_ok=True)
    cfg = (OVERLAY / "alloy-syslog-values.yaml").read_text()
    river = cfg.split("content: |\n", 1)[1]
    river = "\n".join(l[6:] if l.startswith("      ") else l for l in river.splitlines())
    river = (river
             .replace("0.0.0.0:60514", "127.0.0.1:16514")
             .replace("0.0.0.0:60614", "127.0.0.1:16614")
             .replace("http://loki.loki.svc.cluster.local:3100/loki/api/v1/push",
                      "http://127.0.0.1:13100/loki/api/v1/push"))
    (work / "test.alloy").write_text(river)

    srv = http.server.HTTPServer(("127.0.0.1", 13100), Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    proc = subprocess.Popen(
        [ALLOY_BIN, "run", "--storage.path", str(work / "data"),
         "--server.http.listen-addr=127.0.0.1:12346", str(work / "test.alloy")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(30):
            try:
                socket.create_connection(("127.0.0.1", 12346), 1).close()
                break
            except OSError:
                time.sleep(0.5)
        else:
            sys.exit("alloy did not start")

        msgs = [
            ("tcp", 16514, b"<34>Dec  3 23:50:00 udm.home DHCP: lease given 10.1.0.99\n"),
            ("tcp", 16614, b"<13>1 2026-12-03T12:00:00.123Z USW-Pro-Max-48 - - - - PoE budget ok\n"),
            ("tcp", 16614, b"<14>1 2026-12-03T12:00:05Z spoofed-host - - - - forged line\n"),
            ("udp", 16514, b"<11>Dec  3 12:00:10 mikrotik-crs305 system: reboot scheduled\n"),
        ]
        for proto, port, m in msgs:
            if proto == "tcp":
                s = socket.create_connection(("127.0.0.1", port))
                s.sendall(m)
                s.close()
            else:
                u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                u.sendto(m, ("127.0.0.1", port))
            time.sleep(0.5)
        deadline = time.time() + 15
        while len(pushes) < 4 and time.time() < deadline:
            time.sleep(0.5)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        srv.shutdown()

    entries = decode_all()
    failures = []

    def check(name, cond):
        print(("PASS" if cond else "FAIL"), name)
        if not cond:
            failures.append(name)

    check("four synthetic events reached the Loki push sink", len(entries) >= 4)

    def labels_for(line):
        for labels, _, l, _ in entries:
            if l == line:
                return {k: v.strip('"') for k, v in
                        (kv.split("=", 1) for kv in
                         labels.strip("{}").split(", "))}
        return {}

    gw = labels_for("lease given 10.1.0.99")
    check("RFC3164 gateway event mapped to device=unifi-gateway",
          gw.get("device") == "unifi-gateway")
    check("RFC3164 severity normalized (PRI 34 -> critical)",
          gw.get("severity") == "critical")
    check("static low-cardinality labels present",
          gw.get("service") == "syslog" and gw.get("cluster") == "management"
          and gw.get("environment") == "lab")

    sw = labels_for("PoE budget ok")
    check("RFC5424 switch event mapped to device=unifi-core-switch",
          sw.get("device") == "unifi-core-switch")
    check("RFC5424 severity normalized (PRI 13 -> notice)",
          sw.get("severity") == "notice")

    sp = labels_for("forged line")
    check("unmapped hostname collapses to device=unknown",
          sp.get("device") == "unknown")

    mt = labels_for("reboot scheduled")
    check("RFC3164 UDP storage-switch event mapped",
          mt.get("device") == "mikrotik-storage-switch")
    check("RFC3164 severity normalized (PRI 11 -> error)",
          mt.get("severity") == "error")

    rfc5424 = [e for e in entries if e[2] == "PoE budget ok"]
    check("RFC5424 incoming timestamp preserved (event time)",
          rfc5424 and rfc5424[0][1] == 1796299200)

    all_labels = " ".join(l for l, _, _, _ in entries)
    check("no high-cardinality syslog labels remain indexed",
          not any(k in all_labels for k in ('host="', 'procid="', 'appname="', 'tag="')))
    md_blob = json.dumps([md for _, _, _, md in entries])
    check("device details moved to structured metadata",
          "syslog_host" in md_blob)
    check("no credentials in any pushed line",
          "password" not in md_blob.lower()
          and "password" not in all_labels.lower())

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
