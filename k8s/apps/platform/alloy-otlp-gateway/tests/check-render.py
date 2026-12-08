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

assert sorted(by_kind) == ["ConfigMap", "Deployment", "NetworkPolicy", "Service", "ServiceAccount", "ServiceMonitor"], sorted(by_kind)

# --- PR39 Management Service contract ---------------------------------------
svc = by_kind["Service"][0]
assert svc["metadata"]["name"] == "alloy-otlp-gateway"
assert svc["metadata"]["namespace"] == "alloy"
service_ports = svc["spec"]["ports"]
assert len({p["name"] for p in service_ports}) == len(service_ports), "duplicate Service port name"
assert len({(p["port"], p.get("protocol", "TCP")) for p in service_ports}) == len(service_ports), "duplicate Service port"
ports = {p["port"] for p in service_ports}
assert ports == {4317, 4318, 4348, 4358, 12345}, ports
ingress = next(p for p in by_kind["NetworkPolicy"] if "Ingress" in p["spec"]["policyTypes"])
accepted = {port["port"] for rule in ingress["spec"]["ingress"] for port in rule["ports"]}
assert accepted == ports
otlp = next(rule for rule in ingress["spec"]["ingress"] if any(p["port"] == 4318 for p in rule["ports"]))
assert otlp["from"] == [{
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "observability-preflight"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "otel-core-canary"}},
}]
host_route = next(rule for rule in ingress["spec"]["ingress"] if any(p["port"] == 4348 for p in rule["ports"]))
assert host_route["ports"] == [{"port": 4348, "protocol": "TCP"}]
assert host_route["from"] == [{
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "observability-ingress"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "telemetry-proxy"}},
}]
# VFO-15: the Hermes LAN traces receiver is reachable only from the
# authenticated telemetry proxy, and the LiteLLM OTel canary only from its
# exact pods on the traces port. Neither rule may widen another receiver.
hermes_route = next(rule for rule in ingress["spec"]["ingress"] if any(p["port"] == 4358 for p in rule["ports"]))
assert hermes_route["ports"] == [{"port": 4358, "protocol": "TCP"}]
assert hermes_route["from"] == [{
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "observability-ingress"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "telemetry-proxy"}},
}]
canary_routes = [rule for rule in ingress["spec"]["ingress"]
                 if any(p["port"] == 4318 for p in rule["ports"])]
assert len(canary_routes) == 2, canary_routes
canary_rule = next(rule for rule in canary_routes
                   if rule["from"][0].get("namespaceSelector", {}).get("matchLabels", {}).get(
                       "kubernetes.io/metadata.name") == "litellm")
assert canary_rule["ports"] == [{"port": 4318, "protocol": "TCP"}]
assert canary_rule["from"] == [{
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "litellm"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "litellm-trace-canary"}},
}]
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
container_ports = container["ports"]
assert len({p["name"] for p in container_ports}) == len(container_ports), "duplicate container port name"
assert all(len(p["name"]) <= 15 for p in container_ports), "container port name exceeds Kubernetes 15-character limit"
assert container["resources"]["limits"]["memory"], "memory limit required"
runtime = next(m for m in container["volumeMounts"] if m["mountPath"] == "/tmp/alloy")
assert any(v["name"] == runtime["name"] and "emptyDir" in v for v in dep["spec"]["template"]["spec"]["volumes"])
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

# Trusted source routing and bounded exporter age policy.
for source, port in (("tenant_fixture_a", "4328"), ("standalone_linux_fixture", "4338")):
    assert f'otelcol.receiver.otlp "{source}"' in config
    assert f'endpoint = "0.0.0.0:{port}"' in config
    assert f'otelcol.processor.transform.identity_{source}.input' in config
