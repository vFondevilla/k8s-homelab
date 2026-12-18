# Private KOReader gateway

Use `https://reader.apps.fondevilla.io` with the matching unconfigured
[BookOrbit v3.13.0 plugin](https://github.com/bookorbit/bookorbit/tree/v3.13.0/koreader-plugin#install-manual).
Enter the server without an API suffix, then enter the separate KOReader
credentials from the password manager. Enable **Auto-sync** and **Two-way
highlights & bookmarks**. Keep the HTTP proxy and built-in progress sync
off. Use the original EPUB and run **Sync now** after offline changes.

## Deployment and verification

The standalone Kustomization defaults to zero. The management overlay
selects one replica. To stage a fresh install or withdraw the reader, set
the overlay's `bookorbit-reader` replica count to zero through Git. Keep the
Service reservation while any access rules still refer to the address.

- Confirm `in-cluster-bookorbit` is Synced and Healthy, and verify the
  actual gateway pod and EndpointSlice. The independent DNS-only name
  must point to `10.253.0.138`. Check the `bookorbit-reader-tls` certificate,
  Reloader and the live TLS chain. The web ingress remains on `10.253.0.131`.
- Check that TCP 443 is the only service port and has no NodePort.
  `externalTrafficPolicy: Local` preserves the home peer and limits BGP
  advertisements to nodes with a serving pod. Kubernetes separately
  allocates a health-check port. Keep the two home ranges on the Service
  and in the CiliumNetworkPolicy and nginx peer check. These include the
  TrueNAS subnet router's addresses. The standard NetworkPolicy defaults ingress to
  deny and restricts egress. Check for unexpected same-namespace access
  directly on the gateway pod after Cilium upgrades.
- From home Wi-Fi and a Tailscale client routed through TrueNAS, check for
  403 at the root and 401 without credentials at `/api/v1/koreader/users/auth`.
  Try a source outside both access paths with the right SNI and Host.
  It should fail to connect. The gateway may only initiate DNS queries
  and TCP 3000 to the app. It has no database access.
- With a non-admin login, test the catalog and download the original EPUB.
  Check missing-credential requests again after the download. Verify setup,
  credentials, device management and plugin packages remain blocked.
  Check progress and annotations in both directions after a writer restart.

Run `python3 k8s/tests/test_bookorbit_reader.py -v` from the repository root.
Its loopback test uses a fake upstream and synthetic credentials. It does
not verify live DNS, networking, authentication or a physical Kindle.

## Tailscale through TrueNAS

Accept the approved `10.253.0.0/24` subnet route on the Tailscale client.
Confirm TrueNAS is the active router during testing. The gateway sees
the router's LAN address after source NAT. Control individual peers in
tailnet policy. For a Kindle behind a travel router, limit that router
to `10.253.0.138:443` and check for broader grants. Phones using the web
reader need access to the shared web ingress instead. No public tunnel
is configured.
