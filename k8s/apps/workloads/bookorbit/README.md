# BookOrbit private pilot

The [design](DESIGN.md) covers the two Kindle access options and how the
KOReader plugin syncs. This pilot uses a private web UI and a separate
[reader gateway](reader-gateway/README.md). Calibre owns the source library.

**Staged for review.** The app and gateway Deployments each render at zero
replicas. The existing management ApplicationSet already selects
`overlays/management` from `main` with automatic sync, pruning and self-healing.
Publishing that overlay to `main` can start PostgreSQL, bind persistent volumes,
request TLS, publish DNS and synchronize secrets while the app stays stopped.
The gateway is outside that overlay. Both units can be rendered independently.

**Remote access is blocked.** On 17 December 2026 the `local-lan` Connector
reported Ready while its StatefulSet had zero running replicas. Baseline Pod
Security rejected its privileged containers. Verify that a permitted subnet
router actually forwards traffic before testing the travel route. This pilot
changes no cluster security settings and creates no public tunnel.

## Before the first management sync

### Storage

Check the TrueNAS pool for 30 GiB of writable capacity plus room for growth.
Verify that the democratic-csi controller and iSCSI node plugin are healthy
and that eligible workers can reach the target. The existing
[`truenas-iscsi` class](../../platform/democratic-csi/overlays/management/values-iscsi.yaml)
provisions separate block devices with ext4, immediate binding, volume
expansion and a `Retain` reclaim policy.

| Data | Source | Claim | Capacity |
|---|---|---|---|
| PostgreSQL | `truenas-iscsi` · ReadWriteOnce | `bookorbit-db-1` | 20 GiB |
| Application `/data` | `truenas-iscsi` · ReadWriteOnce | `bookorbit-data` | 10 GiB |
| Calibre `/books` | `10.1.0.3:/mnt/flash/k8s_static_pv/calibre-library` · ReadOnlyMany | `bookorbit-calibre-library` | 100 GiB |

CloudNativePG creates and owns the database claim and can resize it in use.
The overlay requests the application claim directly. Both claims bind during
the hold. The app mounts `/data` only after activation. Its `/tmp` uses
`emptyDir` and is disposable. If a worker fails, confirm that the old writer
has stopped and its volume has detached before allowing a new writer.

BookOrbit uses a separate read-only NFSv4.1 volume and claim. Keep Calibre's
own volume, claim and write access intact. Verify the NAS permissions for the
reader identity and confirm that the mounted library is read-only. Expose
only `/books` in the library picker. Select **Read-only library** in BookOrbit
before scanning. Schedule scans after Calibre imports settle.

### Secrets and services

Create the following proposed items in the Lab vault as concealed fields.
Use a password manager to generate independent random values. External Secrets
reads them through the `1password` ClusterSecretStore. Keep secret values out
of command arguments, logs and Git.

| Item | Field | Value |
|---|---|---|
| `bookorbit-setup-token` | `token` | 16 random bytes encoded as hex |
| `bookorbit-jwt-secret` | `secret` | 32 random bytes encoded as hex |

The setup token is used during enrollment. Its projected file remains a
startup requirement. Keep both items available for subsequent pod starts.
CloudNativePG manages `bookorbit-db-app` separately. The app reads all three
values from projected files. Restart the writer after credential rotation.

Check ownership of `bookorbit.apps.fondevilla.io`, Cilium routing,
ExternalDNS in DNS-only mode and the `letsencrypt-prod` issuer. The web
ingress shares a private address with other services. Verify LAN restrictions
at the network boundary, including the direct IP with the correct hostname.
The Cilium ingress identity alone cannot distinguish trusted LAN clients.

## Holding and enabling the application

1. Inspect the proposed Argo diff. Reject changes to Calibre or other existing
   storage. Keep the `install-hold.yaml` patch in the management overlay for
   first sync. Check for zero app pods and no ready app endpoints.
2. Verify that all three claims are Bound. The two writable claims should have
   distinct iSCSI volumes with the sizes above, ext4 and `Retain`. Check secret
   synchronization, the HTTPS certificate and database readiness. Confirm
   PostgreSQL 18 has `vector`, `pg_trgm`, `uuid-ossp` and `unaccent`, and that
   the non-superuser owner can run the app migrations.
3. Remove the hold patch in a reviewed revision when ready for enrollment.
   The single writer uses Recreate. Its entrypoint migrates the database
   before the health probe at `/api/v1/health` succeeds.
4. Verify that UID 1000 can write to `/data` and that `/books` is read-only.
   Complete owner setup from the trusted LAN. Create a non-admin reader with
   access to the intended library and `koreader_sync`. Verify a private scan
   before using the gateway. Confirm that an untrusted client cannot reach
   the web UI or API.

## Reader gateway

The [gateway](reader-gateway/README.md) runs in the same namespace. The
management overlay excludes it until the reader address, DNS ownership,
network sources and travel route are checked. When ready, include
`../../reader-gateway` from the management overlay in a separate reviewed
change. Update the staging tests to reflect that change. A second entry
using the same workload name in the ApplicationSet would collide with
`in-cluster-bookorbit`.

The app accepts TCP 3000 from Cilium ingress and the
`app.kubernetes.io/name=bookorbit-reader` pods. The gateway targets
`bookorbit.bookorbit.svc.cluster.local:3000`. The database policy permits
SQL from the app and its own database pods, with TCP 8000 reserved for
the CloudNativePG operator's status checks. The gateway has no SQL access.

Follow the gateway guide to allow the verified home reader source or the
working connector. Install the matching unconfigured plugin and enter the
reader hostname. Test a download, offline reading and two-way annotation sync
using the same EPUB and reader account.

## Operations

Monitor the internal health check, certificate expiry, disk usage and backup
age. Pause scans if the NFS mount is unavailable. Before upgrading the pinned
BookOrbit v3.13.0 image, check plugin routes and test a restore in isolation.
Preserve PostgreSQL, app data and signing keys together. Take encrypted
nightly backups to storage independent of this TrueNAS system. Stop the app
while taking a PostgreSQL-consistent backup and copying `/data`. Protect the
Calibre library separately.

To stop the pilot, withdraw reader access and restore the app hold through
Git. Preserve the namespace, database, claims and volumes. If migrations
prevent a downgrade, restore a matching backup into isolated storage before
restarting. Do not initialize a new database over retained data.

## Local validation

Run from the repository root with kubectl, Python, PyYAML, nginx and OpenSSL.

```sh
kubectl kustomize k8s/apps/workloads/bookorbit/base
kubectl kustomize k8s/apps/workloads/bookorbit/overlays/management
kubectl kustomize k8s/apps/workloads/bookorbit/reader-gateway
python3 -m unittest discover -s k8s/tests -p 'test_bookorbit*.py' -v
```
