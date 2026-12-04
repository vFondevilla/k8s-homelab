# Tenant and VPS Kubernetes telemetry (staged)

This source stages Alloy 1.22.0 node and cluster collectors plus kube-state-metrics for tenant Kubernetes clusters. It does not install Prometheus, Loki, Tempo, Grafana, Promtail, a CNI, or a backend replica. The standard overlay and its sole ApplicationSet remain unregistered: the active Argo root includes only `applicationsets/management`, and `applicationsets/tenant-addons/kustomization.yaml` does not register the collector ApplicationSet. The optional OTLP overlay has no ApplicationSet owner and is not approved for activation.

## Collection ownership and delivery

| Data | Owner and path |
| --- | --- |
| Pod stdout/stderr | One node Alloy DaemonSet tails only pods on its own node, preserves CRI timestamps, redacts credentials, and pushes to Loki over the authenticated private HTTPS proxy. |
| Kubernetes events | One cluster Alloy Deployment watches events and pushes to Loki. After restart, events still available from the API may be replayed; event delivery has no WAL. |
| Kubelet/cAdvisor and kube-state-metrics | One cluster Alloy Deployment scrapes the discovered kubelet port, cAdvisor, and the exact in-cluster KSM service, then uses native Prometheus remote-write. |
| Alloy operational metrics | Each node and cluster collector scrapes its own Alloy instrumentation and sends queue, retry/drop, scrape, and process metrics through native remote-write. It does not scrape host/node metrics. |
| Application OTLP | Candidate configuration only. No ApplicationSet selects it; queue and retry are disabled in the candidate. A tested total residence-age bound is still a prerequisite. |

VPS host metrics remain owned by the separate VPS host telemetry work (PR59). This component covers only the VPS Kubernetes layer; do not add node-exporter or duplicate host metrics. Applications must not duplicate native-scraped metrics or tailed stdout through OTLP.

Native scrape and stdout labels (`cluster`, `environment`, and `collector_role`; node collectors also attach `node`) are asserted by the source collectors. The PR39 proxy authenticates the credential but does not rewrite native metric or log identity. A leaked credential can forge that cluster's labels. No central identity enforcement is claimed for native paths.

## Durable state and loss bounds

The cluster collector is a single Deployment with `Recreate`, so only one event watcher and cluster scrape owner runs at a time. Its Alloy storage path, including the native remote-write WAL, mounts the existing claim `alloy-tenant-wal`. Inventory onboarding must provision that PVC with the tenant-approved storage class and size; neither is invented here. A missing claim prevents the pod from scheduling. The PVC is single-writer and does not provide collector HA or cross-zone durability.

With the configured settings, the remote-write WAL retains at most 45 minutes by age and dequeue drops samples older than 30 minutes. These age limits do not set a byte cap: approximate WAL use depends on the scrape rate and series count. A long outage can therefore exhaust the provisioned PVC before the age limit. Samples may be lost at the 30-minute queue-age limit, WAL truncation, volume loss, or failed queue delivery. Disk pressure and remote-write queue/drop metrics must be monitored centrally. The runtime recreation fixture kills and restarts Alloy while preserving the same storage directory; it models a pod replacement with the same PVC, not a reschedule to incompatible storage, PV loss, or node loss.

The node DaemonSet stores file positions on a release-specific per-node hostPath. Positions resume only while the host and files remain. Loki write queues are in memory with finite retries; exhausted batches are permanently lost and increment drop metrics. A process restart, node replacement, hostPath loss, or rotated/deleted log file can leave gaps or rereads. Event positions are not a delivery WAL; events still in the API may be replayed for up to the API's retention window (commonly one hour), while older events are gone. None of these paths promises no-loss delivery.

## Admission and platform gates

The cluster collector and KSM run in namespace `alloy`, which enforces restricted Pod Security Admission. The node DaemonSet has a separate `alloy-tenant-node` namespace because `/var/log/pods` hostPath and its root-owned data-directory preparation cannot pass restricted or baseline PSA. That namespace's staged PSA labels enforce `privileged` while auditing and warning at `restricted`; this is the explicit, scoped policy exception and must be approved in the cluster's Talos/PSA admission setup before onboarding. This source does not change live policy.

The node DaemonSet's host log mount is read-only. Its only root process is the init container that adds `CHOWN` to a dropped-all capability set to prepare `/var/lib/alloy-tenant-logs`; Alloy and the config-reloader remain non-root, read-only-root, no-escalation, RuntimeDefault-seccomp containers with all capabilities dropped. Render checks inspect every rendered application and sidecar container against these shapes. This does not substitute for a live PSA admission test on each supported distribution.

The cluster collector requires an inventory-verified kubelet-serving CA in ConfigMap `kubelet-serving-ca`, key `ca.crt`. It is mounted read-only and used with normal certificate and SAN verification. Do not assume the API/service-account CA signs kubelet serving certificates. The discovered node IP or DNS name must match the certificate SAN; absent/wrong CA or name fails closed. The API token authorizes `/metrics` and `/metrics/cadvisor` via `nodes/metrics`; kubelet access and CNI egress to node port 10250 must be verified for each cluster.

