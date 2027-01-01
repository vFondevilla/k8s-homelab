# Immich storage on the management cluster

[VFO-119](https://linear.app/vfondevilla/issue/VFO-119) commissions storage only.
The [approved design](DESIGN.md) holds the server, ingress, queue and uploads
for later tickets. Only PostgreSQL runs in `immich`. Retention prevents
automatic volume recycling. Both volumes still depend on the same NAS.

## Storage contract

| Purpose | Claim in `immich` | Backing storage |
| --- | --- | --- |
| Complete `/data` tree | `immich-media` · 2 TiB RWX | [Static PV](overlays/management/media.yaml) · `10.1.0.3:/mnt/main_pool/immich` · hard NFSv4.1 |
| PGDATA | `immich-db-1` · 20 GiB RWO | [CNPG](base/database.yaml) · [expandable truenas-iscsi](../../platform/democratic-csi/overlays/management/values-iscsi.yaml) · ext4 on `flash/democratic-csi/control-plane/iscsi` |

Both PVs use `Retain`. The two-way media binding uses an explicit empty
storage class to bypass the cluster defaults. CNPG owns its own claim.
Argo prune and delete protection covers the namespace, media PV and PVC,
and Cluster. Direct deletion can still destroy the Kubernetes objects.

**TrueNAS configuration.** These settings live on the appliance. Before a
fresh provision, verify both parents are writable and unlocked, check ZFS
`available`, and exclude any existing dataset, directory or overlapping
share. Never repeat first-time setup over an existing path.

- Create the POSIX filesystem `main_pool/immich`. Set `quota=2199023255552`
  bytes including snapshots. Leave `refquota`, `reservation` and
  `refreservation` unset. PV capacity alone cannot enforce the limit.
- Set only the new filesystem root to `apps:apps` (568:568), mode `0700`.
  Export just that mountpoint read/write with AUTH_SYS and Mapall
  `apps:apps`. Allow only the three individual client IPs below. Leave
  Networks empty and snapshot exposure off. Keep the existing NFS service
  settings. The PV selects 4.1. Trust is per worker, so retest before
  changing nodes or extending the host list.
- On a **verified new, empty** mount only, create `/data/.immich-volume`
  once as 568:568 with one line, `main_pool/immich`, and mode `0600`.
  This identifies the provisioned filesystem separately from Immich's own
  integrity markers. Never create it automatically on startup or recovery.

Run [check-media.sh](overlays/management/check-media.sh) before writing.
It requires the expected export, mount type, version, write mode and marker.
For a repeat check use a disposable pod with the existing claim mounted at
`/data`, UID/GID 568, a read-only container root and no `fsGroup` ownership
rewrite. Run from the repository root with `probe` set to the pod's name.

```sh
kubectl -n immich exec -i "$probe" -- sh -s < k8s/apps/workloads/immich/overlays/management/check-media.sh
```

The check is an operator probe in this release. Wire it into startup before
enabling the server in VFO-120. Keep Immich's own mount checks enabled.
Never fall back to local storage, create a replacement directory or bypass
a failed check. A hard mount can block I/O while the NAS is offline.

**PostgreSQL.** Use the generated `immich-db-app` Secret and `immich-db-rw`
service. The owner `immich` is a non-superuser. CNPG installs the extensions
at initdb. Rehearse image updates on scratch storage first. PostgreSQL
18.4 failed to load VectorChord 1.5.0 with `undefined symbol: heap_datum_check`.
The pinned 18.7 standard image passed loading and index creation with the
[PG18 extension image](base/database.yaml). Changing initdb SQL on an existing
cluster does not rerun it. The [NetworkPolicy](overlays/management/network-policy.yaml)
limits SQL to this namespace and allows operator checks on TCP 8000.

## GitOps review and adoption

The overlay was rendered and compared before registration. Commissioning
used the reviewed resources directly in the new namespace while the
ApplicationSet still excluded Immich. The management root follows `main`
and requires a manual sync. Review that diff after merge. The generated
`in-cluster-immich` application syncs and self-heals with **pruning off**
during adoption. Stop for unexpected replacements, shared ownership or prunes.

```diff
+ Namespace/immich
+ PersistentVolume/immich-media     2Ti RWX Retain class="" nfsvers=4.1,hard,rw
+ immich/PersistentVolumeClaim/immich-media   2Ti RWX class="" volumeName=immich-media
+ immich/NetworkPolicy/immich-db   namespace SQL 5432, CNPG operator 8000
+ immich/Cluster.postgresql.cnpg.io/immich-db   1 instance, truenas-iscsi 20Gi, vchord 1.5.0-18
```

The only overlay change after the first dry run was the database image.
The SHA-256 values below identify the two complete Kustomize v5.8.1 renders.

```diff
- imageName: ghcr.io/cloudnative-pg/postgresql:18.4-standard-trixie@sha256:ebf3919504d7523a63e8e2fee9b051211de714644b36469275558c624afd50ec
+ imageName: ghcr.io/cloudnative-pg/postgresql:18.7-standard-trixie@sha256:2c01920338218c98ca3187ab7a7af35e2398dce8cfda934c37defffbb602843c
```

- Initial render `6b1bd47f06127aa132abe6c6dbb73ece6e59dc9436f4815442a96b7bfc6723c9`
- Commissioned render `9895170ce511d47e28d5400cf8e150707e3a1b924a25df001715a368b5cd59a4`

The final server-side diff against those five live resources was empty.
The rendered [ApplicationSet](../../../argocd/applicationsets/management/apps-control-plane.yaml)
adds one path and extends the existing no-prune exception. Evaluating the
Go template preserved all 47 existing paths' results.

```diff
  - path: k8s/apps/workloads/bookorbit/overlays/management
+ - path: k8s/apps/workloads/immich/overlays/management
  - path: k8s/apps/workloads/calibre/overlays/management
- {{- if eq .path.path "k8s/apps/workloads/codex-agent/overlays/management" }}
+ {{- if or (eq .path.path "k8s/apps/workloads/codex-agent/overlays/management")
+           (eq .path.path "k8s/apps/workloads/immich/overlays/management") }}
```

Verify that adoption preserves both PV and PVC UIDs, the database system
identifier and CSI volume handle before restoring the normal prune policy
in a reviewed change. Check the Application directly as the ApplicationSet
ignores subsequent differences in `/spec/syncPolicy`.

```sh
kustomize build k8s/apps/workloads/immich/base
kustomize build k8s/apps/workloads/immich/overlays/management
kustomize build k8s/argocd
python3 -m unittest discover -s k8s/tests -p test_immich.py -v
kubectl diff --server-side -k k8s/apps/workloads/immich/overlays/management
```

## Commissioning evidence · 28 December 2026 UTC

TrueNAS SCALE 25.10.4 reported 18.758 TiB available on `main_pool` and
1.415 TiB under the management iSCSI parent. Both pools were online.
The new filesystem reported the exact quota above and zero for the other
three limits. The new zvol reported 21,474,836,480 bytes. All nine previous
NFS shares and the SMB configuration matched their preflight state.

Before publishing the new share, a writer pod on each eligible worker got
`FailedMount` on the bound claim. No container started and the dataset stayed
empty. After publishing, the check rejected the unmarked mount on every
worker and a writable `emptyDir` even with a copied marker. With the marker
on the real share, each worker created, synced, renamed, read and removed
a disposable 1 MiB file as 568:568. Files were 568:568 mode `0600`. Both
other workers verified each SHA-256. A separate three-worker create,
rename and removal also passed.

| Worker | NFS client address | Effective server | File operations and cross-worker checksums |
| --- | --- | --- | --- |
| `worker01` | `10.1.0.12` | `10.254.0.3` | Pass |
| `node07` | `10.1.0.17` | `10.1.0.3` | Pass |
| `node09` | `10.1.0.19` | `10.1.0.3` | Pass |

All mounts reported the requested `10.1.0.3` source, `rw,hard` and
`vers=4.1`. TrueNAS confirmed the three management client addresses even
with the different effective server on `worker01`. This is why the
[dynamic NFS failure](../../platform/democratic-csi/README.md) matters.

**Database proof.** After the 18.4 failure, the isolated 18.7 test passed
and the failed initdb Job was retried on the same detached, unused claim.
The primary mounted ext4. A local privileged settings check confirmed
`vchord.so` preload and data checksums. A separate client using the generated
application credentials over TLS confirmed `vector 1.0.0`, `vchord 1.5.0`,
`cube 1.5` and `earthdistance 1.2`. It ran distance functions and committed
a test file's path and SHA-256 with a test vector, then built a `vchordrq`
index. On every start an index scan returned the original row and a fresh
media mount matched its digest.

| Controlled move | Detached, zero target sessions | Ready, one session | Same row and file |
| --- | --- | --- | --- |
| `worker01` → `node07` | 09:30:08 | 09:30:39 | Pass |
| `node07` → `node09` | 09:31:06 | 09:31:39 | Pass |
| `node09` → scheduler choice `worker01` | 09:32:07 | 09:32:30 | Pass |

Each start reported clean shutdown. The database system identifier, Cluster,
claims, PVs and CSI handle stayed the same. Removed the test table and index,
disposable files, probe pods and temporary placement. Only the volume marker
remained on media. The other four databases stayed healthy. No personal
media, Immich server, ingress, migrations or backup restore were involved.

## Move or recover a writer

1. For a repeat drill, first create a fresh disposable file and a matching
   row in a uniquely named test table as described above. Keep the expected
   digest private. Stop writers. If Argo manages the app, pause its automatic
   sync during placement changes. Record the current placement,
   database system identifier, claim/PV identities and CSI handle privately.
   Require both claims Bound and a single healthy primary for a planned move.
2. Hibernate the **Immich** Cluster. Wait for the condition and the instance
   pod to disappear. Use the existing claims throughout.

   ```sh
   db=cluster.postgresql.cnpg.io/immich-db
   kubectl -n immich annotate "$db" cnpg.io/hibernation=on
   kubectl -n immich wait "$db" --for=condition=cnpg.io/hibernation=True --timeout=180s
   kubectl -n immich wait --for=delete pod/immich-db-1 --timeout=120s
   pv=$(kubectl -n immich get pvc immich-db-1 -o jsonpath='{.spec.volumeName}')
   kubectl get volumeattachments -o json | jq --arg pv "$pv" \
     '[.items[] | select(.spec.source.persistentVolumeName == $pv)] | length'
   ```

3. Require **zero** attachments. Check that the volume is absent from node
   `volumesInUse` and `volumesAttached`, and the corresponding iSCSI target
   has zero sessions on TrueNAS. If the old worker is unreachable, fence it
   first and verify storage release. Never force-delete a pod or attachment
   to resolve uncertainty. Leave the database stopped on timeout.
4. For a test move, set only this Cluster's
   `spec.affinity.nodeSelector["kubernetes.io/hostname"]` to a different
   eligible worker while hibernated. Remove the temporary selector during
   the final hibernation to return scheduling to Kubernetes. Resume with
   `kubectl -n immich annotate "$db" cnpg.io/hibernation-`.
5. Require one Ready primary, one attachment and one target session.
   Verify the original identities, ext4, extensions, application login and
   test pair on the destination worker. Remove only the drill's file and
   table after the final check. Review the rendered diff before restoring
   sync and writers. Leave unrelated nodes schedulable.

**Missing mount or claim.** Keep writers stopped and pause reconciliation
before it can provision a blank replacement. Check the dataset mountpoint,
quota, exact export and source IP first. Restore access to the original
filesystem and check its marker and contents. For a lost claim, verify the
retained PV and backing volume against the recorded identities. Preserve
the old CNPG instance metadata. Only after fencing, clear a stale claim UID
and prebind the matching claim and PV to each other, keeping the original
class and volume mode. Never run initdb against retained PGDATA. If either
identity or data is uncertain, preserve both volumes and recover a verified
media/database pair in isolation. [VFO-121](https://linear.app/vfondevilla/issue/VFO-121)
owns that restore rehearsal.
