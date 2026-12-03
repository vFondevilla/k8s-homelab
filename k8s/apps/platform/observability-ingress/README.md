# Observability ingress and private access

This component owns authenticated private access for the observability
stack (VFO-63): the telemetry write proxy, private Grafana/Prometheus
paths, the Garage S3 endpoint contract, backend NetworkPolicy templates
and the secret wiring. Backends themselves (Prometheus, Loki, Tempo,
Garage) are owned by their own components and tasks.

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

This component serves the central management cluster only. Tenant and VPS
clusters use their own telemetry collectors/egress contract and do not
deploy this ingress component.

## Access model

| Surface | LAN | Tailscale | Auth |
| --- | --- | --- | --- |
| Telemetry writes (OTLP/HTTP, remote-write, Loki push) | not required | `telemetry-write` Ingress (`tag:telemetry-ingress`) | per-source credentials (htpasswd) + tailnet ACL |
| Grafana | existing cilium ingress `grafana.prod.fondevilla.io` is retained | `grafana-tailscale` Ingress (`tag:grafana`) | normal Grafana login; no anonymous access |
| Prometheus admin | existing cilium ingress retained | `prometheus-tailscale` Ingress (`tag:prometheus-admin`) | tailnet ACL (operators only) |
| Garage S3 | — | staged `garage-s3` Ingress (`tag:garage-s3`) | SigV4 per-bucket keys |
| Garage admin/RPC | — | not exposed by the S3 Ingress | VFO-64 must define the operator-only in-cluster path |

Grafana must work directly from the trusted LAN **without** a Tailscale
client and from authorized Tailscale clients, over HTTPS, with normal
Grafana authentication. Neither path may be reachable from the WAN. A
Cilium ingress class or a publicly resolvable DNS name is not by itself
proof of public exposure: verify the actual routing/firewall (external
probe from a VPS) before treating `grafana.prod.fondevilla.io` as
public, and do not remove any existing ingress until both private paths
are verified (see RUNBOOK).

## Write proxy allowlist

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
Remote senders use the HTTPS proxy only. Prometheus has the pinned chart's
remote-write receiver enabled and `--web.enable-otlp-receiver` configured;
its current service/readiness still requires the live VFO-62 check.
VFO-68 must provide `alloy-otlp-gateway.alloy.svc` on ports 4317/4318
with pod labels `app.kubernetes.io/name=alloy` and
`app.kubernetes.io/instance=alloy-otlp-gateway`, or coordinate a reviewed
contract update before this component is activated.

## Secrets (1Password via External Secrets)

| Item (vault `lab`) | Field | Target Secret | Used by |
| --- | --- | --- | --- |
| `Alertmanager Slack Webhook` | `webhook_url` | `prom/alertmanager-slack-config` (`alertmanager.yaml`) | Alertmanager `spec.configSecret` (`useExistingSecret: true`) |
| `Telemetry Ingress Credentials` | `credential` (full htpasswd file, bcrypt) | `observability-ingress/telemetry-proxy-auth` (`htpasswd`) | write proxy basic auth |
| `Telemetry Ingress Client` | `username`/`password` | Ansible runtime lookup (VFO-71) | non-K8s host agents |

No secret value may appear in Git, issues, logs or command arguments.
Rotation and verification steps are in [RUNBOOK.md](RUNBOOK.md).

## Deployment inputs / gates (do not guess)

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
   The assigned hostnames are `<ingress>.<tailnet>.ts.net`.
3. **Alertmanager staged cutover**: first apply only
   `k8s/apps/platform/prometheus/staged/alertmanager-secret-bootstrap`
   after prerequisites; wait for ExternalSecret Ready and the generated
   Secret, validate a fake-secret config with amtool, then allow the
   chart values referencing that Secret to sync. Never sync the chart
   cutover while the replacement Secret is absent.
4. **1Password items** above must exist before their components sync.
5. **Garage coordinates** (VFO-64): service name/namespace/port and admin
   ports for the gated ingress and ACL fragment.
6. **WAN reachability probe** of the retained LAN hostnames from outside
   the LAN; results decide whether/when any old ingress is genuinely
   public and can be retired. Retention of old paths until then is
   mandatory.

## Render

From the repository root:

```sh
kustomize build k8s/apps/platform/observability-ingress/overlays/management
kustomize build k8s/apps/platform/observability-ingress/staged/backend-networkpolicies
kustomize build k8s/apps/platform/prometheus/staged/alertmanager-secret-bootstrap
kustomize build --enable-helm k8s/apps/platform/prometheus/overlays/management
```

Static validation (no cluster needed):

```sh
python3 -m unittest discover -s k8s/tests -v
```
