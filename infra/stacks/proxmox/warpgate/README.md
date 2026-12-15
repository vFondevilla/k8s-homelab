# Warpgate pilot

This stack runs Warpgate v0.30.6 on Debian 13 amd64 in an unprivileged LXC on
`pve` (10.1.0.5). The guest uses one core, 256 MiB RAM, 128 MiB swap and a
2 GiB root disk on `local-lvm`. SQLite, certificates and application data
live on that disk. Session recording starts disabled.

## Provision

1. Reserve a static guest IP outside the DHCP pool on the untagged
   `10.1.0.0/24` LAN. Create an internal A record for
   `warpgate.fondevilla.io` at that IP. CT 105 was free during implementation.
   Check it again with `ssh root@10.1.0.5 pvesh get /cluster/nextid` and
   override `vm_id` if needed.
2. Copy `terraform.tfvars.example` to `terraform.tfvars`. Supply the reserved
   IP and paths to the trusted PEM certificate chain and unencrypted key.
   Keep the key outside Git. The Proxmox node must trust the issuing CA and
   reach TCP 8888 from the LAN. A changed certificate triggers installation
   on the next apply.
3. Copy `.env.op.example` to `.env.op` and set the API token reference.
   Trust the Proxmox API CA and verify the SSH host key for `root@10.1.0.5`.
   The token needs template download and CT creation permissions. Provisioning
   uses key-based SSH to the node and `pct exec` inside the guest.
4. From this directory, run `task init` and `task plan`, review the saved plan,
   then run `task apply`. Apply checks HTTPS with hostname and CA verification
   and takes a stopped-container backup on Proxmox storage `local`.

## First sign-in

Open https://warpgate.fondevilla.io:8888/@warpgate/ and sign in as `admin`. Retrieve the
bootstrap password over a private terminal using
`ssh root@10.1.0.5 pct exec 105 -- cat /root/warpgate-bootstrap-password`.
Substitute the actual CT ID throughout if you override it. Rotate the
password, remove the bootstrap file, enroll an OTP authenticator, and require
password plus OTP for the admin's enabled login methods. Verify a fresh login
before closing the enrollment session.

Create one target with a restricted upstream account, assign it to a dedicated
role, and grant a test user only that role. Verify the user can open the target
and cannot access the admin UI. Native SSH listens on TCP 2222 and the Kubernetes
proxy listens on TCP 8443. The guest firewall admits HTTPS (8888), SSH (2222),
and Kubernetes (8443) from both `10.1.0.0/24`
and `10.1.1.0/24`. For routed VPN
clients, add the specific VPN source CIDR to the allowlist in `install.sh`.

For the `homelab` Kubernetes target, the kubeconfig server is
`https://warpgate.fondevilla.io:8443/homelab`. Use the client credentials issued
by Warpgate and keep server TLS verification enabled. Port 8888 serves the web
UI; it is not the Kubernetes proxy port.

The live `homelab` target uses certificate authentication and grants access only
to the Warpgate `admin` role. Upstream TLS is required and certificate
verification is enabled. Its Kubernetes CA is installed in the guest at
`/usr/local/share/ca-certificates/homelab-kubernetes.crt`; run
`update-ca-certificates` and restart Warpgate after installing or replacing it.
Keep the target's client certificate, private key, and generated client
kubeconfigs outside Git; target settings and credentials live in Warpgate's
database and are not provisioned by this stack.

## Backups and capacity

Before a binary upgrade, the provisioner runs
`vzdump <CTID> --mode stop --storage local --compress zstd` on the node.
It takes another backup after the HTTPS check. Both operations briefly stop
the guest. Use the same command after MFA enrollment or target changes.
Monitor free space on `local` and copy retained backups to protected off-host
storage. To test recovery, restore to a free ID on an isolated network before
booting the restored guest, since the archive preserves the static IP.

Set `memory_mb = 512` if representative sessions cause swapping or OOM
events. Before enabling replay, increase the root disk in Terraform to at
least 4 GiB, apply, and set recording retention for the available space.

## Deployed certificate and DNS

The pilot uses CT 105 at `10.1.0.81`. UniFi serves the LAN A record for
`warpgate.fondevilla.io`. ExternalDNS publishes the same private address in
Cloudflare as a DNS-only A record. If `guest_ip` changes, update both UniFi
and [the static DNS records](../../../../k8s/apps/platform/external-dns/overlays/management/records-values.yaml).

The `homelab` Kubernetes context holds the Certificate
`warpgate/warpgate`, issued through `letsencrypt-prod`. After cert-manager
renews it, refresh the local inputs from the stack directory, then run the
stack plan and apply to install the renewed certificate in the guest.

```sh
umask 077
mkdir -p .local
kubectl --context homelab -n warpgate get secret warpgate-tls \
  -o jsonpath='{.data.tls\.crt}' | base64 -d > .local/fullchain.pem
kubectl --context homelab -n warpgate get secret warpgate-tls \
  -o jsonpath='{.data.tls\.key}' | base64 -d > .local/key.pem
```
