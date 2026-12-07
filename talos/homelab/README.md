# Homelab Talos configuration

This directory defines the primary Talos and Kubernetes cluster:

- Kubernetes cluster name: `homelab`
- Kubernetes API: `https://kube.fondevilla.io:6443`
- Initial Talos API endpoint: `cp.fondevilla.io:50000`
- Initial control-plane address: `65.109.15.53`
- Migration control-plane address: `cp2.fondevilla.io` (`10.1.0.11`)
- Talos version: `v1.13.6`

The Kubernetes and Talos endpoints have different purposes. Kubernetes clients
and nodes use `kube.fondevilla.io:6443`. `talosctl` uses the DNS names of the
control-plane machines, starting with `cp.fondevilla.io:50000`.

The machine configurations are generated in layers:

1. Talos role base generated from `secrets.yaml`.
2. `patches/common.yaml` for settings shared by every node.
3. `patches/controlplane.yaml` for control-plane scheduling and isolation.
4. `patches/tailscale.secrets.yaml` for the encrypted Tailscale extension.
5. A patch under `patches/nodes/` for hardware and network settings specific to one node.

`secrets.yaml` and `patches/tailscale.secrets.yaml` use SOPS encryption with
the age recipient in [`../.sops.yaml`](../.sops.yaml).

## Encrypt generated secrets

After generating `homelab/secrets.yaml`, encrypt it in place from the `talos`
directory. SOPS automatically uses the age recipient configured in
`.sops.yaml`:

```sh
sops --encrypt --in-place homelab/secrets.yaml
```

Confirm that the file is encrypted before committing it:

```sh
sops filestatus homelab/secrets.yaml
```

The reported status should contain `"encrypted": true`. Do not commit the
plaintext file.

## Generate configurations

From the `talos` directory:

```sh
task gen-homelab
```

This writes reusable role bases under `homelab/generated/base/` and final
per-node configurations under `homelab/generated/nodes/`.

Generation must use the repository's mise-managed Talos version:

```sh
mise exec -- talosctl version --client
```

The client version, `--talos-version`, boot image, and installer image should
all be `v1.13.6`. Keep `--with-kubespan`: KubeSpan is part of the intended
cluster networking configuration.

## Bootstrap the first control plane

Both DNS records must exist before bootstrap:

```text
cp.fondevilla.io    A    65.109.15.53
kube.fondevilla.io  A    65.109.15.53
```

Boot the VM with the matching v1.13.6 HCloud image. An older maintenance image
cannot parse the v1.13 `KubeSpanConfig` document. If necessary, write this image
to the VM disk from Hetzner rescue mode:

```text
https://factory.talos.dev/image/4a0d65c669d46663f377e7161e50cfd570c401f26fd9e7bda34a0216b6f1922b/v1.13.6/hcloud-amd64.raw.xz
```

Apply the generated configuration while the new VM is in maintenance mode:

```sh
mise exec -- talosctl apply-config \
  --insecure \
  --nodes 65.109.15.53 \
  --file homelab/generated/nodes/controlplane.yaml
```

After the node installs and reboots, verify authenticated access:

```sh
mise exec -- talosctl \
  --talosconfig=homelab/generated/base/talosconfig \
  --endpoints=cp.fondevilla.io \
  --nodes=cp.fondevilla.io \
  version
```

Bootstrap etcd exactly once for the entire cluster:

```sh
mise exec -- talosctl \
  --talosconfig=homelab/generated/base/talosconfig \
  --endpoints=cp.fondevilla.io \
  --nodes=cp.fondevilla.io \
  bootstrap
```

Never run `bootstrap` when adding subsequent control-plane or worker nodes.

The generated configuration disables the built-in CNI and kube-proxy. Install
the repository's Cilium configuration after bootstrap; the node is expected to
remain `NotReady` until Cilium is running.

## Bootstrap platform applications

Before applying an Argo CD ApplicationSet, install the platform dependency
chain with the repository bootstrap script:

```text
Cilium
  -> 1Password Connect
    -> External Secrets Operator
      -> cert-manager
        -> Argo CD
```

The overlays use pinned chart versions and Kubernetes' embedded Kustomize Helm
integration. That integration currently requires Helm 3; the bootstrap command
uses mise to put Helm 3 on `PATH` even if the machine-wide Helm is v4:

```sh
mise x helm@3 -- talos/homelab/bootstrap-platform-apps.sh
```

The script is idempotent: it renders and server-side-applies the existing
control-plane overlays, then waits for each dependency to become ready before
continuing. It intentionally stops after Argo CD and does not apply an
ApplicationSet. It also adds the required `critical-only=true:NoSchedule`
toleration to foundational Deployments and StatefulSets, including CoreDNS and
the Cilium operator, so the platform can bootstrap on the tainted control-plane
node.

