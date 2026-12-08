# Reader access: registered LAN path, staged Tailscale path

The access decision (2026-12-04) is authenticated HTTPS on both LAN and
Tailscale. The **LAN path is now composed and registered** in
`../../overlays/management` (`reader-lan-ingress.yaml` +
`reader-lan-networkpolicy.yaml`): canonical private hostname
`llm-payloads.prod.fondevilla.io`, Cilium ingress, forced HTTPS,
Cloudflare-proxied disabled, routes limited to `/login` and `/payloads`,
and the established `fromEntities: [ingress]` Cilium policy with L7 route
restrictions. Live DNS/certificate/route verification remains an activation
check (parent-verified).

This directory keeps only the **Tailscale Ingress**, staged until the tailnet
ACL, DNS and certificate evidence below passes. No new tailnet grants and no
public exposure are part of this component.

## Authentication and links

- The reader enforces bearer/session authentication on every path. A private
  network or a Grafana login does not bypass reader authentication.
- Every browser path uses HTTPS with a valid certificate. Reader sign-in is
  `/login`; payload links carry only `/payloads/<opaque-ref>`, never a token,
  signed URL or payload body. An unauthenticated browser navigation receives
  a 302 to `/login` with a validated return path and is returned to the
  payload after sign-in; API clients keep receiving 401. Separate hostnames
  require separate sign-ins.
- No public/WAN exposure is allowed. Garage S3/admin/RPC ports are not routed
  through any Ingress. `/metrics` is never routed externally.

## Tailscale staging gate

The pinned Tailscale Operator 1.102.2 derives the independent HTTPS endpoint
from namespace and Ingress name when `spec.tls.hosts` is omitted:
`llm-payloads-llm-payload-reader-tailscale-ingress.<tailnet>.ts.net`.
Record the actual status hostname and certificate; do not invent a tailnet
suffix or TLS Secret. Tailnet tag ownership and ACLs remain activation gates.

## Required activation evidence (Tailscale path)

1. Verify tailnet ACLs grant the authorized clients to
   `tag:llm-payload-reader` and that the derived hostname resolves and
   receives a trusted certificate. No new tailnet grants are made by this
   component.
2. Compose `staged/ingress` with the management overlay only after the
   remaining gates pass; the reader NetworkPolicy already admits the named
   Tailscale proxy identity.
3. Prove reader authentication on the Tailscale path: unauthenticated payload
   requests are denied (or redirected to sign-in for browsers), signed-in
   reads succeed, expired objects return 410, and cookies remain Secure.
4. From an unauthorized tailnet client and a public-internet vantage point,
   prove access is denied.
