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
- Grafana span links point at `https://<reader-host>/payloads/${payload_ref}`
  after a one-time in-browser reader sign-in (`/login`).
- NetworkPolicy already restricts reader ingress to the `observability-ingress`,
  `tailscale` and `llm-payloads` namespaces.

## Option A — LAN + Tailscale (`lan-and-tailscale.yaml`)

Matches the Grafana rule (LAN without a Tailscale client + authorized
tailnet clients). Requires a LAN-reachable hostname and certificate, and the
same WAN-reachability probe acceptance as Grafana (VFO-63 RUNBOOK).

## Option B — Tailscale only (`tailscale-only.yaml`)

Tailnet-only via the existing tailscale-operator ingress class. Simpler
certificate and firewall story; LAN users need a Tailscale client, which the
Grafana precedent does **not** require — hence the open question.

Selection owner: parent thread / user decision on VFO-73. After selection,
the chosen file moves into `overlays/management/` in a reviewed change.
