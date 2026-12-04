# Tenant and VPS Kubernetes telemetry (staged)

This source stages Alloy 1.22.0 node and cluster collectors plus kube-state-metrics for tenant Kubernetes clusters. It does not install Prometheus, Loki, Tempo, Grafana, Promtail, a CNI, or a backend replica. Both tenant overlays and their ApplicationSets are inert: the active Argo root includes only `applicationsets/management`, and `applicationsets/tenant-addons/kustomization.yaml` does not register either Alloy ApplicationSet.

## Ownership and data paths

| Data | Owner and path |
| --- | --- |
| Pod stdout/stderr | One node Alloy DaemonSet tails only pods on its own node, preserves CRI timestamps, redacts credentials, and pushes to Loki over the authenticated private HTTPS proxy. |
| Kubernetes events | One cluster Alloy Deployment watches events and pushes to Loki. JSON event messages are decoded, redacted, and re-encoded by the shared contract pipeline. |
| Kubelet/cAdvisor and kube-state-metrics | One cluster Alloy Deployment scrapes the explicitly assigned kubelet/node targets plus the in-cluster KSM service and sends native Prometheus remote-write over the authenticated private HTTPS proxy. |
| Application OTLP | Optional source pipeline is isolated in `tenant-otlp`; it is not approved for activation. In-cluster receiver ports are fixtures/configuration only. Remote transport must use OTLP HTTP/protobuf over private HTTPS, never gRPC. |

VPS host metrics remain owned by the separate VPS host telemetry work (PR59); this component covers only the VPS Kubernetes layer. Do not add node-exporter or duplicate host metrics here. Native scrape and stdout ownership remain preferred; applications must not duplicate those signals through OTLP. There is one cluster collector replica with `Recreate`, no backend replicas, and the node collector persists positions in a release-specific host path while using Alloy's standard `/var/lib/alloy/data` container path. Loki positions and Alloy positions must both survive any rollback that restores Promtail.

Remote-write WAL age limits and finite Loki retries bound configured retention/retry behavior, but they do not prove a five-minute total residence-age limit, delivery guarantee, hard byte cap, or no-loss behavior. Queue exhaustion, finite retry expiry, restart, and stale sample discard can lose data. No collector has a shared backend replica or a persistent OTLP sender queue.

## Fail-closed onboarding inputs

Create one inventory-derived ConfigMap and one credential Secret per cluster using the schema in `staged/onboarding/endpoints-and-credentials-example.yaml`. The example contains deliberate `REPLACE` placeholders and must never be applied. Missing references prevent pods from starting; a populated but incorrect identity or endpoint is not validated by Kubernetes. Cluster name, environment, URLs, and per-cluster credentials must be reviewed against the fleet inventory and PR39/PR52 route mapping. There is no default management identity.

The node and cluster collectors currently share that per-cluster credential. Before activation, confirm the proxy authorization model permits both required paths and that the credential is dedicated to this cluster. Verify Loki push and Prometheus remote-write endpoints use the private HTTPS proxy and authenticated paths. Verify OTLP source identity is explicitly mapped by the gateway and re-stamped there; sender-provided labels are not trusted as identity.

The staged ApplicationSet selector requires `fleet.fondevilla.io/role=tenant`, the explicit observability opt-in label, and excludes `type=control-plane`. It does not silently select arbitrary fleet clusters. Before registration, inventory each target and preserve its actual Kubernetes distribution (`Talos`, `k0s`, or other supported type), fleet role/profile/CNI labels, API reachability, and CNI behavior. The type exclusion alone is not proof of correct tenant or VPS targeting. Confirm cluster API discovery, token permissions, endpoint reachability, CNI/network policy behavior (including kube-apiserver port handling), TLS trust for kubelet, and KSM compatibility. The current kubelet scrape explicitly skips TLS verification; pin and validate the cluster CA before live onboarding.

Do not install the staged Cilium/bootstrap stack to satisfy these checks. Do not register these ApplicationSets until VFO-68/VFO-69 prerequisites and the inventory, reachability, CNI, credential, source-ownership, policy, and TLS gates pass. The OTLP overlay additionally needs proven sender-side expiry covering queueing plus retries for the five-minute freshness requirement. The Alloy OTLP path has no total-age enforcement for logs, metrics, or spans, so OTLP remains disabled.

## Rollout and teardown still required

After the gates pass, register only the approved ApplicationSet(s) and approved cluster labels. Render management and tenant roots separately and verify no management destination can match. For each cluster, validate distinct metrics, logs, an event, and an application test trace in Grafana, then exercise a temporary proxy/tunnel outage and inspect queue, retry, drop, and recovery/gap behavior. Confirm future-cluster create/delete behavior. Remove only that cluster's opt-in label/application and revoke only its credential at teardown; preserve central history and all other clusters' resources. `prune: false` and `preserveResourcesOnDeletion` intentionally require explicit cleanup.

These live checks have not been performed by the source-only draft. Synthetic ports and credentials in the fixtures are loopback-only and are not production acceptance evidence.

## Local verification

The pinned render checks exercise Kustomize/Helm output without a cluster. The runtime fixtures run Alloy 1.22.0, Loki 3.6.7, and Prometheus 3.1.0 locally on loopback with synthetic logs, metrics, and credentials. F1-F4 cover own-node log selection, CRI timestamps, persisted positions/restart behavior, redaction, finite Loki retry drops, and post-outage recovery. F5 proves cluster/environment labels reach Prometheus and that WAL samples can replay after a short outage; it does not prove a five-minute total sender-age bound. F6 proves OTLP trace/log forwarding and the configured auth header. It also confirms stale log timestamps are still forwarded, which supports keeping this overlay gated until sender-side expiry covers queueing and retries. It does not prove span freshness. These tests are component-level behavior only, not cluster, gateway, proxy, Grafana, or live credential acceptance.

Example invocation (paths may differ by environment):

```sh
PATH=/tmp/linux-amd64:$PATH /tmp/kustomize build --enable-helm k8s/apps/platform/alloy-tenant/overlays/tenant > /tmp/tenant-render.yaml
PATH=/tmp/linux-amd64:$PATH /tmp/kustomize build --enable-helm k8s/apps/platform/alloy-tenant/overlays/tenant-otlp > /tmp/tenant-otlp-render.yaml
ROOT="$PWD/k8s/apps/platform/alloy-tenant" RENDER_TENANT=/tmp/tenant-render.yaml RENDER_TENANT_OTLP=/tmp/tenant-otlp-render.yaml python3 k8s/apps/platform/alloy-tenant/tests/check-render.py
ALLOY_BINARY=/path/to/alloy-linux-amd64 LOKI_BINARY=/path/to/loki-linux-amd64 PROMETHEUS_BINARY=/path/to/prometheus RENDER_TENANT=/tmp/tenant-render.yaml RENDER_TENANT_OTLP=/tmp/tenant-otlp-render.yaml WORK=/tmp/alloy-tenant-runtime python3 k8s/apps/platform/alloy-tenant/tests/run-runtime.py
```
