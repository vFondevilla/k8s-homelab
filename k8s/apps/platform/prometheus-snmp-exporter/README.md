# Prometheus SNMP Exporter

The Prometheus SNMP Exporter collects metrics from network devices.
This is the SNMP half of [VFO-72](https://linear.app/vfondevilla/issue/VFO-72/observability-integrate-network-devices-with-snmp-unpoller-and-syslog);
see [`../network-telemetry/README.md`](../network-telemetry/README.md) for
the device coverage/ownership map and rollout gates.

This component is not active in Argo CD.

## Overlay

The management overlay is `overlays/management/`.

The overlay installs chart `6.0.0` (exporter `v0.27.0`) in the `prom`
namespace.

Configuration model:

- `external-secret.yaml` renders the complete `snmp.yml` (modules + auth)
  into the `snmp-exporter-config` Secret via External Secrets. The
  community comes from the 1Password item `Network SNMP lab community`
  (field `community`); modules and walk parameters are reviewed in Git.
  The community never appears in a ConfigMap or in Git.
- `values.yaml` points the exporter at the secret-backed file
  (`--config.file=/etc/snmp_exporter/snmp.yml`) and annotates the pod for
  the platform reloader so a rotated community takes effect on refresh.
- Modules (validated live against the fleet with snmp_exporter v0.27.0):
  - `if_mib`: sysUpTime, interface speed/status, HC in/out octets,
    in/out errors and discards, with `ifName`/`ifDescr` lookups. No
    uncontrolled label churn sources (no ifAlias/ifPhysAddress).
  - `mikrotik-switch`: `if_mib` plus RouterOS CPU load, memory usage and
    health sensors (e.g. cpu-temperature).
- Scrape budget is bounded: 60 s interval, 15 s timeout per device
  (measured full walks finish in ~0.25 s).
- Targets (one owner per device/poll; Unpoller keeps the UniFi
  controller-API polls): MikroTik CRS305 `10.1.0.254`, USW-Pro-Max-48
  `10.1.0.147`, UniFi gateway `10.1.0.1`. TrueNAS `10.1.0.3` does not run
  an SNMP agent (measured) and is a documented device limitation.

## Render

Operate this command from the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/prometheus-snmp-exporter/overlays/management
```

Disposable checks (render + structural assertions) live in
`../network-telemetry/tests/run.sh`.

Do not add this component to Argo discovery until the VFO-72 rollout gates
pass (1Password item created, community rotated off `public`, live scrape
verification).
