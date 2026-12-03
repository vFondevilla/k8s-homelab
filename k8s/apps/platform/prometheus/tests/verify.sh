#!/usr/bin/env bash
# VFO-65 source verification. Renders the management overlay with the pinned
# chart and validates the rendered resources against the pinned CRDs and the
# real Prometheus 3.1.0 promtool. No cluster access required.
#
# Usage (from the repository root):
#   KUSTOMIZE=/tmp/kustomize HELM=/tmp/linux-amd64/helm ./k8s/apps/platform/prometheus/tests/verify.sh
#
# promtool v3.1.0 is downloaded to $TMPDIR cache if PROMTOOL is not set.
set -euo pipefail

ROOT=$(git rev-parse --show-toplevel)
COMP="$ROOT/k8s/apps/platform/prometheus"
KUSTOMIZE=${KUSTOMIZE:-kustomize}
HELM=${HELM:-helm}
CHART_VERSION=68.4.5
PROM_VERSION=3.1.0
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }

command -v "$KUSTOMIZE" >/dev/null || fail "kustomize not found (set KUSTOMIZE)"
command -v "$HELM" >/dev/null || fail "helm not found (set HELM)"
command -v python3 >/dev/null || fail "python3 not found"

echo "== render management overlay =="
"$KUSTOMIZE" build --enable-helm "$COMP/overlays/management" > "$WORK/rendered.yaml"
ok "overlay rendered ($(grep -c '^kind:' "$WORK/rendered.yaml") documents)"

echo "== render staged migration (must render, must not be discovered) =="
"$KUSTOMIZE" build "$COMP/migration" > "$WORK/migration.yaml"
ok "migration manifests render"
if grep -rn "migration" "$ROOT/k8s/argocd" >/dev/null; then
  fail "staged migration directory must not be referenced under k8s/argocd"
fi
ok "staged migration is not referenced by any Argo path"

if command -v promtool >/dev/null; then
  PROMTOOL=promtool
elif [ -n "${PROMTOOL:-}" ]; then
  :
else
  curl -fsSL -o "$WORK/prom.tar.gz" \
    "https://github.com/prometheus/prometheus/releases/download/v${PROM_VERSION}/prometheus-${PROM_VERSION}.linux-amd64.tar.gz"
  tar xzf "$WORK/prom.tar.gz" -C "$WORK"
  PROMTOOL="$WORK/prometheus-${PROM_VERSION}.linux-amd64/promtool"
fi
"$PROMTOOL" --version >/dev/null

echo "== validate rendered resources =="
PROMTOOL="$PROMTOOL" WORK="$WORK" CHART_VERSION="$CHART_VERSION" COMP="$COMP" python3 - "$WORK" <<'PYEOF'
import os, re, subprocess, sys, urllib.request
import yaml

work = sys.argv[1]
docs = [d for d in yaml.safe_load_all(open(f"{work}/rendered.yaml")) if d]
proms = [d for d in docs if d.get("kind") == "Prometheus"]
assert len(proms) == 1, f"expected 1 Prometheus CR, got {len(proms)}"
spec = proms[0]["spec"]
meta = proms[0]["metadata"]

def check(cond, msg):
    assert cond, "FAIL: " + msg
    print("ok:", msg)

check(meta["namespace"] == "prom", "Prometheus CR is in namespace prom")
check(proms[0]["metadata"]["labels"]["app.kubernetes.io/instance"] == "kube-prometheus-stack",
      "release identity kube-prometheus-stack preserved")
check(spec["retention"] == "30d", "retention is 30d")
# Receivers must NOT be active: VFO-65 activates them only after VFO-63
# verification (PR39 coordination). Guard against accidental activation.
for forbidden in ("enableRemoteWriteReceiver", "enableOTLPReceiver", "otlp", "additionalConfig"):
    check(forbidden not in spec, f"receiver field {forbidden} not active")
check(spec.get("tsdb", {}).get("outOfOrderTimeWindow", "0s") == "0s",
      "out-of-order window not active (chart default 0s)")

# Staged activation fragment exists and carries the deliberate config.
frag_path = os.environ["COMP"] + "/migration/stage-c-receiver-activation.yaml"
frag = open(frag_path).read()
check("enableOTLPReceiver: true" in frag and "enableRemoteWriteReceiver: true" in frag,
      "stage C fragment carries receiver activation")
check("outOfOrderTimeWindow: 1h" in frag, "stage C fragment carries the 1h replay window")
check("alloy-otlp-gateway.alloy.svc" in frag and "4317" in frag and "4318" in frag,
      "stage C fragment records the PR39 gateway contract")
