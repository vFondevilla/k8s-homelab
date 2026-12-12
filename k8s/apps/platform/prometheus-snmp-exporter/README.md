# Prometheus SNMP Exporter

The SNMP half of staged VFO-72; see
[`../network-telemetry/README.md`](../network-telemetry/README.md) for measured
inventory, ownership, syslog and rollout gates. This overlay is not active in
Argo CD.

## Overlay

Management installs chart 6.0.0 (exporter v0.27.0) in namespace `prom`.

- `external-secret.yaml` renders `snmp.yml` into the ESO-managed
  `snmp-exporter-config` Secret. The v2c community comes from 1Password and is
  JSON encoded into a valid YAML scalar; CR/LF input is rejected. Neither the
  credential nor SNMP config is placed in a ConfigMap or Git as a secret.
- The regular overlay requires only the v2c community item. The optional
  `staged/compose_authpriv.py` adds the separate `Network SNMP v3 authPriv`
  credential contract and a version-3 SHA/AES profile to a rendered overlay.
  It changes no ServiceMonitor. Do not compose or select it until each device
  succeeds with approved authPriv credentials; discovery alone is not proof.
  Missing v3 items cannot block the v2c fallback, which remains gated on
  community rotation and secure secret storage.
- `values.yaml` mounts the Secret at
  `/etc/snmp_exporter/snmp.yml`, configures 60-second intervals and 15-second
  scrape timeouts, and triggers reload on secret changes.
- `self-monitor.yaml` scrapes the exporter metrics endpoint independently of
  the per-device SNMP walks. Its rendered job label is
  `prometheus-snmp-exporter`, matching the staged health rules. Device targets
  use `job="snmp-devices"` and target relabeling for `device` and `instance`, so
  Prometheus-generated `up` and `scrape_*` series retain each device identity.
  A target failure cannot masquerade as an exporter failure.
- `if_mib` collects sysUpTime, speed/status, high-capacity octets, errors and
  discards with `ifName`/`ifDescr` lookups; it omits ifAlias/ifPhysAddress.
  The MikroTik module adds RouterOS CPU, memory and health sensors. Its
  `sysUpTime` metric is a raw TimeTicks gauge (hundredths of a second); the
  ten-minute restart threshold is therefore 60,000 ticks.
- Targets are MikroTik CRS305 `10.1.0.254`, USW-Pro-Max-48 `10.1.0.147` and
  UniFi gateway `10.1.0.1`. TrueNAS `10.1.0.3` was silent to read-only SNMP
  probes and remains excluded until an agent change is separately approved.
  Unpoller remains the only UniFi controller-API poll owner.

Prior read-only staging evidence using exporter v0.27.0 returned interface
metrics on the three SNMP-responsive devices and MikroTik CPU temperature;
reported full walks took roughly 0.13–0.25 seconds. This does not establish
v3 authentication or current live state. The disposable config runtime test
evaluates the Go-template/Sprig functions with Helm and synthetic
quote/backslash credentials, checks CR/LF rejection, and starts the pinned
exporter with both the standalone v2c config and optional v3 composition.
Live ESO reconciliation remains a gate. A loopback exporter fixture and real
Prometheus prove distinct device `up`/`scrape_*` series; neither test contacts
devices.

## Render and validation

From the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/prometheus-snmp-exporter/overlays/management
SNMP_EXPORTER_BIN=/path/to/snmp_exporter-v0.27.0 \
  k8s/apps/platform/network-telemetry/tests/run.sh
```

The shared test harness renders both overlays, checks generated ServiceMonitor
job labels and runs `promtool` rule tests. Keep this component unregistered
until the VFO-72 secret, device, collector, Cilium and capacity gates pass.

To inspect the optional v3 composition without activating it:

```sh
kustomize build --enable-helm k8s/apps/platform/prometheus-snmp-exporter/overlays/management > /tmp/snmp-v2.yaml
python3 k8s/apps/platform/prometheus-snmp-exporter/staged/compose_authpriv.py /tmp/snmp-v2.yaml /tmp/snmp-with-authpriv.yaml
```

This produces credential references, not credentials. The final source overlay
and each device's selected profile still need review before GitOps activation.
