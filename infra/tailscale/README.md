# Tailscale policy templates

`acl-template.hujson` is a fragment describing the tags and rules the
observability rollout (VFO-63) needs. It is not the live policy and must
never become one in Git.

Roles:

| Tag | Purpose |
| --- | --- |
| `tag:telemetry-writer` | Collectors sending OTLP/HTTP, remote-write or Loki push through the private write proxy. |
| `group:TODO-readers` / `tag:telemetry-reader` | Human readers / machine readers of Grafana; VFO-73 adds the separate payload-reader endpoint. |
| `tag:operator` | Administration: Prometheus UI, Grafana admin, Garage admin/RPC. |
| `tag:telemetry-ingress` / `tag:grafana` / `tag:prometheus-admin` / `tag:garage-s3` | Tailscale proxy tags attached per Ingress via `tailscale.com/tags`, so ACLs can separate each surface. |

Before applying:

1. Read the live tailnet policy and preserve required unrelated access. Audit
   ACLs and grants for broad accepts that would also allow these new tags.
2. Create the new tags with real `tagOwners` (the `TODO` placeholders are
   deployment inputs).
3. Merge the ACL rules and narrow conflicting broad accepts. Tailscale combines
   all accepts; narrow rules do not override existing allow-all rules. Human
   readers/operators use user groups, while tags identify machine roles.
4. Verify with an authorized and an unauthorized identity (see the
   observability-ingress runbook).

The tailnet name, node IPs and existing rules are never recorded here.

Tailscale v1.102.2 Ingress proxy Pods are labeled with
`tailscale.com/parent-resource-type`, `tailscale.com/parent-resource`, and
`tailscale.com/parent-resource-ns` in the operator namespace. The staged
NetworkPolicies combine those labels with the `tailscale` namespace
selector. Verify the live operator namespace/version before activation.
