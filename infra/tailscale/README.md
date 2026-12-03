# Tailscale policy templates

`acl-template.hujson` is a fragment describing the tags and rules the
observability rollout (VFO-63) needs. It is not the live policy and must
never become one in Git.

Roles:

| Tag | Purpose |
| --- | --- |
| `tag:telemetry-writer` | Collectors sending OTLP/HTTP, remote-write or Loki push through the private write proxy. |
| `tag:telemetry-reader` | Users/services reading Grafana and retained payloads. |
| `tag:operator` | Administration: Prometheus UI, Grafana admin, Garage admin/RPC. |
| `tag:telemetry-ingress` / `tag:grafana` / `tag:prometheus-admin` / `tag:garage-s3` | Tailscale proxy tags attached per Ingress via `tailscale.com/tags`, so ACLs can separate each surface. |

Before applying:

1. Read the live tailnet policy and keep every existing rule.
2. Create the new tags with real `tagOwners` (the `TODO` placeholders are
   deployment inputs).
3. Merge the ACL rules; Tailscale denies everything not accepted.
4. Verify with an authorized and an unauthorized identity (see the
   observability-ingress runbook).

The tailnet name, node IPs and existing rules are never recorded here.
