# Talos configuration

[`homelab/`](homelab/README.md) contains the active cluster configuration.
The Talos API uses `cp2.fondevilla.io` (`10.1.0.11`), and the Kubernetes API
uses `https://kube.fondevilla.io:6443`. The cluster runs Talos `v1.13.6`.

The former `workload-cluster/` configuration used a different cluster identity,
Talos `v1.11.0`, and `https://k8s.fondevilla.io:6443`. The current cluster uses
node07, node08, and node09 as workers. The obsolete configuration and its
generation tasks were removed after live cluster checks on 2026-12-07.

## Configuration layout

```text
homelab/
  secrets.yaml                  # SOPS-encrypted cluster secrets
  patches/
    common.yaml                 # Shared machine and cluster configuration
    controlplane.yaml           # Control-plane configuration
    worker.yaml                 # Worker configuration
    tailscale.secrets.yaml      # SOPS-encrypted Tailscale configuration
    nodes/
      controlplane/*.yaml       # Configuration for each control-plane node
      worker/*.yaml              # Configuration for each worker node
  generated/                    # Gitignored files with embedded secrets
    base/                       # Role configurations and talosconfig
    nodes/                      # Final machine configurations
```

## Generate configuration

From the repository root, run:

```sh
mise exec -- task --dir talos gen-homelab
```

The task decrypts secrets through `sops exec-file` and applies the shared, role,
Tailscale, and node patches. `homelab/.gitignore` excludes the generated files.
Commit the encrypted secrets and patches.

See the [homelab guide](homelab/README.md) for node setup and administration.
