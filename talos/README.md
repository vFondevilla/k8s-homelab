# Talos Configs

## Secret management pattern

Secrets are extracted into a `secrets.yaml` bundle (via `talosctl gen secrets --from-controlplane-config`) and SOPS-encrypted. The full `controlplane.yaml`, `worker.yaml`, and `talosconfig` are gitignored — generated on demand.

Each cluster dir has:
```
<cluster>/
  secrets.yaml               # SOPS encrypted, commit this
  patches/
    controlplane.yaml        # non-secret machine/cluster config overrides, commit this
    network-extensions.yaml  # extra docs (LinkConfig, VLANConfig, etc.) to append, commit this
  controlplane.yaml          # gitignored, generated
  worker.yaml                # gitignored, generated
  talosconfig                # gitignored, generated
```

To regenerate configs after cloning or changing a patch:
```bash
task gen-<cluster-name>
```

The Taskfile task uses `sops exec-file secrets.yaml 'talosctl gen config ... --with-secrets {} ...'` — no manual decrypt/encrypt needed.

## Node-scoped patches

Changes that belong to a single node live in `<cluster>/patches/<node>.yaml` and are applied to that node's live config with a strategic merge, so the node's existing config is not overwritten. Run from `talos/` with the cluster's generated `talosconfig`:

```bash
talosctl patch machineconfig \
    --talosconfig control-cluster-v2/talosconfig \
    --nodes 10.1.0.11 \
    --patch @control-cluster-v2/patches/cp2.yaml
```

Never put a node-specific value (for example one node's IP) in a cluster's shared `patches/controlplane.yaml` — the Taskfile applies that patch to every control-plane node of the cluster.

### cp2 etcd metrics listener

`control-cluster-v2/patches/cp2.yaml` adds an unauthenticated etcd metrics listener bound to cp2's own address (`cluster.etcd.extraArgs.listen-metrics-urls: http://10.1.0.11:2381`), so a scraper can read `http://10.1.0.11:2381/metrics`.

Constraints:

- Apply to cp2 (10.1.0.11) only. On any other node etcd would try to bind an address it does not own.
- The listener has no authentication or TLS. Expose port 2381 only on a trusted network, restricted to the scraper (for example firewall rules on cp2 and the scraper path); never widen access.
- The setting takes effect across a reboot. Stage the patch and reboot during a maintenance window, touching only this one control-plane node:

```bash
talosctl patch machineconfig \
    --talosconfig control-cluster-v2/talosconfig \
    --nodes 10.1.0.11 \
    --patch @control-cluster-v2/patches/cp2.yaml \
    --mode staged
talosctl reboot --talosconfig control-cluster-v2/talosconfig --nodes 10.1.0.11
```
