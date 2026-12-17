# bookorbit-reader gateway (staged, private)

Staged-only staging gateway for BookOrbit reader. Not referenced by any Argo
Application or parent kustomization; nothing here is deployed automatically.

## Layout

- `resources.yaml`: zero-replica nonroot `nginxinc/nginx-unprivileged:1.27-alpine`
  Deployment (full nginx config from the generated `bookorbit-reader-nginx`
  ConfigMap mounted at `/etc/nginx/nginx.conf`, TLS Secret `bookorbit-reader-tls`
  mounted at `/tls`, writable emptyDir at `/tmp`), LoadBalancer Service
  (`allocateLoadBalancerNodePorts: false`, Cilium LB IP `10.253.0.240`,
  TCP 443 -> 8443) with ExternalDNS annotation for `reader.apps.fondevilla.io`,
  and a cert-manager `Certificate` via `letsencrypt-prod` (DNS-01). Also
  includes a NetworkPolicy: ingress only TCP 8443; egress only to upstream pods
  with `app.kubernetes.io/name: bookorbit` on TCP 3000 plus DNS (53/tcp+udp).
- `nginx.conf` is supplied in a sibling branch and is intentionally NOT present
  here; the ConfigMap generator renders only after integration.

## Staging / verify

1. Render (`kubectl kustomize`) and apply manually when ready; keep
   `replicas: 0` until the gateway config and TLS are confirmed.
2. Verify Cilium assigned the private address `10.253.0.240` on the Service and
   that no NodePort was allocated.
3. Confirm ExternalDNS publishes `reader.apps.fondevilla.io` and cert-manager
   issues `bookorbit-reader-tls`.

## Travel router authorization

Before authorizing the travel router, verify the assigned private address. The
travel router only needs `10.253.0.240:443` via the existing Tailscale
`local-lan` Connector advertising `10.253.0.0/24`:

- Approve the route for just that single IP (no /24-wide host access).
- Apply source NAT on the Connector so return traffic works.
- Block all other hosts in `10.253.0.0/24` from the router.

## Validation and rollback

- Validate with `curl --resolve reader.apps.fondevilla.io:443:10.253.0.240
  https://reader.apps.fondevilla.io/` and by tailing pod logs after scaling
  replicas to 1.
- Rollback: `kubectl delete -k` the directory (or delete the Service,
  Certificate, NetworkPolicy and Deployment); scale to 0 first if only stopping.
  Never change live systems during rollback.
