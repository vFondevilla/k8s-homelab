# Reader exposure — EXPLICIT GATE, nothing here is applied

The reader workload is finished and tested, but the **ingress exposure path is
not selected**. A user clarification is pending on whether the authenticated
payload reader must be reachable from LAN + Tailscale (like Grafana) or from
Tailscale only. Do not apply either option until the parent records the
answer.

Common to both options:

- The reader enforces its own bearer/session auth; the ingress adds no secret.
- HTTPS with a valid certificate on every path.
- No public/WAN exposure. No Garage port (3900/3901/3903) is ever routed.
- Grafana trace-to-logs payload links point at `https://<reader-host>/payloads/${payload_ref}`
  after a one-time in-browser reader sign-in (`/login`).
- The reader NetworkPolicy admits the Prometheus scraper, same-namespace
  health/maintenance traffic, and only the verified Tailscale Operator pod
  labels for this named Ingress. The LAN/Cilium source identity is unresolved;
  do not apply the LAN option until VFO-63's live identity check supplies it.

## Option A — LAN + Tailscale (`lan-and-tailscale.yaml`)

Matches the Grafana access requirement (LAN without a Tailscale client +
authorized tailnet clients). The proposed LAN hostname and certificate still
need review, the reader NetworkPolicy does not yet admit a guessed Cilium
identity, and the same WAN-reachability probe acceptance as Grafana is
required (VFO-63 RUNBOOK).

## Option B — Tailscale only (`tailscale-only.yaml`)

Tailnet-only via the existing Tailscale Operator ingress class. Operator
1.102.2 derives the HTTPS hostname from namespace and Ingress name when no
`spec.tls.hosts` is set; no TLS Secret is guessed. LAN users need a Tailscale
client, which the Grafana precedent does **not** require — hence the open
question. Tailnet tag ownership and ACL remain activation gates.

Selection owner: parent thread / user decision on VFO-73. After selection,
the chosen file moves into `overlays/management/` in a reviewed change.