assert config.index("otelcol.processor.transform.identity_tenant_fixture_a.input") < config.index("otelcol.processor.batch.main.input")
assert "linux-fixture" in config and "host.name" in config
assert "delete_key(attributes" in config and "k8s.cluster.name" in config
# VFO-15 Hermes agent route: dedicated traces-only receiver with a forced
# identity. The receiver output must connect traces only (no metrics/logs
# pipeline), and the identity must overwrite host/service names and remove
# cluster keys so a sender cannot spoof another source.
assert 'otelcol.receiver.otlp "hermes_agent"' in config
assert 'endpoint = "0.0.0.0:4358"' in config
assert "identity_hermes_agent.input" in config
assert 'traces = [otelcol.processor.transform.identity_hermes_agent.input]' in config
hermes_receiver = config.split('otelcol.receiver.otlp "hermes_agent" {', 1)[1].split("\n}\n", 1)[0]
assert "traces = [otelcol.processor.transform.identity_hermes_agent.input]" in hermes_receiver
assert "metrics =" not in hermes_receiver and "logs =" not in hermes_receiver
hermes_identity = config.split('otelcol.processor.transform "identity_hermes_agent" {', 1)[1]
hermes_identity = hermes_identity.split("\n}\n", 1)[0]
assert 'set(attributes[\\"host.name\\"], \\"hermes-agent\\")' in hermes_identity
assert 'set(attributes[\\"service.name\\"], \\"hermes-agent\\")' in hermes_identity
assert 'set(attributes[\\"deployment.environment.name\\"], \\"homelab\\")' in hermes_identity
assert 'delete_matching_keys(attributes, \\"^k8s[.].*\\")' in hermes_identity
assert "traces = [otelcol.processor.memory_limiter.main.input]" in hermes_identity.split("output {", 1)[1]
assert "metric_statements" not in hermes_identity and "log_statements" not in hermes_identity
# The codex-agent metrics receiver stays metrics-only and untouched.
assert 'traces = [otelcol.processor.transform.identity_codex_agent.input]' not in config
assert 'metrics = [otelcol.processor.transform.identity_codex_agent.input]' in config
assert 'context = "datapoint"' in config and 'keep_keys(attributes' in config
assert 'gen_ai.input.messages' in config or 'gen_ai.*(prompt|completion|messages' in config
assert 'timeout = "3s"' in config and 'max_elapsed_time = "10s"' in config
assert config.count('queue_size    = 1') == 3
assert config.count('num_consumers = 1') == 3

proxy_patch = pathlib.Path(__file__).resolve().parents[1] / "staged/proxy-compat/nginx-source-routing.conf"
proxy = proxy_patch.read_text()
assert 'limit_req_zone $http_x_verified_telemetry_source' in proxy and 'rate=1r/s' in proxy
assert 'default ""' in proxy and 'tenant_fixture_a otlp_tenant_fixture_a' in proxy
assert 'linux_fixture otlp_standalone_linux_fixture' in proxy
assert ':4328' in proxy and ':4338' in proxy
assert 'burst=4 nodelay' in proxy and 'return 403' in proxy and '429' in proxy
assert not re.search(r"(?i)(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*[\'\"]?[A-Za-z0-9+/._-]{12,}", proxy)

network_policy = pathlib.Path(__file__).resolve().parents[1] / "staged/networkpolicies/networkpolicy-gateway.yaml"
policies = list(yaml.safe_load_all(network_policy.read_text()))
proxy_ports = {p["port"] for rule in policies[0]["spec"]["ingress"] for p in rule["ports"]}
assert {4317, 4318, 4328, 4338, 4358, 12345} <= proxy_ports, proxy_ports
# VFO-15 rules are appended after the three original rules; the management
# overlay patches them by index.
staged_ingress = policies[0]["spec"]["ingress"]
assert [p["port"] for p in staged_ingress[3]["ports"]] == [4358]
assert [p["port"] for p in staged_ingress[4]["ports"]] == [4318]
assert staged_ingress[4]["from"][0]["podSelector"]["matchLabels"] == {
    "app.kubernetes.io/name": "litellm-trace-canary",
}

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
