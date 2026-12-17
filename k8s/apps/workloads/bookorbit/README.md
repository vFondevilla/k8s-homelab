# BookOrbit private pilot on the management cluster

BookOrbit gives the Kindle/KOReader pilot a private web reader, sync server
and library catalog. This unit owns the application, its database, its
storage and its secrets. The reader gateway is a sibling unit with its own
overlay; this component never references its files. See
[DESIGN.md](DESIGN.md) for the full design, including the access routes, the
KOReader plugin behavior and the acceptance checks.

The application is pinned to BookOrbit v3.13.0 and runs as a single writer:
one replica with the `Recreate` strategy, so an upgrade never runs two
writers against the same database and `/data` volume.

The private UI is `https://bookorbit.apps.fondevilla.io`, served through the
Cilium ingress with DNS-only ExternalDNS and the `letsencrypt-prod`
ClusterIssuer. There is no Cloudflare Tunnel in this pilot.

## Contract with the reader gateway unit

The sibling unit owns the reader gateway and must stay independently
renderable. The integration points are labels, ports and this directory's
network policy — nothing else:

| Item | Value |
| --- | --- |
| Namespace | `bookorbit` |
| Application pod label | `app.kubernetes.io/name=bookorbit` |
| Application Service | `bookorbit`, ClusterIP, TCP `3000` |
| Reader gateway pod label | `app.kubernetes.io/name=bookorbit-reader` in `bookorbit` |

`overlays/management/network-policy.yaml` already permits exactly two
ingress sources to the application on TCP 3000: the Cilium ingress identity
and pods carrying `app.kubernetes.io/name=bookorbit-reader` in the
`bookorbit` namespace. The gateway unit should:

- run its pods in the `bookorbit` namespace with the contract label above;
- proxy only the KOReader plugin device routes under `/api/v1/koreader`,
  preserving `X-Auth-User` and `X-Auth-Key` and the required query
  parameters, and deny everything else (website, setup, credentials, device
  administration, plugin packages), per DESIGN.md;
- add its own overlay and ApplicationSet entry without patching or
  importing files from this directory.

Until the gateway unit lands, the ingress is the only working route, and it
is LAN-restricted by the shared Cilium ingress and network boundaries.

## Overlay

The management overlay is `overlays/management/`. It creates the resources
in the `bookorbit` namespace: the staging-hold patch keeps the single writer
at zero replicas, and the retained storage, Cilium policy, and Ingress are
part of the committed default.

## Image

`ghcr.io/bookorbit/bookorbit:3.13.0@sha256:35efa51e...` — the digest is the
GHCR index digest verified on 2026-12-17 (linux/amd64 and linux/arm64; the
`latest` tag pointed at the same manifest). Bump tag and digest together
after reviewing the release notes, and recheck the device routes from
DESIGN.md when upgrading.

The image entrypoint runs database migrations before the first listen, so
the pod uses a startup probe around `/api/v1/health`. It runs as the image's
`node` user (UID/GID 1000) with a matching `fsGroup`, a read-only root
filesystem and an `emptyDir` for `/tmp`.

## Dependencies

- CloudNativePG operator for the dedicated `bookorbit-db` cluster.
- External Secrets Operator with the cluster-scoped `1password`
  ClusterSecretStore.
- Cilium for the ingress class and the network policy.
- cert-manager (`letsencrypt-prod`) and ExternalDNS (DNS-only) for the UI.
- The TrueNAS NFS server `10.1.0.3` exporting
  `/mnt/flash/k8s_static_pv/calibre-library` over NFSv4.1.

## Secrets

All runtime secret values live in 1Password and are materialized by External
Secrets. No credential value is stored in Git. The 1Password item names and
field names below are a contract; create them in the `Lab` vault before the
first activation:

| 1Password item | Field | Kubernetes Secret | Consumer |
| --- | --- | --- | --- |
| `bookorbit-setup-token` | `token` | `bookorbit-setup-token` | `SETUP_BOOTSTRAP_TOKEN_FILE` |
| `bookorbit-jwt-secret` | `secret` | `bookorbit-jwt-secret` | `JWT_SECRET_FILE` |

```sh
op item create --vault Lab --category "API Credentials" \
  --title bookorbit-setup-token "token=$(openssl rand -hex 16)"
op item create --vault Lab --category "API Credentials" \
  --title bookorbit-jwt-secret "secret=$(openssl rand -hex 32)"
```

The database login is separate and owned by CloudNativePG: the operator
generates `bookorbit-db-app` (`username`/`password`), and the app reads the
password through `POSTGRES_PASSWORD_FILE`. Keep the JWT secret with the
database backups so stored credentials survive a restore.

There is intentionally no tunnel-token ExternalSecret. If the tunnel
decision ever changes, add one then. KOReader credentials are generated in
the app (Settings → KOReader) for a separate non-admin reader account; they
are not environment secrets and must stay separate from the owner login.

## Storage

| Volume | PV / PVC | Size | Policy |
| --- | --- | --- | --- |
| PostgreSQL data | `bookorbit-db-data` / `bookorbit-db-1` | 20Gi | Retain, node-local |
| App data (`/data`) | `bookorbit-data` / `bookorbit-data` | 10Gi | Retain, node-local |
| Calibre library (`/books`) | `bookorbit-calibre-library` / `bookorbit-calibre-library` | 100Gi | Retain, NFS read-only |

