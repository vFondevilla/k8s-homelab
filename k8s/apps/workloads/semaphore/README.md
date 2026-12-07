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
| Private UI and API | [semaphore.apps.fondevilla.io](https://semaphore.apps.fondevilla.io) |
| Internal API | `semaphore.semaphore.svc.cluster.local:3000` |
| Database | CloudNativePG cluster `semaphore-db`, 10 GiB on `truenas-iscsi` |
| Runner | Deployment `semaphore-runner`, registered as `management-global` |
| Runner identity | 1 GiB PVC `semaphore-runner-data` |

The operator guide covers the administrator login, launching a GX10 check and reading its task log. [Sign in and run a check](../../../../ansible/semaphore/README.md#sign-in-and-run-a-check)

## Provision the credentials

Use a 1Password CLI identity with item read and write access to the management cluster's `Lab` vault. If you need a temporary identity, run this command from a session authorized to create service accounts. It grants access to the whole vault for 24 hours.

```sh
op service-account create semaphore-bootstrap \
  --vault 'Lab:read_items,write_items' --expires-in 24h
```

Save the token in 1Password when the CLI displays it. To use it, set `OP_SERVICE_ACCOUNT_TOKEN` in the operator shell. If that shell also has Connect credentials, clear `OP_CONNECT_HOST` and `OP_CONNECT_TOKEN` first. Use `op whoami` to confirm that the service account is active. [1Password service account setup](https://developer.1password.com/docs/service-accounts/get-started/)

From the repository root, run the bootstrap. It creates missing items and preserves existing values.

```sh
python3 k8s/apps/workloads/semaphore/bootstrap-secrets.py --vault Lab
```

| 1Password item | Fields | Kubernetes Secret |
| --- | --- | --- |
| `semaphore-admin` | `username`, `password` | `semaphore-admin` |
| `semaphore-runner` | `registration-token` | `semaphore-runner-registration` |
| `semaphore-encryption-keys` | `cookie-hash`, `cookie-encryption`, `accesskey-encryption` | `semaphore-encryption-keys` |

The bootstrap also creates `semaphore-task-runner/password` and `semaphore-webhook/hmac-secret` for the job catalog.

External Secrets reads the three server items through the `1password` ClusterSecretStore. CloudNativePG generates the separate `semaphore-db-app` database credential. Preserve the access-key encryption material with database backups. Restoring it lets Semaphore decrypt the inventory and webhook credentials already in the database.

## Deploy and check readiness

The management ApplicationSet discovers `overlays/management` on `main` and creates `in-cluster-semaphore`. These commands render the Helm chart and inspect the deployed resources.

```sh
kustomize build --enable-helm k8s/apps/workloads/semaphore/overlays/management
kubectl --context homelab -n semaphore get externalsecrets,clusters.postgresql.cnpg.io,deployments
```

Check the Argo CD application, TLS certificate and private API from the management network.

```sh
kubectl --context homelab -n argocd get application in-cluster-semaphore
kubectl --context homelab -n semaphore get certificate semaphore-tls
curl -fsS https://semaphore.apps.fondevilla.io/api/ping
```

Expect Argo CD to report `Synced` and `Healthy`, all three External Secrets to report `SecretSynced`, and the server and runner Deployments to show `1/1` ready. The certificate should be ready and the HTTPS probe should return HTTP 200.

If the UI hostname fails to resolve, query the management DNS server with `dig @10.1.0.1 +short semaphore.apps.fondevilla.io` and compare the result with your client's DNS lookup.

The runner registers with the service and persists its issued token across pod restarts. Once it registers, run the catalog provisioner. It marks `management-global` active and default before enabling the daily check. A missing eligible runner causes dispatch to fail. A busy runner can leave a job waiting in the queue. [Catalog setup, triggers and acceptance tests](../../../../ansible/semaphore/README.md) · [Semaphore dispatch logic](https://github.com/semaphoreui/semaphore/blob/v2.20.23/services/tasks/RemoteJob.go)

## GX10 access

The pilot uses the existing inventory SSH identity and the verified ED25519 host key for `10.1.1.230:22`. Semaphore supplies the SSH credential attached to the task's inventory. The runner explicitly enables Ansible and OpenSSH host-key checking. The management Cilium policy permits SSH to GX10, HTTPS to the GitHub playbook repository, DNS, and the Semaphore service. To add a target, add its verified public host key and the corresponding runner egress rule. [GX10 inventory](../../../../ansible/host_vars/gx10.yml)

## llm01 access

The runner also permits SSH to `10.1.0.162:22` and pins the ED25519 host key for
`llm01.fondevilla.io`. llm01 downloads the Gufo image and model over its own
network connection. [llm01 project setup](../../../../ansible/semaphore/README.md#run-llm01-from-semaphore)
