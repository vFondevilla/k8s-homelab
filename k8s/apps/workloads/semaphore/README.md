# Semaphore UI

The management cluster runs Semaphore UI Community Edition with a single global Ansible runner. The server and runner use the pinned 2.20.23 community images. The runner includes Ansible 13.5.0 and the `community.docker` collection. [Upstream runner image](https://github.com/semaphoreui/semaphore/blob/v2.20.23/deployment/docker/runner/Dockerfile)

```mermaid
flowchart TD
    MCP["MCP client"] -->|stdio| Adapter["cloin/semaphore-mcp"]
    Adapter -->|Task Runner token| Template["Semaphore · gx10-check"]
    Cron["Semaphore schedule"] --> Template
    Hook["Webhook sender"] -->|HMAC-signed POST| Template
    Template --> DB[("PostgreSQL task history")]
    Runner["Management runner"] -->|Poll for work and report results| Template
    Runner -->|Check out main| Git["GitHub playbook repository"]
    Runner -->|Ansible over SSH · --check| GX10["GX10"]
```

| Component | Address or resource |
| --- | --- |
| Private UI and API | `https://semaphore.apps.fondevilla.io` |
| Internal API | `semaphore.semaphore.svc.cluster.local:3000` |
| Database | CloudNativePG cluster `semaphore-db`, 10 GiB on `truenas-iscsi` |
| Runner | Deployment `semaphore-runner`, registered as `management-global` |
| Runner identity | 1 GiB PVC `semaphore-runner-data` |

## Provision the credentials

With a 1Password CLI identity that can create items in the management cluster's `lab` vault, run the following command from the repository root. It validates existing items and preserves their values.

```sh
python3 k8s/apps/workloads/semaphore/bootstrap-secrets.py --vault Lab
```

| 1Password item | Fields | Kubernetes Secret |
| --- | --- | --- |
| `semaphore-admin` | `username`, `password` | `semaphore-admin` |
| `semaphore-runner` | `registration-token` | `semaphore-runner-registration` |
| `semaphore-encryption-keys` | `cookie-hash`, `cookie-encryption`, `accesskey-encryption` | `semaphore-encryption-keys` |

External Secrets reads the fields through the `1password` ClusterSecretStore. CloudNativePG generates the separate `semaphore-db-app` database credential. Preserve the access-key encryption material with database backups. Restoring it lets Semaphore decrypt the inventory and webhook credentials already in the database.

## Deploy and check readiness

The management ApplicationSet discovers `overlays/management` on `main` and creates `in-cluster-semaphore`. These commands render the Helm chart and inspect the deployed resources.

```sh
kustomize build --enable-helm k8s/apps/workloads/semaphore/overlays/management
kubectl --context homelab -n semaphore get externalsecrets,clusters.postgresql.cnpg.io,deployments
```

The runner registers with the service and persists its issued token across pod restarts. A new registration must be active **and marked default** to receive ordinary untagged templates. The 2.20.23 API exposes both fields on the global runner. Run the native CLI with an authenticated admin context to update the record.

```sh
printf '%s\n' '{"active":true,"is_default":true,"max_parallel_tasks":1}' |
  semaphore client runner update management-global --from-file /dev/stdin
semaphore client runner get management-global --fields id,name,active,is_default,registered,touched -o json
```

Confirm the runner has checked in before starting the pilot. With `SEMAPHORE_DEFAULT_GLOBAL_RUNNERS_MODE=require`, a launch fails when there is no eligible registered runner. A matching runner that is busy or temporarily offline can leave a task waiting. [Semaphore dispatch logic](https://github.com/semaphoreui/semaphore/blob/v2.20.23/services/tasks/RemoteJob.go)

## GX10 access

The pilot uses the existing inventory SSH identity and the verified ED25519 host key for `10.1.1.230:22`. Semaphore supplies the SSH credential attached to the task's inventory. The runner explicitly enables Ansible and OpenSSH host-key checking. The management Cilium policy permits SSH to GX10, HTTPS to the GitHub playbook repository, DNS, and the Semaphore service. To add a target, add its verified public host key and the corresponding runner egress rule. [GX10 inventory](../../../../ansible/host_vars/gx10.yml)
