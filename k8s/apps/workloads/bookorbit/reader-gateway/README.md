# Private KOReader gateway

The Kindle uses `https://reader.apps.fondevilla.io`. nginx forwards the
approved KOReader requests to `bookorbit.bookorbit.svc.cluster.local:3000`.
Use the manual plugin setup in the [design](../DESIGN.md) so the Kindle
connects to the reader hostname. The web UI and plugin installation packages
remain on the private web hostname.

## Staging

This Kustomization is independent of Argo discovery and starts with zero
replicas. Rendering it locally is safe. Adding it to an active overlay can
allocate an IP, publish DNS and request a certificate even at zero replicas.

From the repository root, render with
`kubectl kustomize k8s/apps/workloads/bookorbit/reader-gateway`.
Run `python3 k8s/tests/test_bookorbit_reader.py -v` with PyYAML, kubectl,
nginx and OpenSSL installed. The HTTPS test uses loopback, a temporary
certificate, a fake BookOrbit server and synthetic credentials.

## Before activation

1. Confirm the application Service exists in the `bookorbit` namespace and
   accepts traffic from pods labeled `app.kubernetes.io/name=bookorbit-reader`
   on TCP 3000. Verify the app selector and CoreDNS labels match the policy.
2. During an approved GitOps rollout, keep the gateway stopped until Cilium
   assigns the dedicated Service a private address. Confirm it belongs to
   the management load balancer pool and differs from the shared ingress IP.
   Reserve the verified address with Cilium before granting access. Verify
   no NodePort, public proxy or port forward exists. Check DNS-only resolution,
   the `bookorbit-reader-tls` certificate and Reloader for certificate renewals.
3. Before travel access, check the `local-lan` StatefulSet and actual pods.
   On 17 December 2026, baseline Pod Security rejected both privileged
   containers despite a Ready connector condition. Require a running pod,
   an approved `10.253.0.0/24` route and a successful forwarding test.
   Check for the two Tailscale labels in the NetworkPolicy.
   Permit the travel router's identity to reach only
   the dedicated IP on TCP 443. Review broader tailnet grants, which are
   additive. Accept the route on the router, apply source NAT for the Kindle
   network and block access from that network to other homelab services.
4. The staged policy permits only the connector pods as gateway clients.
   For direct home Wi-Fi, add the verified Kindle address as a separate
   source in the ingress rule, with an address reservation and preservation
   of the source IP. Verify what Cilium sees on both paths before relying on
   the policy. Keep the gateway stopped if either source is ambiguous.
5. Enable one replica through the reviewed overlay. Confirm that the reader
   hostname returns 403 at the root and 401 for a request without credentials
   to `/api/v1/koreader/users/auth`. Check that an unrelated client cannot
   connect. Use the actual Kindle to test downloads and two-way sync.

## Stop or withdraw access

Remove the router grant and set the gateway replicas to zero through Git.
Verify the Service has no ready endpoints. Before releasing its IP, remove
any rules referring to it so the next service cannot inherit access.
The BookOrbit application, database and Calibre library stay in place.
