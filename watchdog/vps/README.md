# VFO-77 VPS watchdog

This standalone Python watchdog runs on the VPS and keeps its state on the VPS. It does not depend on Kubernetes, TrueNAS, Garage, the management cluster, or Alertmanager for runtime credentials. A repository source search found no dedicated VPS watchdog/uptime service to reuse; installed services on the live VPS were not inspected.

This implements the VPS observer contract for [VFO-77](https://linear.app/vfondevilla/issue/VFO-77/observability-deploy-an-independent-vps-watchdog-for-lab-outages) and provides the heartbeat sender interface required by [VFO-76](https://linear.app/vfondevilla/issue/VFO-76/observability-configure-actionable-alerts-and-slack-delivery). VFO-63's reviewed ingress contract supplies the private write routes and the existing Telemetry Ingress Client credential item; the independent Slack webhook item is provisioned separately as described in [RUNBOOK.md](RUNBOOK.md).

## What it checks

- An authenticated `POST` to exactly one configured route from the VFO-63 write proxy allowlist: `/v1/traces`, `/v1/metrics`, `/v1/logs`, `/api/v1/write`, or `/loki/api/v1/push`. The synthetic payload is small and fixed by config. It does not probe backend admin paths. Only a direct 2xx is healthy; redirects and 401/403/404/405 fail the check. The default empty Loki push tests endpoint acceptance, not object-store durability.
- An operator-selected private HTTPS management URL for basic reachability.
- A fresh authenticated central heartbeat. The private receiver exposes `POST /heartbeat` for the heartbeat contract and authenticated `GET /status` for an operator. `GET /metrics` is unauthenticated for Prometheus compatibility and is reachable only on the configured private bind address.

The receiver must bind a specific VPS Tailscale interface address, never `0.0.0.0` or `::`. Firewall/Tailscale ACLs must allow only the central heartbeat sender and central Prometheus scraper to reach TCP 9787. Confirm that the VPS Tailscale address is stable and that the host firewall does not publish this port on WAN/LAN interfaces before activation.

## Heartbeat contract for VFO-76

Use Prometheus's always-firing `Watchdog` rule (`expr: vector(1)`) and an **Alertmanager native webhook**, repeated every minute. This tests rule evaluation and Alertmanager delivery through the private network. Do not replace it with a scheduled process that merely checks Alertmanager readiness.

VFO-76 must replace the existing Watchdog/null route, retaining unrelated Slack routes. The receiver name must be `vps-watchdog`. Merge this fragment into the existing secret-backed Alertmanager config (it is not a standalone deployment):

```yaml
route:
  routes:
    - receiver: vps-watchdog
      matchers: ['alertname="Watchdog"']
      group_by: [alertname]
      group_wait: 0s
      group_interval: 1m
      repeat_interval: 1m
receivers:
  - name: vps-watchdog
    webhook_configs:
      - url: https://<verified-vps-tailnet-name>:9787/heartbeat
        send_resolved: false
        max_alerts: 8
        http_config:
          follow_redirects: false
          authorization:
            type: Bearer
            credentials_file: /etc/alertmanager/secrets/vps-watchdog-heartbeat/token
```

Provision the shared random token as a namespace-local ExternalSecret and mount it with the Operator's `alertmanagerSpec.secrets` in VFO-76. The VPS copy is local in `/etc/vps-watchdog/secrets.env`; delivery does not require either side to fetch credentials from a secret service at runtime. Use a publicly trusted Tailscale hostname certificate, or supply the approved CA in Alertmanager `http_config.tls_config.ca_file` and Prometheus `tls_config.ca_file`.

The receiver accepts Alertmanager webhook **version `4`**, `receiver: vps-watchdog`, `status: firing`, and one to eight firing alerts with `labels.alertname: Watchdog`. `truncatedAlerts` must be zero. Alertmanager 0.28.0 emits the zero `endsAt` (`0001-01-01T00:00:00Z`) for firing alerts; those use the configured receive-age timeout. A nonzero `endsAt` must be timezone-qualified and in the future and additionally caps freshness. Alertmanager itself stops repeating an alert when Prometheus no longer refreshes it and the alert expires. The receiver persists the receive time and applicable deadline; a heartbeat becomes unhealthy at the earlier deadline. Resolved, expired, malformed, truncated and unrelated alerts cannot refresh health. The route token and private network access identify the authorized sender; labels alone do not authenticate it.

A `202` means accepted and persisted. Bad authorization is `401`; invalid JSON/webhook is `400`; bodies over 4 KiB are `413`; other paths return `404`. The receiver uses its configured TLS certificate/key on the tailnet listener. Stage certificate files locally at `/etc/vps-watchdog/tls/fullchain.pem` and `privkey.pem`, readable only by the required service identities. Do not send the bearer token over plaintext HTTP. VFO-76 must verify actual webhook size, expiry cadence, rule evaluation, route ordering, successful 202 responses and delivery failure/recovery against the pinned Alertmanager, including the delay until Alertmanager expires an unrefreshed firing alert. Silence or inhibition of Watchdog intentionally causes an independent outage alert; coordinate maintenance on the VPS.

VFO-76 should monitor the receiver's heartbeat age, last completed watchdog tick, `up` for this scrape target, and the pinned Alertmanager's actual webhook failure metrics. No custom cron-emitter metric is supplied by this component. A healthy `/metrics` process alone does not establish that observation cycles are completing. The watchdog's independent timeout detects the loss of central alert delivery when Prometheus or Alertmanager cannot send their own alert.

Central Prometheus may scrape `https://<VPS-tailnet-IP>:9787/metrics` while the VPS is available. That endpoint exposes watchdog up, pending notification count, heartbeat timestamp and check state; it contains no credentials. Keep this scrape target private and configure Prometheus to trust the receiver certificate. A sample scrape job is in [RUNBOOK.md](RUNBOOK.md).

## Configuration and local validation

The checked-in staging playbook is intentionally outside Ansible's default task flow and does not start, enable, or stop the unit. Fill the private URLs and VPS Tailscale address only after verifying them on the VPS. It does not create secrets or activate the service.

Run the local tests with only fake credentials and local sinks:

```sh
ALERTMANAGER_BINARY=/path/to/alertmanager-0.28.0 \
python3 -m unittest discover -s watchdog/vps/tests -v
```

The optional `ALERTMANAGER_BINARY` runs the documented route against a disposable real Alertmanager 0.28.0; without it that test is explicitly skipped. OpenSSL enables the local TLS handshake-isolation test. The tests include native Alertmanager webhook fixtures, stale-heartbeat restart behavior, redirect denial, total request deadlines, and receiver responsiveness during slow probes/Slack delivery. The tests do not contact the lab endpoints, Slack, 1Password, a cluster, or a real service. They establish simulated behavior, not live routing, DNS, authentication or delivery.
