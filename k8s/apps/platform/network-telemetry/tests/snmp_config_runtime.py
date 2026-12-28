#!/usr/bin/env python3
"""Exercise real Go templates and the pinned snmp_exporter, no device access."""
import copy
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

BIN = os.environ.get("SNMP_EXPORTER_BIN")
if not BIN:
    raise SystemExit("set SNMP_EXPORTER_BIN to the pinned snmp_exporter binary")
HELM = os.environ.get("HELM", "helm")
ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "prometheus-snmp-exporter/overlays/management/external-secret.yaml"
external = yaml.safe_load(SOURCE.read_text())
spec = importlib.util.spec_from_file_location("authpriv", ROOT / "prometheus-snmp-exporter/staged/compose_authpriv.py")
sys.dont_write_bytecode = True
authpriv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authpriv)


def render(chart, template, fields):
    values = chart / "values.yaml"
    values.write_text(yaml.safe_dump({"snmp": template, "input": fields}))
    result = subprocess.run([HELM, "template", "fixture", str(chart)], capture_output=True, text=True)
    if result.returncode:
        return None, result.stderr
    return yaml.safe_load(result.stdout)["data"]["snmp.yml"], ""


def load_config(root, content):
    config = root / "snmp.yml"
    config.write_text(content)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen([BIN, f"--config.file={config}", f"--web.listen-address=127.0.0.1:{port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=0.3) as response:
                    assert "go_goroutines" in response.read().decode()
                return
            except (OSError, AssertionError):
                if proc.poll() is not None:
                    raise RuntimeError("pinned exporter rejected synthetic config: " + proc.stderr.read())
                time.sleep(0.25)
        raise RuntimeError("snmp_exporter did not start")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        proc.stderr.close()


with tempfile.TemporaryDirectory(prefix="vfo72-snmp-config-") as temp:
    root = Path(temp)
    chart = root / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: fixture\nversion: 0.1.0\n")
    (chart / "templates/config.yaml").write_text('''apiVersion: v1
kind: ConfigMap
metadata:
  name: fixture
data:
  snmp.yml: |
    {{- tpl .Values.snmp .Values.input | nindent 4 }}
''')
    # Helm evaluates the same Go-template/Sprig functions, not a Python
    # reimplementation. Live ESO reconciliation remains an activation gate.
    fields = {"community": 'special "quote" \\ slash'}
    template = external["spec"]["target"]["template"]["data"]["snmp.yml"]
    rendered, error = render(chart, template, fields)
    assert rendered, error
    parsed = yaml.safe_load(rendered)
    assert parsed["auths"]["lab-v2c"]["community"] == fields["community"]
    assert set(parsed["auths"]) == {"lab-v2c"}
    assert {d["secretKey"] for d in external["spec"]["data"]} == {"community"}
    load_config(root, rendered)
    print("PASS v2c renders and loads with only its community credential")
    for value in ("bad\ncommunity", "bad\rcommunity"):
        rendered, error = render(chart, template, {"community": value})
        assert rendered is None and "SNMP community must not contain CR or LF" in error
    print("PASS actual Go template rejects CR/LF community input")
    v3 = authpriv.compose([copy.deepcopy(external)])[0]
    fields.update(v3_username='user"name', v3_auth_password='synthetic-auth\\password',
                  v3_priv_password='synthetic-privacy"password')
    rendered, error = render(chart, v3["spec"]["target"]["template"]["data"]["snmp.yml"], fields)
    assert rendered, error
    parsed = yaml.safe_load(rendered)
    profile = parsed["auths"]["lab-v3-authpriv"]
    assert profile["version"] == 3 and profile["security_level"] == "authPriv"
    assert profile["password"] == fields["v3_auth_password"]
    assert profile["priv_password"] == fields["v3_priv_password"]
    load_config(root, rendered)
    print("PASS optional authPriv composition renders and loads with escaped credentials")
