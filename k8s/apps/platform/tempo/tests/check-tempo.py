"""Offline manifest and contract checks for the Tempo component (VFO-67).

No cluster, network or binaries required. Run:
    python3 k8s/apps/platform/tempo/tests/check-tempo.py
"""

import json
import os
import pathlib
import re
import sys

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required")

ROOT = pathlib.Path(__file__).resolve().parents[5]
COMPONENT = ROOT / "k8s/apps/platform/tempo"
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


values = yaml.safe_load((COMPONENT / "overlays/management/values.yaml").read_text())
config = yaml.safe_load(values["config"])

# Pinned chart and image.
kust = yaml.safe_load((COMPONENT / "overlays/management/kustomization.yaml").read_text())
chart = next(c for c in kust["helmCharts"] if c["name"] == "tempo")
check(chart["version"] == "1.24.4", "chart must stay pinned to tempo 1.24.4")
check(chart["repo"] == "https://grafana.github.io/helm-charts", "chart repo must be the official grafana repo")
check(values["tempo"]["tag"] == "2.9.0", "image tag must stay pinned to 2.9.0")
check(values["tempo"]["repository"] == "grafana/tempo", "unexpected tempo image repository")
check(values["replicas"] == 1, "monolithic single instance requires replicas: 1")

# Monolithic, no Kafka, no metrics generator, no usage reporting.
check("metrics_generator" not in config, "metrics_generator must stay absent (no span-derived metrics)")
check("kafka" not in json.dumps(config).lower(), "no Kafka in a monolithic deployment")
check(config["usage_report"]["reporting_enabled"] is False, "usage reporting must be disabled")
check(config["multitenancy_enabled"] is False, "multitenancy must stay disabled")

# Receivers: OTLP only in the actual Tempo config.
receivers = config["distributor"]["receivers"]
check(set(receivers) == {"otlp"}, f"tempo config receivers must be OTLP only, got {sorted(receivers)}")
otlp = receivers["otlp"]["protocols"]
check(otlp["grpc"]["endpoint"].endswith(":4317"), "OTLP gRPC must listen on 4317")
check(otlp["http"]["endpoint"].endswith(":4318"), "OTLP HTTP must listen on 4318")

# Garage S3 contract (VFO-64): path-style, region, bucket, plaintext internal HTTP.
s3 = config["storage"]["trace"]["s3"]
check(config["storage"]["trace"]["backend"] == "s3", "trace backend must be s3")
check(s3["endpoint"] == "garage.garage.svc:3900", "S3 endpoint must be garage.garage.svc:3900")
check(s3["bucket"] == "tempo-blocks", "bucket must be tempo-blocks")
check(s3["region"] == "us-east-1", "region must be us-east-1")
check(s3["insecure"] is True, "in-cluster S3 is plaintext HTTP")
check(s3["forcepathstyle"] is True, "Garage requires path-style")
check(s3["access_key"] == "${TEMPO_S3_ACCESS_KEY_ID}", "access key must be an env placeholder")
check(s3["secret_key"] == "${TEMPO_S3_SECRET_ACCESS_KEY}", "secret key must be an env placeholder")
check("sse" not in s3, "Garage has no SSE-S3/SSE-KMS; do not configure it")
check(values["tempo"]["extraArgs"].get("config.expand-env") == "true", "expand-env must be enabled")
env_names = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in values["tempo"]["extraEnv"]}
check(env_names.get("TEMPO_S3_ACCESS_KEY_ID", {}).get("name") == "garage-key-tempo", "access key must come from garage-key-tempo")
check(env_names.get("TEMPO_S3_SECRET_ACCESS_KEY", {}).get("name") == "garage-key-tempo", "secret key must come from garage-key-tempo")

# Retention: seven days, owned by Tempo, kept in sync with the chart knob.
check(config["compactor"]["compaction"]["block_retention"] == "168h", "block retention must be 168h")
check(values["tempo"]["retention"] == "168h", "chart retention knob must match the config")

# Explicit size limits (schema of the pinned 2.9.0 build).
check(config["overrides"]["defaults"]["global"]["max_bytes_per_trace"] == 5242880, "max_bytes_per_trace must be explicit")
check(config["distributor"]["max_attribute_bytes"] == 2048, "attribute size cap must be explicit")
check("ingestion" in config["overrides"]["defaults"], "ingestion rate limits must be explicit")
check(config["overrides"]["per_tenant_override_config"] == "/conf/overrides.yaml", "per-tenant override file must be the chart-managed one")

