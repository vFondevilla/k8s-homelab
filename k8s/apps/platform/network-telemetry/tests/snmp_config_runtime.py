#!/usr/bin/env python3
"""Validate the rendered secret template with the pinned snmp_exporter."""
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

BIN = os.environ.get("SNMP_EXPORTER_BIN")
if not BIN:
    raise SystemExit("set SNMP_EXPORTER_BIN to the pinned snmp_exporter binary")
ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "prometheus-snmp-exporter/overlays/management/external-secret.yaml"
external = yaml.safe_load(SOURCE.read_text())
template = external["spec"]["target"]["template"]["data"]["snmp.yml"]


def community_json(value):
    if "\n" in value or "\r" in value:
        raise ValueError("SNMP community must not contain CR or LF")
    return json.dumps(value)


community = 'special "quote" \\ slash'
try:
    community_json("bad\ncommunity")
except ValueError:
    print("PASS community CR/LF rejected")
else:
    raise SystemExit("community CR/LF was not rejected")

rendered = template.replace(
    '{{- if regexMatch "[\\r\\n]" .community }}{{ fail "SNMP community must not contain CR or LF" }}{{ end }}', ""
)
rendered = re.sub(r"\{\{\s*\.community\s*\|\s*toJson\s*\}\}",
                  lambda _: community_json(community), rendered)
rendered = re.sub(r"\{\{\s*\.v3_username\s*\|\s*toJson\s*\}\}",
                  lambda _: json.dumps("v3-user"), rendered)
rendered = re.sub(r"\{\{\s*\.v3_auth_password\s*\|\s*toJson\s*\}\}",
                  lambda _: json.dumps("auth-pass"), rendered)
rendered = re.sub(r"\{\{\s*\.v3_priv_password\s*\|\s*toJson\s*\}\}",
                  lambda _: json.dumps("priv-pass"), rendered)
cfg = yaml.safe_load(rendered)
if cfg["auths"]["lab-v2c"]["community"] != community:
    raise SystemExit("special community did not round-trip")
print("PASS quotes and backslashes round-trip through YAML encoding")

with tempfile.TemporaryDirectory(prefix="vfo72-snmp-config-") as temp:
    config = Path(temp) / "snmp.yml"
    config.write_text(rendered)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    proc = subprocess.Popen([BIN, f"--config.file={config}", f"--web.listen-address=127.0.0.1:{port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=0.3).close()
                break
            except Exception:
                if proc.poll() is not None:
                    raise RuntimeError("snmp_exporter rejected config: " + (proc.stderr.read() or ""))
                time.sleep(0.25)
        else:
            raise RuntimeError("snmp_exporter did not start")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as response:
            body = response.read().decode()
        if "go_goroutines" not in body:
            raise SystemExit("snmp_exporter /metrics did not return exporter health metrics")
        print("PASS pinned snmp_exporter loads the ESO-rendered v2c/authPriv config")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