By default, the existing 1Password Connect credentials document and token in
the `Lab` vault are treated as the source of truth. The `op` CLI must be signed
in. To create a new Connect server only when those items do not already exist:

```sh
mise x helm@3 -- talos/homelab/bootstrap-platform-apps.sh \
  --create-1password-server
```

If the Kubernetes bootstrap Secrets already exist and should be reused:

```sh
mise x helm@3 -- talos/homelab/bootstrap-platform-apps.sh \
  --skip-1password-secrets
```

After the command completes, verify the platform before applying the desired
ApplicationSet:

```sh
kubectl get nodes
kubectl get pods -A
kubectl -n external-secrets get clustersecretstore 1password
kubectl -n argocd get applications,applicationsets
```

## Make this the default Talos context

The generated `talosconfig` is the source of truth, but normal administration
uses the default config at `~/.talos/config`. Back up the existing default,
remove any old `homelab` context, and merge the new one:

```sh
cp ~/.talos/config ~/.talos/config.before-homelab
mise exec -- talosctl config remove homelab
mise exec -- talosctl config merge homelab/generated/base/talosconfig
mise exec -- talosctl config context homelab
mise exec -- talosctl config endpoint cp.fondevilla.io
mise exec -- talosctl config node cp.fondevilla.io
```

If no default Talos config exists yet, skip the backup and removal commands and
run the merge directly. Verify the active defaults:

```sh
mise exec -- talosctl config info
mise exec -- talosctl version
```

Expected defaults:

```text
Current context: homelab
Endpoints:       cp.fondevilla.io
Nodes:           cp.fondevilla.io
```

After this, routine commands do not need `--talosconfig`, `--endpoints`, or
`--nodes`, for example:

```sh
mise exec -- talosctl health
mise exec -- talosctl dashboard
```

## Make this the default Kubernetes context

After bootstrap, merge the admin kubeconfig into the normal kubeconfig and give
the context a predictable name:

```sh
mise exec -- talosctl kubeconfig \
  --nodes cp.fondevilla.io \
  --force-context-name homelab
kubectl config use-context homelab
```

Verify that the client uses the public Kubernetes endpoint:

```sh
kubectl config view --minify
kubectl cluster-info
kubectl get nodes -o wide
```

The server should be `https://kube.fondevilla.io:6443`.

## Add a node

All additional nodes must be generated from the existing encrypted
`homelab/secrets.yaml`. Do not run `talosctl gen secrets` again: new secrets
would create a different cluster identity.

Assign every node a stable DNS name and create `patches/nodes/<node>.yaml` with
only that node's overrides. Include the node DNS name and IP in `machine.certSANs`
so authenticated Talos API access works through either address. For example:

```yaml
apiVersion: v1alpha1
kind: HostnameConfig
hostname: worker01.fondevilla.io
auto: off
---
machine:
  certSANs:
    - worker01.fondevilla.io
    - 192.0.2.20
  install:
    disk: /dev/disk/by-id/<stable-disk-id>
```

Then add a `talosctl machineconfig patch` entry to the `gen-homelab-nodes`
task, using `generated/base/worker.yaml` for workers or
`generated/base/controlplane.yaml` for control-plane nodes.

Regenerate all node configurations:

```sh
mise exec -- task gen-homelab
```

Boot the new machine with the same v1.13.6 schematic and apply its final
configuration in maintenance mode:

```sh
mise exec -- talosctl apply-config \
  --insecure \
  --nodes <new-node-ip> \
  --file homelab/generated/nodes/<node>.yaml
```

The node joins automatically using the existing cluster secrets and discovery
configuration. Do not bootstrap it. Verify it from an existing control plane:

```sh
mise exec -- talosctl get members
kubectl get nodes -o wide
```

### Additional control planes

Before adding more control-plane nodes, put `kube.fondevilla.io:6443` behind a
TCP load balancer whose backends are all healthy control-plane nodes. Do not
use DNS round-robin as the long-term Kubernetes API availability mechanism.

Add every control-plane DNS name as a Talos endpoint; a Talos API load balancer
is not required:

```sh
mise exec -- talosctl config endpoint \
  cp.fondevilla.io \
  cp2.fondevilla.io \
  cp3.fondevilla.io
```

The endpoint list belongs in the generated `talosconfig` workflow as well, so
`task gen-homelab` must not revert it. `config node` may contain one convenient
default node; individual commands can select another with `--nodes`.

Open the required control-plane traffic between nodes, including etcd and
KubeSpan/WireGuard traffic, while keeping the Talos API restricted to trusted
administration networks.

