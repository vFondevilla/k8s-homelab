# VFO-77 VPS watchdog

This standalone Python watchdog runs on the VPS and keeps its state on the VPS. It does not depend on Kubernetes, TrueNAS, Garage, the management cluster, or Alertmanager for runtime credentials. A repository source search found no dedicated VPS watchdog/uptime service to reuse; installed services on the live VPS were not inspected.

This implements the VPS observer contract for [VFO-77](https://linear.app/vfondevilla/issue/VFO-77/observability-deploy-an-independent-vps-watchdog-for-lab-outages) and provides the heartbeat sender interface required by [VFO-76](https://linear.app/vfondevilla/issue/VFO-76/observability-configure-actionable-alerts-and-slack-delivery). VFO-63's reviewed ingress contract supplies the private write routes and the existing Telemetry Ingress Client credential item; the independent Slack webhook item is provisioned separately as described in [RUNBOOK.md](RUNBOOK.md).

## What it checks

- An authenticated `POST` to exactly one configured route from the VFO-63 write proxy allowlist: `/v1/traces`, `/v1/metrics`, `/v1/logs`, `/api/v1/write`, or `/loki/api/v1/push`. The synthetic payload is small and fixed by config. It does not probe backend admin paths. Only a 2xx is healthy; 401/403/404/405 fail the check.
- An operator-selected private HTTPS management URL for basic reachability.
- A fresh authenticated central heartbeat. The private receiver exposes `POST /heartbeat` for the heartbeat contract and authenticated `GET /status` for an operator. `GET /metrics` is unauthenticated for Prometheus compatibility and is reachable only on the configured private bind address.

The receiver must bind a specific VPS Tailscale interface address, never `0.0.0.0` or `::`. Firewall/Tailscale ACLs must allow only the central heartbeat sender and central Prometheus scraper to reach TCP 9787. Confirm that the VPS Tailscale address is stable and that the host firewall does not publish this port on WAN/LAN interfaces before activation.

## Heartbeat contract for VFO-76

Send once per minute over HTTPS to `https://<VPS-tailnet-IP-or-private-name>:9787/heartbeat`:

```http
POST /heartbeat HTTP/1.1
Authorization: Bearer <VPS_WATCHDOG_HEARTBEAT_TOKEN>
Content-Type: application/json

{"schema":"vfo77-heartbeat/1","source":"central-alerting"}
```

The token is a random, separately provisioned shared secret. The VPS copy is local in `/etc/vps-watchdog/secrets.env`; the central sender receives the same token through its own protected secret mount. Neither side depends on a runtime lookup from the management cluster. A `202` means accepted and persisted. Bad authorization is `401`; invalid JSON/schema/source is `400`; bodies over 4 KiB are `413`; other paths return `404`; unsupported methods return `405`. No GET liveness route exists. The receiver uses its configured TLS certificate/key on the tailnet listener. Stage certificate files locally at `/etc/vps-watchdog/tls/fullchain.pem` and `privkey.pem` with the key readable only by root and the watchdog group. Configure the central sender to trust that certificate. Do not send the bearer token over plaintext HTTP.

VFO-76 should emit this request on a one-minute schedule from the central alerting path, and expose vfo77_heartbeat_delivery_success{target="vps-watchdog"} as 1 only after a 202, otherwise 0. It must verify the central alert pipeline (for example, require Alertmanager's private authenticated health/config readiness check before sending); if the check fails, do not send a heartbeat. The payload source is fixed to central-alerting; avoid putting alert labels or user data in it. The watchdog never treats a heartbeat 401/405 as evidence that telemetry is healthy.

VFO-76 should alert on both an explicit delivery failure and a dead emitter. For example:

```yaml
groups:
  - name: vps-watchdog-heartbeat
    rules:
      - alert: Vfo77HeartbeatDeliveryFailed
        expr: vfo77_heartbeat_delivery_success{target="vps-watchdog"} == 0
        for: 2m
        labels:
          severity: critical
      - alert: Vfo77HeartbeatEmitterMissing
        expr: absent_over_time(vfo77_heartbeat_delivery_success{target="vps-watchdog"}[3m])
        labels:
          severity: critical
```

Route these alerts through the normal central Alertmanager path. The watchdog's own heartbeat timeout remains the independent fallback when central alerting cannot deliver its alert.

Central Prometheus may scrape `https://<VPS-tailnet-IP>:9787/metrics` while the VPS is available. That endpoint exposes watchdog up, pending notification count, heartbeat timestamp and check state; it contains no credentials. Keep this scrape target private and configure Prometheus to trust the receiver certificate. A sample scrape job is in [RUNBOOK.md](RUNBOOK.md).

## Configuration and local validation

The checked-in staging playbook is intentionally outside Ansible's default task flow and does not start, enable, or stop the unit. Fill the private URLs and VPS Tailscale address only after verifying them on the VPS. It does not create secrets or activate the service.

Run the local tests with only fake credentials and local sinks:

```sh
python3 -m unittest discover -s watchdog/vps/tests -v
```

The tests do not contact the lab endpoints, Slack, 1Password, a cluster, or a real service. They establish simulated behavior, not live routing, DNS, authentication or delivery.
