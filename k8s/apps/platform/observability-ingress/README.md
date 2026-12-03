# Observability ingress and private access

This component owns authenticated private access for the observability
stack (VFO-63): the telemetry write proxy, private Grafana/Prometheus
paths, the Garage S3 endpoint contract, backend NetworkPolicy templates
and the secret wiring. Backends themselves (Prometheus, Loki, Tempo,
Garage) are owned by their own components and tasks.

## Layout

- `base/` — write proxy (nginx), Tailscale Ingresses, proxy-namespace
  NetworkPolicies, ExternalSecrets.
- `overlays/management/` — registered in the management ApplicationSet.
- `overlays/gated/` — backend NetworkPolicies and the Garage S3 ingress.
  **Not registered.** Apply only after the gates below pass.

## Access model

| Surface | LAN | Tailscale | Auth |
| --- | --- | --- | --- |
| Telemetry writes (OTLP/HTTP, remote-write, Loki push) | not required | write proxy `tag:telemetry-ingress` | per-source credentials (htpasswd) + tailnet ACL |
| Grafana | existing cilium ingress `grafana.prod.fondevilla.io` is retained | `grafana-tailscale` ingress (`tag:grafana`) | normal Grafana login; no anonymous access |
| Prometheus admin | existing cilium ingress retained | `prometheus-tailscale` ingress (`tag:prometheus-admin`) | tailnet ACL (operators only) |
| Garage S3 | — | `garage-s3` ingress (`tag:garage-s3`) | SigV4 per-bucket keys |
| Garage admin/RPC | — | operator tag only | — |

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
| POST | `/v1/traces` | `alloy.alloy.svc:4318` |
| POST | `/v1/metrics` | `alloy.alloy.svc:4318` |
| POST | `/v1/logs` | `alloy.alloy.svc:4318` |
| POST | `/api/v1/write` | `kube-prometheus-stack-prometheus.prom.svc:9090` |
| POST | `/loki/api/v1/push` | `loki.loki.svc:3100` |

Internal OTLP gRPC 4317 / HTTP 4318 on Alloy stay reachable only by
intended workloads via the gated NetworkPolicy; remote senders use the
HTTPS proxy only.

## Secrets (1Password via External Secrets)

| Item (vault `lab`) | Field | Target Secret | Used by |
| --- | --- | --- | --- |
| `Alertmanager Slack Webhook` | `webhook_url` | `prom/alertmanager-slack-config` (`alertmanager.yaml`) | Alertmanager via `configFromSecret` |
| `Telemetry Ingress Credentials` | `credential` (full htpasswd file, bcrypt) | `observability-ingress/telemetry-proxy-auth` (`htpasswd`) | write proxy basic auth |
| `Telemetry Ingress Client` | `username`/`password` | Ansible runtime lookup (VFO-71) | non-K8s host agents |

No secret value may appear in Git, issues, logs or command arguments.
Rotation and verification steps are in [RUNBOOK.md](RUNBOOK.md).

## Deployment inputs / gates (do not guess)

1. **VFO-62 live baseline**: live pod labels, tailscale operator proxy
   pod label (`tailscale.com/proxy` assumption), backend topologies.
2. **Tailnet specifics**: tailnet name, real `tagOwners` for the new tags
   (`tag:telemetry-ingress`, `tag:grafana`, `tag:prometheus-admin`,
   `tag:garage-s3`), and the writer/reader/operator group membership.
   The assigned hostnames are `<ingress>.<tailnet>.ts.net`.
3. **1Password items** above must exist before sync; until then the
   ExternalSecrets stay not-ready (pods keep the last good secret).
4. **Garage coordinates** (VFO-64): service name/namespace/port and admin
   ports for the gated ingress and ACL fragment.
5. **WAN reachability probe** of the retained LAN hostnames from outside
   the LAN; results decide whether/when any old ingress is genuinely
   public and can be retired. Retention of old paths until then is
   mandatory.

## Render

From the repository root:

```sh
kustomize build k8s/apps/platform/observability-ingress/overlays/management
kustomize build k8s/apps/platform/observability-ingress/overlays/gated
```

Static validation (no cluster needed):

```sh
python3 -m unittest discover -s k8s/tests -v
```
