# Talos system-log forwarding (gated stage)

Kubernetes pod logs and Kubernetes events do **not** cover Talos node service
logs (truyard, apid, kubelet wrapper messages, kernel messages). Talos has no
journald, so nothing in the pod pipeline can claim those streams. This stage
forwards them from a separate, explicitly gated source.

## Exact source, format, and transport

- Source files (per node, host filesystem):
  - `/var/log/messages` — Talos system/service log, plain text.
  - `/var/log/kmsg.log` — kernel message log, plain text.
- Format: plain text lines (no CRI envelope). No parser stage is applied;
  entries keep collection timestamps because these files carry no reliable
  per-line timestamp contract that was verified here.
- Transport: `loki.source.file` tail inside the existing `alloy-logs`
  DaemonSet (same node ownership model, same positions storage, same
  `loki.write` endpoint). No new daemonset, no syslog UDP hop.

## Why this is gated and not enabled

None of the following could be verified from this environment (no cluster or
node access), so the snippet is **not** merged into the node-collector config:

1. Path existence and naming on the actual Talos version in use.
2. File permissions: these files are root-owned; the non-root Alloy tailer
   (uid 65534) may not be able to read them. If unreadable, the fix is a
   narrow group/ACL on the two files, not a privileged daemonset.
3. Rotation behavior of `/var/log/messages` on Talos (rename vs truncate)
   and whether the tailer survives it without loss or duplication.
4. Whether the additional host mount (`/var/log` read-only) is acceptable
   under the namespace PodSecurity policy alongside the existing
   `/var/log/pods` mount.

Each item is a measured gate to close before merging `talos-syslog.alloy` into
`../node-collector/values.yaml` (and adding the matching `host-etc-log`
hostPath volume/mount). Until then, node service logs have no owner and that
gap is stated, not papered over.

## Enabling after the gates pass

1. Append the component block from `talos-syslog.alloy` to the node-collector
   config.
2. Add the `host-etc-log` hostPath (`/var/log`, `readOnly: true`, type
   `Directory`) to `controller.volumes.extra` and `alloy.mounts.extra`.
3. Re-run `../tests/verify.sh` and extend the runtime fixture with a plain
   text file scenario before cutover sign-off.