## Migrate the control plane to Proxmox

The planned replacement control plane is `cp2.fondevilla.io` at
`10.1.0.11/24`, running as a VM on `pve.fondevilla.io`. During migration the
cluster temporarily has two control-plane and etcd members. Both members are
required for quorum in that state, so do not reboot, upgrade, or perform
unrelated maintenance until the old member has been removed.

The Proxmox VM uses this Image Factory schematic:

```text
58e4656b31857557c8bad0585e1b2ee53f7446f4218f3fae486aa26d4f6470d8
```

It contains `siderolabs/iscsi-tools`, `siderolabs/qemu-guest-agent`, and
`siderolabs/tailscale`. Use the matching Talos v1.13.6 ISO:

```text
https://factory.talos.dev/image/58e4656b31857557c8bad0585e1b2ee53f7446f4218f3fae486aa26d4f6470d8/v1.13.6/metal-amd64.iso
```

Create the VM with a fixed MAC and a DHCP reservation for `10.1.0.11`. The
checked-in patch sets the hostname to `cp2.fondevilla.io` and aliases the fixed
VM NIC MAC as `mgmt0`. It configures the address statically on that alias, with
gateway and DNS at `10.1.0.1`. This handles the Proxmox boot-mode difference
where the maintenance ISO names the link `eth0` but installed Talos names it
`ens18`. Before applying the configuration, confirm the actual link and disk
names from maintenance mode:

```sh
mise exec -- talosctl --nodes 10.1.0.11 get links --insecure
mise exec -- talosctl --nodes 10.1.0.11 get disks --insecure
```

If necessary, adjust `patches/nodes/controlplane/cp2.yaml`, regenerate, and
validate it. Apply the configuration once the observed devices match:

```sh
mise exec -- task gen-homelab
mise exec -- talosctl validate \
  --config homelab/generated/nodes/cp2.yaml \
  --mode metal
mise exec -- talosctl apply-config \
  --insecure \
  --nodes 10.1.0.11 \
  --file homelab/generated/nodes/cp2.yaml
```

This node joins with the existing encrypted cluster secrets. Never run
`talosctl bootstrap` for `cp2`.

Before changing `kube.fondevilla.io`, require `cp2` to be Ready, both KubeSpan
paths to be up, two healthy non-learner etcd members, and both addresses in the
Kubernetes API EndpointSlice. Then change the Cloudflare DNS-only A record for
`kube.fondevilla.io` to `10.1.0.11` and validate the API from both the LAN and a
remote Tailscale client. Keep the Hetzner node running until the old DNS TTL has
expired and worker leases continue to renew through the new endpoint.

After validation, cordon and drain `cp`, move CoreDNS off it one replica at a
time, transfer etcd leadership to `cp2` if necessary, and remove the old node
with a graceful `talosctl reset`. Reset leaves etcd and wipes the old disk, so
take and verify an etcd snapshot before reaching that point. Finally delete the
Kubernetes node object, remove `cp.fondevilla.io` from DNS and from the generated
Talos endpoint list, and verify that `cp2` is the sole healthy etcd member.

Migration completed on 2026-07-22. `cp2.fondevilla.io` (`10.1.0.11`) is the
sole control-plane and etcd member, and `kube.fondevilla.io` resolves to
`10.1.0.11`. The retired external node was drained, removed from etcd, reset,
and deleted from Kubernetes.

### Additional workers

Generate workers from `generated/base/worker.yaml`. Workers are never added to
the `talosctl config endpoint` list because Talos endpoints must be
control-plane nodes. They may still be selected with `--nodes` for direct
administration.

## Routine regeneration and secret handling

- Commit patches, the Taskfile, encrypted `secrets.yaml`, and encrypted
  `patches/tailscale.secrets.yaml`.
- Do not commit generated machine configurations, `talosconfig`, kubeconfig, or
  decrypted secrets.
- Regenerate with `mise exec -- task gen-homelab` after changing a patch.
- Re-merge the generated Talos config only when its credentials have changed;
  ordinary endpoint changes can be made with `talosctl config endpoint`.
- Keep an offline backup of the encrypted secrets bundle and the age private
  key. Losing both prevents administrative recovery and safe node expansion.

## Critical workloads

The control plane is schedulable but carries the
`critical-only=true:NoSchedule` taint. Argo CD and other approved critical
workloads must select the critical node and tolerate the taint:

```yaml
nodeSelector:
  node-role.fondevilla.io/critical: "true"
tolerations:
  - key: critical-only
    operator: Equal
    value: "true"
    effect: NoSchedule
```

Do not apply the control-plane configuration until the critical workloads have
the toleration, or they may become unschedulable.
