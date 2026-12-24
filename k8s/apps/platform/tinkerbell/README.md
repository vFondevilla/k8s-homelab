# Tinkerbell on kube-lab

The management cluster runs the community Tinkerbell chart `v0.29.0` on
`worker01`, a Talos VM on Proxmox. It provides PXE and a RAM-based CaptainOS
installer for registered machines. The [management overlay](overlays/management/)
creates no hardware records, BMC jobs, workflows, Cluster API machines or
Talos installations.

The [provisioning inventory](../../../fleet/inventory/tinkerbell-provisioning/)
has a separate, manually synced Argo CD Application. The platform supplies
the restricted `tinkerbell-provisioning` namespace and [credential access](overlays/management/provisioning.yaml)
before the controller starts watching that namespace.

## Network and boot sequence

| Component | Configuration |
| --- | --- |
| UniFi `kube-lab` | VLAN 5, `10.2.0.0/24`, gateway and DHCP server `10.2.0.1`, dynamic leases `10.2.0.20` through `10.2.0.100`, advertised DNS `10.255.253.1` |
| Proxmox | The uplink and `vmbr0` pass VLAN 5 tagged to the worker VM. Client switch ports use `kube-lab` as the native network for untagged PXE firmware. |
| Talos | [worker01](../../../../talos/homelab/patches/nodes/worker/worker01.yaml) keeps `10.1.0.12` and its default route on `mgmt0`. The unnumbered VLAN link `pxe0` has MTU 1500. |
| Cilium | [Node configuration](overlays/management/kube-lab.yaml) allows VLAN tag 5 on `worker01` only. BGP advertises `10.253.0.50/32` to UniFi while there is a local service endpoint. |
| DNS and TLS | ExternalDNS creates a public, DNS-only Cloudflare record for `boot.fondevilla.io` pointing to the private service IP. cert-manager uses `letsencrypt-prod`. Reloader restarts Tinkerbell on certificate renewal. |

1. Leave UniFi DHCP enabled. Leave Network Boot, DHCP relay and boot options
   66/67 off. Do not start a second lease server. Smee listens locally via an
   ipvlan interface on `pxe0`. Its ProxyDHCP reply carries boot information
   with no lease. VLAN 7 belongs to a different network.
2. Smee ignores unknown PXE MACs. A known MAC with netboot disabled gets a
   refusal, and the script endpoint returns HTTP 403. An enabled x86-64 UEFI
   client downloads `ipxe.efi` over UDP 69, then iPXE gets its per-MAC script,
   kernel and initramfs over TCP 7080.
3. CaptainOS runs in RAM. The agent connects to `boot.fondevilla.io:42113`
   using gRPC with verified TLS. Use `https://boot.fondevilla.io:7443` for
   Tootles metadata. Use the DNS name for TLS, since the certificate covers
   the name. The kernel and initramfs come from a pinned OCI image volume.
   Allow DNS and outbound HTTPS for the agent image on GHCR.
4. Only the lab subnet can access the four load-balancer ports. DHCP stays
   on VLAN 5. The service preserves client addresses with
   `externalTrafficPolicy: Local`. The conversion webhook is internal.
   A separate netboot.xyz bench must have its own PXE policy or network.
   There is no catch-all boot menu on this VLAN.

## Deployment and updates

Argo CD automatically syncs `in-cluster-tinkerbell` from `main` with
server-side apply, pruning and self-healing. The management ApplicationSet
preserves changes to the live application's sync policy. If you pause it for
maintenance, re-enable auto-sync on the application afterward.
The retired `v0.22.1` chart targets a different interface and must not be
synced onto this installation.

1. Confirm the Proxmox uplink and VM NIC pass tagged VLAN 5 and that UniFi
   can route to the Cilium load-balancer range. Verify the cluster supports
   Kubernetes image volumes. The deployed worker uses Talos v1.13.6 and
   Kubernetes v1.36.2.
2. Apply the `VLANConfig` from the worker patch through the [Talos node
   configuration](../../../../talos/homelab/README.md). For an existing
   matching worker, the isolated link patch can be applied without a reboot.
   Use the homelab Talos credentials and Mike Farah's `yq` v4 from the repo root.

   ```sh
   node=talos/homelab/patches/nodes/worker/worker01.yaml
   vlan=$(yq 'select(.kind == "VLANConfig" and .name == "pxe0")' "$node")
   talosctl -e 10.1.0.11 -n 10.1.0.12 patch mc --mode=no-reboot --patch "$vlan" --dry-run
   talosctl -e 10.1.0.11 -n 10.1.0.12 patch mc --mode=no-reboot --patch "$vlan"
   talosctl -e 10.1.0.11 -n 10.1.0.12 get links pxe0
   ```

3. Render and check from the repo root with `kubectl` (Kustomize 5.8),
   Helm 4, Python 3 and PyYAML. The first render downloads the OCI chart.

   ```sh
   app=k8s/apps/platform/tinkerbell
   python3 -B "$app/tests/test_manifests.py"
   rendered=$(mktemp)
   kubectl kustomize --enable-helm "$app/overlays/management" > "$rendered"
   kubectl apply --server-side --dry-run=server -f "$rendered"
   kubectl diff --server-side -f "$rendered"
   rm -f "$rendered"
   ```

   On first install, create the `tinkerbell` and `tinkerbell-provisioning` namespaces from
   the rendered manifests before the server-side check.
   Expect a Pod Security warning for Smee's network capabilities. Review any
   other warnings and the diff. The pod drops all capabilities before adding
   `NET_ADMIN`, `NET_RAW` and `NET_BIND_SERVICE`. Keep access to the privileged
   `tinkerbell` namespace limited to platform administrators.
