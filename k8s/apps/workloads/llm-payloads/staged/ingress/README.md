# Reader access: LAN and Tailscale

The user selected authenticated HTTPS on **both LAN and Tailscale** on
2026-12-04, matching Grafana. LAN access must work without a Tailscale client;
authorized tailnet clients must also be able to retrieve payloads. The access
decision is resolved. Live network verification and activation remain open.

`kustomization.yaml` selects `lan-and-tailscale.yaml`, containing the Cilium
LAN Ingress and the Tailscale Ingress. This staged composition is not included
in the reader's management overlay or registered with Argo.

## Authentication and links

- The reader enforces bearer/session authentication on both paths. A private
  network or a Grafana login does not bypass reader authentication.
- Every browser path uses HTTPS with a valid certificate. Reader sign-in is
  `/login`; payload links carry only `/payloads/<opaque-ref>`, never a token,
  signed URL or payload body. Separate hostnames require separate sign-ins.
- No public/WAN exposure is allowed. Garage S3/admin/RPC ports are not routed
  through these Ingresses.
- Grafana opens the link in the user's browser. Select a canonical reader
  hostname that resolves and routes privately from **both** LAN and Tailscale.
  The staged LAN candidate is `llm-payloads.apps.fondevilla.io`; its DNS and
  certificate have not been verified. If tailnet users reach it through a LAN
  subnet route, verify private DNS and authorized subnet routing. Do not add a
  public fallback. PR61 keeps its hostname placeholder until this is proven.

The pinned Tailscale Operator 1.102.2 derives the independent HTTPS endpoint
from namespace and Ingress name when `spec.tls.hosts` is omitted:
`llm-payloads-llm-payload-reader-tailscale-ingress.<tailnet>.ts.net`.
Record the actual status hostname and certificate; do not invent a tailnet
suffix or TLS Secret. Tailnet tag ownership and ACLs remain activation gates.

## Required activation evidence

1. Verify the canonical hostname, private DNS/routing and trusted certificate
   from a LAN browser without Tailscale and a remote authorized tailnet client.
   Verify the independent Tailscale endpoint as well.
2. Verify Cilium's actual ingress source identity and add the narrow reader
   policy allowance in the reviewed activation composition. The base policy
   currently admits the named Tailscale proxy, Prometheus and local maintenance;
   it does **not** yet admit an unverified Cilium identity. Rendering both
   Ingresses does not prove that the LAN path can reach the reader.
3. Compose the selected Ingresses and verified policy with the management
   overlay only after the remaining VFO-73/VFO-63 gates pass. Confirm the
   Tailscale proxy labels, ACLs and LAN load-balancer scope.
4. On both networks, prove reader authentication: unauthenticated payload
   requests are denied, signed-in reads succeed, expired objects return 410,
   and cookies remain Secure. Follow the actual Grafana payload link in both
   contexts, including reader sign-in. Record the canonical hostname for PR61.
5. From an unauthorized tailnet client and a public-internet vantage point,
   prove access is denied. No ingress, DNS, policy, credential or Tailnet live
   changes are performed by this source-only draft.