# Persistent WAL on the truenas-iscsi class; no bucket TTL assumption here.
check(config["storage"]["trace"]["wal"]["path"] == "/var/tempo/wal", "WAL must live under /var/tempo (PVC mount)")
persistence = values["persistence"]
check(persistence["enabled"] is True, "persistence must be enabled for the WAL")
check(persistence["storageClassName"] == "truenas-iscsi", "WAL must use truenas-iscsi")
check("size" in persistence["resources"] if isinstance(persistence.get("resources"), dict) else "size" in persistence, "provisional PVC size must be explicit")

# Secrets hygiene: ExternalSecret references only.
es = yaml.safe_load((COMPONENT / "base/external-secret.yaml").read_text())
check(es["metadata"]["namespace"] == "tempo", "ExternalSecret must be namespace-local to tempo")
check(es["spec"]["secretStoreRef"]["name"] == "1password", "must use the 1password ClusterSecretStore")
refs = [(d["secretKey"], d["remoteRef"]["key"], d["remoteRef"]["property"]) for d in es["spec"]["data"]]
check(("accessKeyId", "garage-key-tempo", "username") in refs, "accessKeyId must map from garage-key-tempo.username")
check(("secretAccessKey", "garage-key-tempo", "password") in refs, "secretAccessKey must map from garage-key-tempo.password")
check("value" not in json.dumps(es), "ExternalSecret must not contain literal values")

# ServiceMonitor targets the metrics port the chart actually renders.
sm = yaml.safe_load((COMPONENT / "overlays/management/servicemonitor.yaml").read_text())
check(sm["spec"]["endpoints"][0]["port"] == "tempo-prom-metrics", "ServiceMonitor must scrape tempo-prom-metrics")
check(values["serviceMonitor"]["enabled"] is False, "chart ServiceMonitor must stay off (phantom jaeger-metrics endpoint)")
check(values["tempoQuery"]["enabled"] is False, "tempo-query sidecar must stay disabled; query API is internal")
check(values["networkPolicy"]["enabled"] is False, "network policy stays staged until live labels are verified")

# Registration must remain staged: patch exists, ApplicationSet untouched.
patch = json.loads((COMPONENT / "registration/applicationset-tempo.patch.json").read_text())
check(patch[0]["value"]["path"] == "k8s/apps/platform/tempo/overlays/management", "registration patch path mismatch")
appset = (ROOT / "k8s/argocd/applicationsets/management/apps-control-plane.yaml").read_text()
check("tempo/overlays/management" not in appset, "tempo must NOT be registered in the live ApplicationSet yet")

# When supplied, verify key identities from the complete Helm/Kustomize output.
rendered_path = os.environ.get("RENDERED_MANIFEST")
if rendered_path:
    rendered = [d for d in yaml.safe_load_all(pathlib.Path(rendered_path).read_text()) if d]
    rendered_service = next(d for d in rendered if d.get("kind") == "Service" and d.get("metadata", {}).get("name") == "tempo")
    ports = {(p["name"], p["port"]) for p in rendered_service["spec"]["ports"]}
    check(ports == {("tempo-prom-metrics", 3200), ("grpc-tempo-otlp", 4317), ("tempo-otlp-http", 4318)}, f"rendered Service ports mismatch: {ports}")
    check(rendered_service["spec"]["selector"] == {"app.kubernetes.io/instance": "tempo", "app.kubernetes.io/name": "tempo"}, "rendered Tempo Service selector mismatch")
    sts = next(d for d in rendered if d.get("kind") == "StatefulSet" and d.get("metadata", {}).get("name") == "tempo")
    check(sts["spec"]["replicas"] == 1, "rendered StatefulSet must have one replica")
    pvc = sts["spec"]["volumeClaimTemplates"][0]["spec"]
    check(pvc["storageClassName"] == "truenas-iscsi" and pvc["resources"]["requests"]["storage"] == "20Gi", "rendered WAL claim identity/size mismatch")
    cm = next(d for d in rendered if d.get("kind") == "ConfigMap" and d.get("metadata", {}).get("name") == "tempo")
    rendered_config = yaml.safe_load(cm["data"]["tempo.yaml"])
    check(rendered_config == config, "rendered Tempo config differs from explicit values config")

# No generated artifacts committed.
for path in COMPONENT.rglob("__pycache__"):
    failures.append(f"generated directory committed: {path}")
for path in COMPONENT.rglob("*.pyc"):
    failures.append(f"generated file committed: {path}")

if failures:
    print("FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("all offline tempo manifest checks passed")
