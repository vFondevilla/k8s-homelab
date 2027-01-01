# docker-core

VM 107 on `pve` runs Debian 13, Docker Engine and Compose with 2 vCPUs,
4 GiB RAM and a 40 GiB disk on `vm-ssd-500gb`. It starts at host boot.
The static address `10.1.0.83/24` on `vmbr0` is outside the UniFi DHCP pool.
The guest permits SSH and the two HTTPS ports from `10.1.0.0/24` and
`10.1.1.0/24`. Review the guest's [firewall](install.sh) before publishing
additional ports.

| Service | LAN endpoint | Managed by |
| --- | --- | --- |
| Portainer Business Edition | [Admin UI](https://10.1.0.83:9443) | [Host Compose project](../../../../docker-compose/portainer/compose.yaml) |
| 1Password Connect | [API health](https://10.1.0.83:8443/health) | [Compose stack](../../../../docker-compose/1password-connect/compose.yaml) tracked by Portainer GitOps |

The VM shares the [Kubernetes Connect](../../../../k8s/apps/platform/1password-connect/README.md)
server identity. Existing tokens work on both APIs. The VM has its own sync
process and encrypted cache. Clients keep using their configured endpoint
until you explicitly switch them. There is no automatic failover.

## Manage Compose services through Git

Portainer polls the public [k8s-homelab](https://github.com/vFondevilla/k8s-homelab)
repository every five minutes. Its administrator-only Git source uses verified
HTTPS without a GitHub token. Each stack selects a branch and Compose path.
The `1password-connect` stack uses `refs/heads/main`,
`docker-compose/1password-connect/compose.yaml` and `GUEST_IP=10.1.0.83`.
Portainer 2.45 schedules polling on the shared source.

1. Change the Compose file in a PR. Validate it from the repository root with
   `GUEST_IP=10.1.0.83 docker compose -f docker-compose/1password-connect/compose.yaml config -q`.
2. Review and merge to `main`. Anyone who can change the deployed Compose
   definition can mount host files, including Connect credentials.
3. Check **GitOps → Workflows** in Portainer for the deployed commit and
   run the authenticated [Connect check](#use-connect). Revert the change
   through Git to roll back.

For another service, merge its Compose file under `docker-compose/<service>/`
and register it once under **primary → Stacks → Add stack → Repository**.
Choose the same Git source, `refs/heads/main` and the file's repository-relative
path. Keep secrets in protected files on the VM. Adding a directory alone
does not deploy it.

The VM still uses reviewed OpenTofu plans. Portainer starts independently
from the host Compose project. After merging a change to Portainer itself,
run `task provision` from the updated checkout.

## Sign in

Use the SSH key matching `Lab/personal-mbp`. Check the guest SSH fingerprint
through the trusted Proxmox node before the first SSH connection.

```sh
ssh root@10.1.0.5 qm guest exec 107 -- ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
ssh debian@10.1.0.83 sudo openssl x509 -in /opt/portainer/tls/server.crt -noout -fingerprint -sha256
```

Verify the self-signed Portainer certificate against that fingerprint.
Sign in as `admin`. Retrieve the initial password in a private terminal.

```sh
ssh debian@10.1.0.83 sudo cat /root/portainer-bootstrap-password
```

On a new installation, [activate the license](#activate-portainer-business-edition)
and finish provisioning before rotating the password.
Save a new password in 1Password, change it in Portainer and verify a fresh
login. Then remove the bootstrap file with
`ssh debian@10.1.0.83 sudo rm /root/portainer-bootstrap-password`.
Portainer administrators control the Docker socket and can read the Connect
credentials. Restrict access accordingly.

## Use Connect

Copy the public certificate over SSH. With an existing Connect token in
`OP_CONNECT_TOKEN`, test the new endpoint without printing vault data or
putting the token on the command line.

```sh
mkdir -p .local
ssh debian@10.1.0.83 sudo cat /opt/1password-connect/tls/server.crt > .local/connect.crt
printf 'Authorization: Bearer %s\n' "$OP_CONNECT_TOKEN" |
  curl -fsS --cacert .local/connect.crt -H @- https://10.1.0.83:8443/v1/vaults -o /dev/null -w '%{http_code}\n'
curl -fsS --cacert .local/connect.crt https://10.1.0.83:8443/health | jq .dependencies
```

Expect HTTP 200 and active sync after the first authenticated call. A fresh
cache can report `TOKEN_NEEDED` before that call. Trust the certificate in
the client and set its `OP_CONNECT_HOST` to `https://10.1.0.83:8443`.
The sync container, bus and plaintext API ports remain on the Docker network.

## Provision and maintain

Follow the [infrastructure tool setup](../../../README.md#install-tools).
Use an operator with access to the Lab references in [the stack environment](.env.op)
and the shared R2 credentials. Trust the Proxmox CA and SSH host key, load
the SSH key into your agent and install jq and Docker Compose locally.
Run these commands from this stack directory.

```sh
task init
task plan
# Review the saved plan before applying infrastructure changes.
task apply
task provision
```

OpenTofu imports a checksum-pinned Debian disk image. Cloud-init installs
the QEMU agent. The provisioner verifies the SSH host key via that agent,
installs Docker and starts Portainer. It streams the Lab document
`kubernetes Credentials File` into a protected guest file on first install.
The credentials stay out of Git, OpenTofu state and Portainer stack variables.

## Activate Portainer Business Edition

On an empty `portainer_data` volume, `task provision` creates the administrator
and stops with an activation message. [Sign in](#sign-in), enter the license
at the prompt and rerun `task provision`. Use **Licenses** to check the node
limit and expiry or [add a replacement license](https://docs.portainer.io/admin/licenses).
Portainer stores the license in `portainer_data`. Keep the key out of Git,
Compose and OpenTofu state.

With a valid license, bootstrap creates or reuses the Git source and deploys Connect from `main`.
It leaves existing stacks in place and reports a different source, path or
branch. After you remove the bootstrap password, the provisioner skips
Portainer administration. Git polling continues independently.

## GitOps migration for an uploaded stack

Portainer 2.45 requires recreating an uploaded stack to attach a Git source.
This briefly interrupts the VM endpoint. Skip these steps for a Git-backed
stack. Keep the Kubernetes instance running throughout.

1. Wait until the Compose file is on `main`. Verify the Git source connection,
   preview that file in Portainer and compare it with the running stack.
   Save the current stack file and environment for rollback. Resolve any
   differences first.
2. Confirm `1password-connect_data` exists. Remove only the uploaded
   `1password-connect` stack, keeping the named volume and all files under
   `/opt/1password-connect`.
3. Run `task provision` while the bootstrap password is available. If already
   rotated, register the stack through **Repository** with the exact name,
   branch, path and `GUEST_IP` above so Compose reuses the volume.
4. Verify the GitOps commit, data volume and authenticated API. If deployment
   fails, remove the failed stack without deleting volumes and redeploy the
   saved file under the original name and environment.

## Certificates and backups

Before [switching editions](https://docs.portainer.io/start/upgrade/tobe/docker),
stop only Portainer and back up `/opt/portainer` and the complete
`portainer_data` volume. To roll back, restore the matching Compose project
and volume together while Portainer is stopped. Leave Connect running.

The two self-signed certificates last one year. Before expiry, replace the
`server.crt` and `server.key` pairs under each service's `/opt/<service>/tls`,
preserve file ownership and mode, restart Portainer and the Connect API,
and refresh client trust. The Connect images use UID 999.

R2 backs up OpenTofu state. Guest backups must cover the VM disk, including
`/opt`, `portainer_data` and `1password-connect_data`. Treat backups as
secrets. Restore to an isolated network to avoid a duplicate static address.
Keep the cloud-init snippet available on the target Proxmox node.