promote = set(re.findall(r"^\s*#\s+- (\S+)$", frag, re.M))
check({"service.name", "k8s.cluster.name", "host.name"} <= promote, "deliberate resource attributes promoted (staged)")
check(not any("." in x and x.count(".") > 2 for x in promote), "promotion list stays low-cardinality")
vct = spec["storage"]["volumeClaimTemplate"]["spec"]
check(vct["storageClassName"] == "nfs-csi",
      "active storage still nfs-csi (migration must not activate by merge)")
check(vct["resources"]["requests"]["storage"] == "200Gi", "starting capacity 200Gi")
check("retentionSize" not in spec, "no size-based retention: deletion stays time-based")

# Grafana identity guards
grs = [d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-grafana")]
check(len(grs) == 1, "single Grafana deployment")
genv = {e["name"]: e.get("value") for c in grs[0]["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])}
check("GF_SECURITY_ADMIN_PASSWORD__FILE" in genv or "GF_SECURITY_ADMIN_PASSWORD" in genv,
      "Grafana admin credential stays sourced from the existing secret")
pvcs = [d for d in docs if d.get("kind") == "PersistentVolumeClaim" and d["metadata"]["name"].endswith("-grafana")]
check(pvcs and pvcs[0]["spec"].get("volumeName") == "grafana-pv",
      "Grafana PVC still bound to grafana-pv (no silent storage move)")

# PrometheusRule validation with the real promtool
rules = [d for d in docs if d.get("kind") == "PrometheusRule"]
names = {r["metadata"]["name"] for r in rules}
check("prometheus-storage-guardrails" in names, "storage guardrail rules present")
for r in rules:
    path = f"{work}/rule-{r['metadata']['name']}.yaml"
    with open(path, "w") as f:
        yaml.safe_dump({"groups": r["spec"]["groups"]}, f)
    subprocess.run([os.environ["PROMTOOL"], "check", "rules", path], check=True,
                   stdout=subprocess.DEVNULL)
    print("ok: promtool check rules:", r["metadata"]["name"])

# Migration manifests render and never carry a live secret
mig = [d for d in yaml.safe_load_all(open(f"{work}/migration.yaml")) if d]
kinds = [(d["kind"], d["metadata"]["name"]) for d in mig]
check(("PersistentVolumeClaim", "prometheus-db-iscsi-new") in kinds, "stage A PVC present")
check(("Job", "prometheus-tsdb-copy") in kinds, "stage A copy Job present")
for d in mig:
    if d["kind"] == "PersistentVolumeClaim" and d["metadata"]["name"].startswith("prometheus-db-prometheus"):
        check(d["spec"]["storageClassName"] == "truenas-iscsi", f"{d['metadata']['name']} uses truenas-iscsi")
        check(d["spec"]["resources"]["requests"]["storage"] == "200Gi", f"{d['metadata']['name']} is 200Gi")
job = next(d for d in mig if d["kind"] == "Job")
cmd = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
check("queries.active" in cmd, "copy Job guards against a live writer")

# Validate rendered Prometheus CR spec keys against the pinned CRD schema
crd_url = ("https://raw.githubusercontent.com/prometheus-community/helm-charts/"
           f"kube-prometheus-stack-{os.environ.get('CHART_VERSION','68.4.5')}/"
           "charts/kube-prometheus-stack/charts/crds/crds/crd-prometheuses.yaml")
try:
    crd = yaml.safe_load(urllib.request.urlopen(crd_url, timeout=30))
except Exception as e:  # offline fallback: helm pull
    print("note: CRD fetch failed (%s); using helm pull" % e)
    import tempfile, pathlib
    d = tempfile.mkdtemp()
    subprocess.run([os.environ["HELM"], "pull", "kube-prometheus-stack",
                    "--repo", "https://prometheus-community.github.io/helm-charts",
                    "--version", os.environ.get("CHART_VERSION", "68.4.5"),
                    "--untar", "--untardir", d, "-d", d], check=True,
                   stdout=subprocess.DEVNULL)
    p = pathlib.Path(d).rglob("crd-prometheuses.yaml")
    crd = yaml.safe_load(next(p).read_text())
props = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
unknown = [k for k in spec if k not in props]
check(not unknown, f"all Prometheus CR spec keys exist in the pinned CRD (unknown: {unknown})")
for k in ("enableOTLPReceiver", "otlp", "enableRemoteWriteReceiver", "tsdb", "retention"):
    check(k in props, f"pinned CRD supports {k}")
ooo = props["tsdb"]["properties"]["outOfOrderTimeWindow"]["pattern"]
check(re.fullmatch(ooo, "1h"), "out-of-order window matches CRD duration pattern")
PYEOF

echo
echo "ALL CHECKS PASSED"