4. On first install or a VLAN change, apply `overlays/management/kube-lab.yaml`
   after the link exists. Restart only the Cilium agent on `worker01` to
   load the node configuration. Verify the replacement pod is Ready and its
   BGP session has recovered. This briefly interrupts local routing.
5. Merge upgrades outside active provisioning windows. The single replica
   uses `Recreate`. Verify that Argo CD reports the merged revision as
   `Synced` and `Healthy`, then check certificate readiness, the DHCP conduit
   and the advertised route.

Tinkerbell installs and migrates its own CRDs. The conversion webhook serves
legacy clients while Hardware, Workflow, Policy, Task and BMC Job use
`v1alpha2` storage. Keep deprecated CRD removal and lossy migrations disabled.
The service account can create CRDs and update only the named Tinkerbell CRDs.
It can watch credentials in the restricted `tinkerbell-provisioning` namespace. The release
namespace also holds webhook keys and migration backups. Keep unrelated
secrets out of both namespaces. Hardware references retain the default
deny-all policy. Review the allow list and corresponding namespaced RBAC
before adding a Talos bootstrap provider.

## Moving from metal-01

Before merging the backend change, check both namespaces for existing
inventory, queued or active work and credentials. Stop for a separate migration
if either already holds provisioning data. Changing the watch namespace does
not move resources. Schedule the change outside PXE activity.

The platform auto-sync creates the new namespace and credential RBAC in wave
`-1`. The configuration change restarts the single replica and the old
`tinkerbell-credentials` Role and RoleBinding are pruned. The [old namespace](overlays/management/metal-01.yaml)
stays protected from pruning and deletion until a separate retirement review.

Verify the rollout and the rendered `TINKERBELL_BACKEND_KUBE_NAMESPACE` value
before syncing the manual `argocd` root. Then review and sync the standalone
`tinkerbell-provisioning` Application without pruning. A root sync registers
the Application and its project. It does not enroll machines.

## Commissioning and verification

- Start from the [disabled Hardware example](../../../fleet/examples/tinkerbell/kube-lab-hardware.yaml).
  Record the actual PXE NIC, set a **fixed UniFi lease** for it and match
  `spec.networkInterfaces[MAC].ipam.ipv4` to the lease. Verify the firmware,
  installer and installed OS use that address. Different DHCP client IDs can
  get different addresses on the same NIC. Tootles identifies clients by
  source IP. A stale mapping can expose metadata to the next lease holder.
- Explicitly set `netboot.disabled: true` on every idle interface and
  `spec.workflows.disabled: true` while staging. Omitted flags can allow a
  boot. The `approved` label is descriptive. Disabling PXE does not disable
  metadata lookup. Do not stage sensitive user data on an unverified lease.
- For a boot-only check, use a diskless test client. Enable only that
  interface's netboot flag, leave workflows disabled and choose one-time
  UEFI network boot. Expect a UniFi lease, a Smee offer, iPXE, CaptainOS
  and a TLS connection. Disable netboot immediately afterward and remove
  any disposable record. Automatic discovery and enrollment are off.
- Treat VLAN 5 as trusted provisioning infrastructure. TFTP, the iPXE script
  and the boot images use plaintext. MAC and IP addresses are not proof of
  identity. The deployment does not configure AMT credentials or power actions.

Check the management cluster from an administrative shell.

```sh
kubectl -n tinkerbell get deploy,pods,svc,certificate
kubectl -n tinkerbell logs deploy/tinkerbell --since=15m | grep -E 'DHCP conduit ready|ProxyDHCP|ipxe/script|/images/'
kubectl -n tinkerbell get configmap tinkerbell -o jsonpath='{.data.TINKERBELL_BACKEND_KUBE_NAMESPACE}{"\n"}'
kubectl -n tinkerbell-provisioning get hardware.tinkerbell.org,tasks.tinkerbell.org,workflows.tinkerbell.org,jobs.bmc.tinkerbell.org
kubectl -n kube-system get pods -l k8s-app=cilium --field-selector spec.nodeName=worker01
```

Check from a client on `kube-lab`. DNS should resolve to `10.253.0.50` and
the TLS check should report successful verification and ALPN `h2`.

```sh
dig +short boot.fondevilla.io
curl -fsS http://10.253.0.50:7080/healthcheck
openssl s_client -connect boot.fondevilla.io:42113 -servername boot.fondevilla.io \
  -verify_hostname boot.fondevilla.io -verify_return_error -alpn h2 </dev/null
```

If PXE fails, check the VLAN, worker Cilium configuration and Smee logs
before changing DHCP. If the agent fails after boot, check DNS, the clock,
TLS and access to GHCR. To pause provisioning, disable netboot and workflows
on the affected records after checking for active work. Keep the controller
available for API conversion and leave UniFi leases intact.
