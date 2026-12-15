#!/usr/bin/env python3
"""Prove rendered target relabels on real Prometheus up and scrape series.

A loopback HTTP stub represents the exporter; no SNMP/device requests occur.
The fixture translates the ServiceMonitor endpoints' relabel fields only.
Operator discovery and Cilium enforcement remain live gates.
"""
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import yaml


class Exporter(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        query = urllib.parse.urlsplit(self.path)
        target = urllib.parse.parse_qs(query.query).get("target", [""])[0]
        code = 503 if target == "10.1.0.1" else 200
        body = b"sysUpTime 90000\n" if target else b"go_goroutines 2\n"
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def relabel(items):
    names = {"targetLabel": "target_label", "sourceLabels": "source_labels"}
    return [{names.get(k, k): v for k, v in r.items()} for r in items]


def query(port, expr):
    url = f"http://127.0.0.1:{port}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=1) as response:
        return json.load(response)["data"]["result"]


def main():
    docs = [d for d in yaml.safe_load_all(Path(sys.argv[1]).read_text()) if d]
    monitors = [d for d in docs if d["kind"] == "ServiceMonitor"]
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Exporter)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="vfo72-prometheus-") as temp:
        root = Path(temp)
        scrapes = []
        for sm in monitors:
            ep = sm["spec"]["endpoints"][0]
            scrapes.append({
                "job_name": sm["metadata"]["name"],
                "scrape_interval": "1s", "scrape_timeout": "800ms",
                "metrics_path": ep["path"], "params": ep.get("params", {}),
                "honor_labels": ep.get("honorLabels", False),
                "static_configs": [{"targets": [f"127.0.0.1:{httpd.server_port}"],
                    "labels": {"namespace": "prom", "job": "prometheus-snmp-exporter"}}],
                "relabel_configs": relabel(ep.get("relabelings", [])),
                "metric_relabel_configs": relabel(ep.get("metricRelabelings", [])),
            })
        config = root / "prometheus.yaml"
        config.write_text(yaml.safe_dump({"scrape_configs": scrapes}))
        with (root / "log").open("w") as log:
            process = subprocess.Popen([os.environ["PROMETHEUS_BIN"], f"--config.file={config}",
                f"--storage.tsdb.path={root / 'db'}", f"--web.listen-address=127.0.0.1:{port}"],
                stdout=log, stderr=log)
            try:
                for _ in range(80):
                    if process.poll() is not None:
                        raise RuntimeError((root / "log").read_text()[-3000:])
                    try:
                        up = query(port, "up")
                        if len(up) == 4:
                            break
                    except (OSError, KeyError):
                        pass
                    time.sleep(0.25)
                else:
                    raise AssertionError("did not receive all four distinct scrape targets")
                by_device = {x["metric"].get("device"): x for x in up}
                expected = {"unifi-gateway": "10.1.0.1", "unifi-core-switch": "10.1.0.147",
                            "mikrotik-storage-switch": "10.1.0.254"}
                assert set(by_device) == set(expected) | {None}, up
                for device, address in expected.items():
                    series = by_device[device]
                    assert series["metric"]["instance"] == address
                    assert series["metric"]["job"] == "snmp-devices"
                    assert float(series["value"][1]) == (0 if device == "unifi-gateway" else 1)
                assert by_device[None]["metric"]["job"] == "prometheus-snmp-exporter"
                assert float(by_device[None]["value"][1]) == 1
                timings = query(port, 'scrape_duration_seconds{job="snmp-devices"}')
                assert {x["metric"]["device"] for x in timings} == set(expected)
                print("PASS real Prometheus keeps three device up/scrape identities and independent self-health")
            finally:
                process.terminate()
                process.wait(timeout=10)
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    main()
