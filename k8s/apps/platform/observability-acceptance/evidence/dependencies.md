# Rollout and test dependency order

1. **VFO-62 baseline:** verify live inventory, versions, Prometheus growth separately from snapshots, TrueNAS free space/iSCSI latency, active policies and source ownership. Baseline PR37 is not live proof.
2. **Foundations:** VFO-63 access/secrets and VFO-64 Garage. Verify actual TLS, auth, per-bucket keys and both metadata/data volumes; preserve old volumes and retained PVs.
3. **Backends and transport:** VFO-65 Prometheus, VFO-66 Loki, VFO-67 Tempo, VFO-68 gateway. Keep Prometheus namespace `prom`; verify migration rollback and telemetry contract against actual config. PR52 contract is the gateway source of truth.
4. **Collection owners:** VFO-69 management log cutover, VFO-70 tenant/VPS clusters, VFO-71 hosts, VFO-72 network. Gate each source on exactly one owner. PR68 replaces rejected tenant draft PR62; it remains unregistered. Verify both collector namespaces' credentials/config, CSI group ownership and kubelet CA/SAN before onboarding; keep its OTLP candidate unselected.
5. **Application payloads:** VFO-73 and VFO-74 plus VFO-15. Actual PR49/PR56 tests are prerequisites; PR49 remains unregistered. Reader access is HTTPS on LAN and Tailscale, no WAN; browser/DNS/TLS/Cilium/ACL and 200/401/410 tests remain live gates.
6. **Operations:** VFO-75 Grafana, VFO-76 alerting, VFO-77 watchdog. PR67 replaces rejected PR64 as the reviewed alerting draft; its loopback tests do not establish live alert acceptance. Prepare the heartbeat token mount and verify the private endpoint before selecting its Alertmanager config. PR61 source/API checks do not prove browser access. Watchdog must still fire when management is unavailable.
7. **VFO-78 acceptance:** complete live coverage, correlation, capacity, failure, retention, access, recovery, maintenance and representative soak evidence using the report template. Leave VFO-78, VFO-12 and VFO-15 open until each issue's criteria are met.

## Rejected and superseded source

PR68 is the tenant/VPS replacement for rejected PR62. PR67 is the alerting replacement for PR64; PR63 was previously superseded by PR64. PR38 Garage failed parent render/API review; PR41 is the reviewed replacement source. PR40/48 remain open drafts, not deployments. Verify current issue/PR state before acting because this index is a dated snapshot.
