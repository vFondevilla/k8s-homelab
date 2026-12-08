# Observability ingress and private access

This component owns authenticated private access for the observability
stack (VFO-63): the telemetry write proxy, private Grafana/Prometheus
paths, the Garage S3 endpoint contract, backend NetworkPolicy templates
and the secret wiring. Backends themselves (Prometheus, Loki, Tempo,
Garage) are owned by their own components and tasks.

The management ApplicationSet selects `overlays/codex-agent-lan` for the
first host writer. Its Cilium HTTPS ingress routes only `POST /v1/metrics`
and `POST /v1/traces` (VFO-15, Hermes agent) to the proxy, each with its
own dedicated Basic credential. See [codex-agent LAN
metrics](RUNBOOK.md#codex-agent-lan-metrics) and [Hermes agent LAN
traces](RUNBOOK.md#hermes-agent-lan-traces-vfo-15) for credential setup,
agent configuration, acceptance and rollback.

## Layout

- `base/` — write proxy (nginx), Tailscale Ingresses, proxy-namespace
  NetworkPolicies, ExternalSecrets.
- `overlays/management/` — the management role. It is intentionally not
  registered in the ApplicationSet yet; activation waits for VFO-62,
  VFO-68 and secret readiness.
- `staged/backend-networkpolicies/` — backend policies and the Garage S3
  contract. This is a staged resource set, not a deployment role, and is
  not registered for sync. Apply only after live labels/services and the
  VFO-64 Garage contract are verified.

This component serves the central management cluster. Tenant clusters use
their own telemetry collectors and egress contract.

## Access model

| Surface | LAN | Tailscale | Auth |
| --- | --- | --- | --- |
| codex-agent metrics | `otel-metrics.prod.fondevilla.io` | — | dedicated Basic credential; LAN proxy maps it to the Alloy host receiver |
| Hermes agent traces (VFO-15) | `otel-metrics.prod.fondevilla.io` | — | dedicated Basic credential (explicit username `hermes`, item `hermes-otlp-writer`); LAN proxy maps it to the Alloy traces receiver `:4358` |
| Fleet telemetry writes (OTLP/HTTP, remote-write, Loki push) | not required | `telemetry-write` Ingress (`tag:telemetry-ingress`) | per-source credentials (htpasswd) + tailnet ACL |
| Grafana | existing cilium ingress `grafana.prod.fondevilla.io` is retained | `grafana-tailscale` Ingress (`tag:grafana`) | normal Grafana login; no anonymous access |
| Prometheus admin | existing cilium ingress retained until private admin cutover | `prometheus-tailscale` Ingress (`tag:prometheus-admin`) | tailnet ACL (operators only) |
| Garage S3 | — | staged `garage-s3` Ingress (`tag:garage-s3`) | SigV4 per-bucket keys |
| Garage admin/RPC | — | not exposed by the S3 Ingress | VFO-64 must define the operator-only in-cluster path |

Grafana must work directly from the trusted LAN **without** a Tailscale
client and from authorized Tailscale clients, over HTTPS, with normal
Grafana authentication. Neither path may be reachable from the WAN. A Cilium
ingress class or a publicly resolvable DNS name alone leaves WAN reachability
unverified. Probe `grafana.prod.fondevilla.io` from outside both the LAN and
tailnet to verify the routing and firewall. Verify both private paths before
removing any existing ingress (see RUNBOOK).

## Staged fleet write proxy allowlist

Only these method/path pairs are routed; everything else returns 403.
Backends' query/admin/UI paths are never exposed through the proxy.

| Method | Path | Upstream |
| --- | --- | --- |
| POST | `/v1/traces` | `alloy-otlp-gateway.alloy.svc:4318` |
| POST | `/v1/metrics` | `alloy-otlp-gateway.alloy.svc:4318` |
| POST | `/v1/logs` | `alloy-otlp-gateway.alloy.svc:4318` |
| POST | `/api/v1/write` | `kube-prometheus-stack-prometheus.prom.svc:9090` |
| POST | `/loki/api/v1/push` | `loki.loki.svc:3100` |

Internal OTLP gRPC 4317 / HTTP 4318 on the distinct VFO-68 central Alloy
gateway stay reachable only by explicitly labeled in-cluster OTLP clients
and the write proxy. The existing node Alloy Service is not the gateway.
Remote senders use the HTTPS proxy only. VFO-65 owns staged Prometheus receiver
activation after the private access controls pass verification. The pinned
chart supports `prometheusSpec.enableRemoteWriteReceiver: true` and
`additionalArgs: [{name: web.enable-otlp-receiver, value: "true"}]`; this PR
does not enable them in the active management values. Existing Cilium routing
must not expose newly enabled write APIs outside the authenticated proxy.
The current service/readiness still requires the live VFO-62 check.
VFO-68 must provide `alloy-otlp-gateway.alloy.svc` on ports 4317/4318
with pod labels `app.kubernetes.io/name=alloy` and
`app.kubernetes.io/instance=alloy-otlp-gateway`, or coordinate a reviewed
contract update before this component is activated.

The proxy strips its Basic Authorization header before forwarding. Access
logs contain source username, method, fixed route name, status and byte count.
Built-in nginx request error logs are discarded because they include raw
request URIs; use the safe status log and disposable fixtures for diagnostics.
ConfigMap and credential updates trigger reloader so the mounted configuration
and authentication changes take effect.

## Secrets (1Password via External Secrets)

| Item (vault `lab`) | Field | Target Secret | Used by |
| --- | --- | --- | --- |
| `Alertmanager Slack Webhook` | `webhook_url` | `prom/alertmanager-slack-config` (`alertmanager.yaml`) | Alertmanager `spec.configSecret` (`useExistingSecret: true`) |
| `Telemetry Ingress Credentials` | `credential` (full htpasswd file, bcrypt) | `observability-ingress/telemetry-proxy-auth` (`htpasswd`) | write proxy basic auth |
| `Codex Agent OTLP Metrics` | `htpasswd` (bcrypt hash, username `codex-agent`) | `observability-ingress/telemetry-proxy-auth` (`htpasswd`) | codex-agent LAN metrics route auth |
| `hermes-otlp-writer` (VFO-15) | `htpasswd` (bcrypt hash only, explicit username `hermes`; no plaintext field) | `observability-ingress/hermes-otlp-writer-auth` (`htpasswd`) | Hermes agent LAN traces route auth |
| `Telemetry Ingress Client` | `username`/`password` | Ansible runtime lookup (VFO-71) | non-K8s host agents |

No secret value may appear in Git, issues, logs or command arguments.
Rotation and verification steps are in [RUNBOOK.md](RUNBOOK.md).

## Fleet and administration deployment inputs

1. **VFO-62 live baseline**: actual Service endpoints, pod labels,
   PVCs, Grafana data-source UIDs, running chart versions and backend
   topology; audit every existing NetworkPolicy selecting these pods so
   no broader allow rule defeats the intended isolation. Prometheus hostname currently returns Envoy 404; check its
   in-cluster Service directly before asserting health. Tailscale v1.102.2
   proxy labels are the documented parent-resource type/name/namespace
   labels in the `tailscale` namespace; verify live namespace/version.
2. **Tailnet specifics**: tailnet name, real `tagOwners` for the new tags
   (`tag:telemetry-ingress`, `tag:grafana`, `tag:prometheus-admin`,
   `tag:garage-s3`), and the writer/reader/operator group membership.
   Human access uses user groups; device tags identify machine roles. Audit
   existing ACLs and grants for broad accepts: adding narrow rules does not
   restrict a pre-existing allow-all rule. Use the namespace-derived hostnames
   documented in RUNBOOK.
3. **Alertmanager staged cutover**: first apply only
   `k8s/apps/platform/prometheus/staged/alertmanager-secret-bootstrap`
   after prerequisites; wait for ExternalSecret Ready and the generated
   Secret, validate a fake-secret config with amtool, then allow the
   chart values referencing that Secret to sync. Never sync the chart
   cutover while the replacement Secret is absent.
4. **1Password items** above must exist before their components sync.
5. **Garage coordinates** (VFO-64): service name/namespace/port and admin
   ports for the gated ingress and ACL fragment.
6. **WAN reachability probe** of the retained LAN hostnames from outside the
   LAN and tailnet, including direct ingress IPs with the expected hostname.
   A WAN response fails acceptance: restrict WAN routing/firewall access while
   preserving Grafana's LAN path. Grafana LAN access is a permanent requirement.
7. **Backend policy cutover**: prove private Prometheus administration before
   applying its staged policy. That policy does not allow the old Cilium
   Prometheus path; retire that route deliberately during the cutover. It does
   not select Grafana. The transitional Promtail-to-Loki allowance stays until
   VFO-69 verifies Alloy ownership and retires Promtail.

## Render

From the repository root:

```sh
kustomize build k8s/apps/platform/observability-ingress/overlays/codex-agent-lan
kustomize build k8s/apps/platform/observability-ingress/overlays/management
kustomize build k8s/apps/platform/observability-ingress/staged/backend-networkpolicies
kustomize build k8s/apps/platform/prometheus/staged/alertmanager-secret-bootstrap
kustomize build --enable-helm k8s/apps/platform/prometheus/overlays/management
```

Static validation (no cluster needed):

```sh
python3 -m unittest discover -s k8s/tests -v
```

The optional proxy behavior test also runs when `NGINX_BINARY` names a local
nginx binary. It binds only loopback, uses fake credentials and a disposable
upstream, and checks forwarding, denials and log redaction. Record the binary
version; it does not establish pinned-container or live-network behavior.