The cluster collector also requires an inventory-derived `alloy-tenant-endpoints` ConfigMap and `alloy-tenant-credentials` Secret per cluster. Missing references prevent startup. Check actual API reachability, CNI/network policy behavior, proxy route and credentials, KSM compatibility, storage binding, Pod Security admission, node CA trust, and unique cluster/environment labels before onboarding. The staged network policies use a broad API-server destination placeholder and a Tailnet range; replace them with inventory-verified routes and any CNI-native node egress policy before applying.

## ApplicationSet ownership and lifecycle

Only `alloy-tenant.yaml` owns `alloy-tenant-{{.name}}`. Its selector requires `type=tenant`, tenant role, `cni=cilium`, an existing fleet profile, and explicit `observability=enabled`; it also rejects `type=control-plane`. This keeps management excluded and preserves the fleet selector contract. The source path is fixed to the standard overlay. The OTLP candidate is not another generator with the same Application name.

The staged ApplicationSet uses `applicationsSync: create-update`, `preserveResourcesOnDeletion: true`, and child sync with pruning disabled. A matching cluster creates or updates the stable Application. Removing the opt-in label stops selection but intentionally does not delete the existing Application or resources; deleting/tearing down one cluster is an explicit step. Changing the source path through an approved edit updates that same owner/Application. Parent deletion also preserves generated resources. Render tests model these semantics and verify source identity without contacting Argo. They do not prove live controller behavior.

Do not install the staged Cilium/bootstrap stack to make telemetry reachable. Do not register this ApplicationSet until VFO-68/VFO-69 prerequisites and the inventory, reachability, CNI, credentials, ownership, PSA, storage, and kubelet TLS gates pass. Keep the optional OTLP path disabled until a complete queue/retry path has a tested end-to-end total-age bound. `max_elapsed_time`, timestamp filtering before queueing, and sender expiry alone do not prove that bound. The direct deadline-aware application transport already exists in PR56; no custom queue is introduced here.

## Local verification

The pinned render checks exercise Kustomize/Helm output without a cluster. Strict YAML loading rejects duplicate mapping keys, including duplicate KSM values. Rendered checks inspect Pod Security shape for every app/sidecar, the PVC and CA prerequisites, target/RBAC scoping, self-metric paths, and sole ApplicationSet ownership.

The runtime fixtures use Alloy 1.22.0, Loki 3.6.7, and Prometheus 3.1.0 with loopback-only synthetic data. They check node log ownership, CRI timestamps, position restart behavior, redaction, finite Loki retry drops and recovery; verify native remote-write labels and centrally delivered node/cluster Alloy operational metrics; and show WAL replay after killing/recreating Alloy with the same storage path during an outage. This does not validate PVC scheduling, rescheduling constraints, disk sizing, PV loss, or cluster outage behavior.

A separate fixture uses the rendered Alloy node discovery and scrape components against a disposable Kubernetes API NodeList and HTTPS kubelet server. The API provides a non-default kubelet port. Valid CA/SAN scrapes both `/metrics` and `/metrics/cadvisor`; a wrong CA and a wrong SAN each fail both scrapes. This verifies Prometheus 3.1-compatible node discovery and pinned Alloy HTTPS behavior, not a real cluster's certificate issuer, SAN inventory, RBAC, network policy, or Talos configuration.

The OTLP runtime fixture confirms authenticated direct forwarding and demonstrates that a stale log timestamp can still be forwarded. The candidate therefore stays unselected and unapproved; span freshness and total residence age are not accepted.

Example commands (pinned tool paths may differ by environment):

```sh
PATH=/tmp/linux-amd64:$PATH /tmp/kustomize build --enable-helm k8s/apps/platform/alloy-tenant/overlays/tenant > /tmp/tenant-render.yaml
PATH=/tmp/linux-amd64:$PATH /tmp/kustomize build --enable-helm k8s/apps/platform/alloy-tenant/overlays/tenant-otlp > /tmp/tenant-otlp-render.yaml
ROOT="$PWD/k8s/apps/platform/alloy-tenant" RENDER_TENANT=/tmp/tenant-render.yaml RENDER_TENANT_OTLP=/tmp/tenant-otlp-render.yaml python3 k8s/apps/platform/alloy-tenant/tests/check-render.py
ALLOY_BINARY=/tmp/vfo68-tools/alloy/alloy-linux-amd64 PROMETHEUS_BINARY=/tmp/vfo68-tools/prometheus-3.1.0.linux-amd64/prometheus RENDER_TENANT=/tmp/tenant-render.yaml WORK=/tmp/vfo70-discovery python3 k8s/apps/platform/alloy-tenant/tests/run-discovery.py
ALLOY_BINARY=/tmp/vfo68-tools/alloy/alloy-linux-amd64 LOKI_BINARY=/tmp/vfo68-tools/loki/loki-linux-amd64 PROMETHEUS_BINARY=/tmp/vfo68-tools/prometheus-3.1.0.linux-amd64/prometheus RENDER_TENANT=/tmp/tenant-render.yaml RENDER_TENANT_OTLP=/tmp/tenant-otlp-render.yaml WORK=/tmp/vfo70-runtime python3 k8s/apps/platform/alloy-tenant/tests/run-runtime.py
```

These are source/runtime fixtures only. No live cluster, Argo, Grafana, gateway, proxy, CNI, PVC, credential, or future-fleet acceptance has been performed.
