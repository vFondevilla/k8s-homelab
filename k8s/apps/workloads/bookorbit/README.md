# BookOrbit private pilot

The [design](DESIGN.md) covers the two Kindle access options and how the
KOReader plugin syncs. This pilot uses a private web UI and a separate
[reader gateway](reader-gateway/README.md). Calibre owns the source library.

The management ApplicationSet follows `main` with automatic sync, pruning and
self-healing. The overlay runs one Recreate writer and one reader gateway.
Use `https://bookorbit.apps.fondevilla.io` for the web reader and
`https://reader.apps.fondevilla.io` in the KOReader plugin.

**Private access.** Both hosts accept the management and home LANs,
`10.1.0.0/24` and `10.1.1.0/24`, including connections forwarded by the
TrueNAS Tailscale subnet router. No Kindle DHCP reservation is needed.
Cilium ingress appends the peer with zero trusted X-Forwarded-For hops.
Only its identity may reach the web sidecar on 8080. The sidecar checks
the last address, rejects missing or invalid values, and overwrites
forwarding headers before proxying to BookOrbit on loopback. Keep the
peer check in sync with the reader NetworkPolicy and retest after changes
to Cilium or the LAN.

**Tailscale.** Use the same URLs with the approved `10.253.0.0/24` route
through TrueNAS. Source NAT gives forwarded traffic a TrueNAS LAN address.
Every peer permitted by tailnet policy to reach a destination can therefore
reach its login or device API. Enforce per-device restrictions in Tailscale
and keep BookOrbit authentication enabled. The web IP is shared with other
applications. Check effective grants before adding a new client or router.
This path needs neither the blocked `local-lan` Connector nor a public tunnel.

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

Keep the following items in the Lab vault as concealed fields.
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

## First install and recovery

1. Inspect the proposed Argo diff. Reject changes to Calibre or other existing
   storage. For a fresh installation, first set both Deployments to zero in
   the management overlay using Kustomize replicas overrides. Check for
   zero app pods and no ready app endpoints.
2. Verify that all three claims are Bound. The two writable claims should have
   distinct iSCSI volumes with the sizes above, ext4 and `Retain`. Check secret
   synchronization, the HTTPS certificate and database readiness. Confirm
   PostgreSQL 18 has `vector`, `pg_trgm`, `uuid-ossp` and `unaccent`, and that
   the non-superuser owner can run the app migrations.
3. Enable only the app in a reviewed revision when ready for enrollment.
   The single writer uses Recreate. Its entrypoint migrates the database
   before the health probe at `/api/v1/health` succeeds.
4. Verify that UID 1000 can write to `/data` and that `/books` is read-only.
   Complete owner setup from the trusted LAN. Create a non-admin reader with
   access to the intended library, `library_download` and `koreader_sync`.
   Verify a private scan before using the gateway. Confirm that an untrusted client cannot reach
   the web UI or API.

## Reader gateway

The [gateway](reader-gateway/README.md) runs in the same namespace and
management overlay. Its Service reserves `10.253.0.138`. Check its DNS,
TLS and source restrictions before enabling the gateway.

Only the reader pods can connect directly to BookOrbit on TCP 3000.
They target `bookorbit.bookorbit.svc.cluster.local:3000`. The database
policy permits SQL from the app and its own database pods, with TCP 8000
reserved for the CloudNativePG operator's status checks. The gateway has
no SQL access.

Install the matching unconfigured plugin and enter the reader hostname.
Test a download, offline reading and two-way annotation sync using the
same EPUB and reader account.

## Operations

Monitor the internal health check, certificate expiry, disk usage and backup
age. Pause scans if the NFS mount is unavailable. Before upgrading the pinned
BookOrbit v3.13.0 image, check plugin routes and test a restore in isolation.
Preserve PostgreSQL, app data and signing keys together. Take encrypted
nightly backups to storage independent of this TrueNAS system. Stop the app
while taking a PostgreSQL-consistent backup and copying `/data`. Protect the
Calibre library separately.

To stop the pilot, set both Deployments to zero through Git. Preserve the namespace, database, claims and volumes. If migrations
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
