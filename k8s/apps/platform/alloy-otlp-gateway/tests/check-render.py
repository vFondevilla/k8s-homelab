"""Render checks for the alloy-otlp-gateway component (VFO-68).

Usage: check-render.py <RENDERED_YAML> <ALLOY_BINARY>

Validates the rendered manifest against the PR39 Management Service contract
and re-validates the embedded Alloy configuration with the pinned executable,
including negative checks for malformed or unsupported configuration.
"""
import re
import subprocess
import sys
import tempfile
import pathlib

import yaml

rendered, alloy = sys.argv[1:3]
version = subprocess.check_output([alloy, "--version"], text=True)
assert "alloy, version v1.22.0" in version.splitlines()[0], version

docs = [d for d in yaml.safe_load_all(pathlib.Path(rendered).read_text()) if d]
by_kind = {}
for d in docs:
    by_kind.setdefault(d["kind"], []).append(d)

assert sorted(by_kind) == ["ConfigMap", "Deployment", "Service", "ServiceAccount", "ServiceMonitor"], sorted(by_kind)

# --- PR39 Management Service contract ---------------------------------------
svc = by_kind["Service"][0]
assert svc["metadata"]["name"] == "alloy-otlp-gateway"
assert svc["metadata"]["namespace"] == "alloy"
ports = {p["port"] for p in svc["spec"]["ports"]}
assert {4317, 4318} <= ports, ports
assert svc["spec"]["selector"] == {
    "app.kubernetes.io/name": "alloy",
    "app.kubernetes.io/instance": "alloy-otlp-gateway",
}, svc["spec"]["selector"]

dep = by_kind["Deployment"][0]
assert dep["metadata"]["namespace"] == "alloy"
labels = dep["spec"]["template"]["metadata"]["labels"]
assert labels["app.kubernetes.io/name"] == "alloy"
assert labels["app.kubernetes.io/instance"] == "alloy-otlp-gateway"
container = dep["spec"]["template"]["spec"]["containers"][0]
assert container["resources"]["limits"]["memory"], "memory limit required"
sc = container["securityContext"]
assert sc.get("readOnlyRootFilesystem") is True and sc.get("runAsNonRoot") is True

# No literal credentials anywhere in the render (namespace-local ESO refs only;
# this role needs none).
text = pathlib.Path(rendered).read_text()
assert not re.search(r"(?i)(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*['\"]?[A-Za-z0-9+/._-]{12,}", text), "literal credential-like value"
assert "ExternalSecret" not in text and "1password" not in text.lower()

# --- embedded Alloy configuration --------------------------------------------
config = by_kind["ConfigMap"][0]["data"]["config.alloy"]
assert "tempo.tempo.svc:4317" in config
assert "http://loki.loki.svc.cluster.local:3100/otlp/v1/logs" in config
assert "http://kube-prometheus-stack-prometheus.prom.svc:9090/api/v1/otlp/v1/metrics" in config
patterns = [line for line in config.splitlines() if "delete_matching_keys(" in line]
assert patterns, "redaction patterns missing"
for pat in patterns:
    assert "llm.payload" not in pat, \
        "opaque payload references must never be deleted"
code = "\n".join(l for l in config.splitlines() if not l.strip().startswith("//"))
for forbidden in ("file_storage", "prometheus.remote_write", "loki.source", "discovery.kubernetes"):
    assert forbidden not in code, f"gateway config must not contain {forbidden}"

def validate(content: str) -> tuple[int, str]:
    with tempfile.NamedTemporaryFile("w", suffix=".river", delete=False) as fh:
        fh.write(content)
        path = fh.name
    try:
        proc = subprocess.run([alloy, "validate", path], capture_output=True, text=True)
        return proc.returncode, proc.stderr
    finally:
        pathlib.Path(path).unlink()

code, err = validate(config)
assert code == 0, f"pinned alloy rejected the rendered config:\n{err}"

# Negative checks: the pinned executable must reject bad configuration.
negatives = {
    "malformed syntax": 'otelcol.receiver.otlp "x" { this is not river',
    "unsupported file_storage extension": 'file_storage "x" { directory = "/tmp" }\notelcol.receiver.otlp "x" { grpc { endpoint = "0.0.0.0:4317" } output { traces = [] } }',
    "experimental component at GA stability": 'prometheus.exporter.kafka "x" { brokers = ["b:9092"] }',
    "schema drift (removed attribute)": 'otelcol.receiver.otlp "x" { grpc { endpoint = "0.0.0.0:4317" max_recv_msg_size_mib = 4 } output { traces = [] } }',
}
for name, snippet in negatives.items():
    code, _ = validate(snippet)
    assert code != 0, f"pinned alloy unexpectedly accepted {name}"

print("PASS: render contract, embedded config validation, and negative checks")