The `local-path` class deletes released volumes, so the writable volumes are
explicit `PersistentVolume`s with `Retain`, node affinity, and static
binding. Node loss therefore requires recovery from backup instead of
rescheduling onto fresh storage.

**Assumption to verify before activation:** `node08` is a current management
worker (see `talos/homelab`) and its disk inventory has room for 20Gi + 10Gi
plus growth. `node07` was cordoned at the last recorded check. If the
inventory differs, move the `nodeAffinity` and `hostPath` values together;
`DirectoryOrCreate` creates the directory on first use.

The database claim is created and owned by CNPG, never committed here: the
operator tracks claims through ownership, so a pre-created claim would be
reconciled forever. Instead the management overlay defines the
`bookorbit-db-local` StorageClass with the `kubernetes.io/no-provisioner`
provisioner, and CNPG's `bookorbit-db-1` claim (instance name = cluster name
+ serial) binds to the retained `bookorbit-db-data` volume through it. If
the volume is missing, the claim stays Pending instead of silently
provisioning through the default class.

Deleting the CNPG Cluster also deletes its owned claim; the retained volume
and its data survive on the node. Recovery after node loss or cluster
deletion: restore from backup, or clear the volume's `claimRef` once the
data directory is intact and let a replacement cluster rebind it.

The Calibre volume references the same NFS export as Calibre's own claim,
but it is a separate retained volume and claim in this namespace. Never
adopt, rebind or reuse Calibre's PV or PVC, and never write through this
mount: the pod mounts `/books` read-only, `LIBRARY_BROWSE_ROOT=/books` hides
the rest of the container filesystem from the picker, and the library must
also be marked read-only in the app UI. The export needs a read-only NAS
identity for the cluster subnets. Schedule scans after Calibre imports
settle; if the mount is unavailable, pause scans until it returns so books
are not marked missing.

## Staging and activation

The management ApplicationSet tracks `main` with automatic sync, pruning and
self-healing, so the committed default is held: the namespace, policy,
storage, Service and Ingress (with DNS and TLS) provision while the writer
stays at zero replicas. The namespace and all volumes carry
`Prune=false,Delete=false`.

Before removing the `- path: install-hold.yaml` patch from
`overlays/management/kustomization.yaml`, verify in order:

1. Disk inventory on the chosen node covers 20Gi + 10Gi plus growth; adjust
   the node affinity and paths if not.
2. The two 1Password items exist with the contract field names.
3. No existing DNS record or host ownership for
   `bookorbit.apps.fondevilla.io`; ExternalDNS and `letsencrypt-prod` are
   healthy.
4. First-sync review: namespace, policy, Service and Ingress exist; the
   app-data and library PVC/PV pairs are Bound; the CNPG cluster creates its
   `bookorbit-db-1` claim bound to the retained `bookorbit-db-data` volume
   (not provisioned through the default class); the four extensions
   (`vector`, `pg_trgm`, `uuid-ossp`, `unaccent`) exist; no application pod
   runs.
5. The NFS export is readable from the cluster subnets with the read-only
   identity and mounts read-only.
6. The pinned image digest and the non-root entrypoint behave as expected.

Then remove the hold patch in a reviewed revision and let Argo scale the
writer to one. On the trusted LAN, open the UI and complete owner setup with
the setup token, create a non-admin reader account with access to the
library and `koreader_sync`, enable KOReader sync in Settings and generate a
unique KOReader login, and mark the `/books` library read-only. Keep the
owner setup and the first scan private; follow DESIGN.md for the Kindle and
travel-router steps.

## Monitoring and backup

Monitor the internal `/api/v1/health` check, free disk space on the storage
node, certificate expiry, and time since the last successful backup. Back up
the database, the `/data` volume and the recovery keys (JWT secret, KOReader
credentials) as one set, separately from the Calibre library: take a
PostgreSQL-consistent backup and copy `/data` while the app is stopped. Keep
encrypted backups off the worker and test an isolated restore before
upgrading. A rescan can rebuild the catalog but cannot recover reading
history.

## Render and test

Operate these commands from the repository root:

```sh
kubectl kustomize k8s/apps/workloads/bookorbit/base
kubectl kustomize k8s/apps/workloads/bookorbit/overlays/management
python3 -m unittest discover -s k8s/tests -p test_bookorbit.py
```

`kustomize build` works the same when the binary is installed. There are no
Helm charts in this component, so no chart cache is generated.

## Migration constraint

Preserve the `in-cluster-bookorbit` Application name and the names and UIDs
of the namespace, volumes and claims during a source-path migration.
Synchronize without pruning during the migration, then confirm the recorded
identities remain equal.

## Unresolved prerequisites

- Node and disk inventory for the retained volumes (assumption: `node08`).
- 1Password items and field names for the setup token and JWT secret.
- Read-only NAS identity for the Calibre NFS export.
- First-sync confirmation that CNPG's claim binds to the retained database
  volume through the static class.
- Owner, reader account and KOReader setup are manual, post-activation steps.