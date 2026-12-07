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

## Enable etcd metrics on cp2

The node-specific patch in `control-cluster-v2/patches/cp2.yaml` binds the etcd
metrics listener to `http://10.1.0.11:2381/metrics`. Apply it only to cp2,
which owns that address. The endpoint serves unauthenticated HTTP, so restrict
TCP port 2381 to the Prometheus scraper before enabling it.

From `talos/`, use the control cluster's admin credentials to stage the patch
on cp2. Talos merges the setting with the node's existing configuration.

```bash
talosctl patch machineconfig \
    --talosconfig control-cluster-v2/talosconfig \
    --endpoints 10.1.0.11 --nodes 10.1.0.11 \
    --patch @control-cluster-v2/patches/cp2.yaml --mode staged
```

Reboot cp2 during a maintenance window to activate the listener. The Kubernetes
API will be unavailable while this single control-plane node restarts.

```bash
talosctl reboot --talosconfig control-cluster-v2/talosconfig \
    --endpoints 10.1.0.11 --nodes 10.1.0.11
```

After the Prometheus overlay syncs, verify in Grafana Explore that
`up{job="kube-etcd",instance="10.1.0.11:2381"}` returns `1`.
