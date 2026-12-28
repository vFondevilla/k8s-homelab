# Immich backup for one iPhone

**Approved design · 28 December 2026 · Deployment pending**

Keep Apple Photos and the current iCloud settings. Back up the entire personal
library (about 400 GB) to one private Immich account on the management cluster.
New items upload on Wi-Fi at home and through Tailscale while travelling.
Deleting a photo in Apple Photos must leave the uploaded copy in Immich.
Leave **Free Up Space**, source cleanup and any deletion mirroring off.

**What must survive a restore?** The unmodified original, capture date and
Live Photo motion and sound. For every edited item, also keep
a full-resolution rendition of its current appearance, including video trims.
Retain later versions as captured. Copy supported albums one way. Apple retains
its adjustment history, sharing relationships and Photos-specific organization.
An intermediate edit discarded between backups may be unrecoverable.

## Rollout

| Linear issue | Proof required | Blocked by |
| --- | --- | --- |
| [VFO-119](https://linear.app/vfondevilla/issue/VFO-119/prove-retained-truenas-storage-for-immich-on-the-management-cluster) | Retained media and database survive a change of worker | None |
| [VFO-120](https://linear.app/vfondevilla/issue/VFO-120/back-up-an-iphone-to-immich-over-private-https-on-home-and-travel-wi) | An iPhone uploads privately at home and while travelling | VFO-119 |
| [VFO-121](https://linear.app/vfondevilla/issue/VFO-121/restore-immich-from-a-nightly-truenas-snapshot-and-matching-database) | A nightly recovery set restores into isolation | VFO-120 |
| [VFO-122](https://linear.app/vfondevilla/issue/VFO-122/verify-original-and-edited-photo-and-video-recovery-in-immich) | Original and edited versions survive both import paths | VFO-120 |
| [VFO-123](https://linear.app/vfondevilla/issue/VFO-123/import-and-reconcile-the-400-gb-apple-photos-library-in-immich) | The full 400 GB library is reconciled and a new backup restored | VFO-121 and VFO-122 |

Run the restore and edit tests in parallel. Use the same one-time Mac window
for the export rehearsal and the initial import. Keep the full-library upload
off until both tests pass.

## What runs where

| Component | Decision |
| --- | --- |
| iPhone | One server URL, `https://immich.apps.fondevilla.io`. Allow full Photos access and Background App Refresh. Enable Wi-Fi backup and disable cellular transfers. |
| Ingress | Private Cilium HTTPS on the root path. Reuse the [BookOrbit route](../bookorbit/README.md) through the TrueNAS Tailscale subnet router. Use DNS-only ExternalDNS and cert-manager with `letsencrypt-prod`. |
| Immich | One server with background workers and a Recreate rollout in namespace `immich`. One internal Valkey instance for the queue. Disable machine learning in the server and chart for this rollout. Keep thumbnails and video playback. |
| TrueNAS media | Dedicated ZFS filesystem `main_pool/immich` with a **2 TiB quota** including snapshots. Mount the whole dataset at `/data` over NFSv4.1. Use a disposable server cache at `/cache`. |
| PostgreSQL | Dedicated single-instance CloudNativePG cluster on an expandable 20 GiB `truenas-iscsi` block volume on `flash`, formatted ext4 and mounted by one instance. Keep the live database off NFS. |

### Fit with the existing cluster

Read-only checks on 28 December found four healthy databases on retained
[TrueNAS iSCSI](../../platform/democratic-csi/overlays/management/values-iscsi.yaml),
three workers and a shared Cilium ingress at `10.253.0.131`. A fresh
[TrueNAS exporter sample](../../platform/prometheus/TRUENAS-MONITORING.md) reported
18.76 TiB available on `main_pool` and 1.41 TiB under the management iSCSI
parent. Recheck both before provisioning. The quota caps consumption without
reserving space. [Immich estimates](https://docs.immich.app/install/requirements)
roughly 10–20% extra for previews and transcodes. That puts 400 GB around
440–480 GB before additional renders, dumps, snapshot changes and growth.

Use the [static volume pattern](../bookorbit/overlays/management/storage.yaml)
with a new writable export at `10.1.0.3:/mnt/main_pool/immich`. Prebind the
PV and PVC with an empty storage class, `Retain`, and Argo CD prune and delete
protection. Set the quota on TrueNAS. The PV size alone cannot enforce it.
The [dynamic NFS driver](../../platform/democratic-csi/README.md) has a documented
mount failure. No existing Kubernetes volume used `main_pool` at inspection.
Check the source IP and effective file ownership on every eligible worker.
Create, rename, read and remove disposable files across workers. Keep Immich's
mount checks enabled. If the share is missing, block startup and prevent
writes to an empty replacement.

Only Immich manages media files. Enable the
[storage template](https://docs.immich.app/administration/storage-template)
before the first upload, with `{{y}}/{{y}}-{{MM}}-{{dd}}/{{filename}}`
under the account's library folder. Use the lab's Europe/Madrid timezone.
Test duplicate filenames and dates around midnight. Immich can suffix colliding
names. Browse a read-only snapshot for emergency recovery. Never rearrange
the managed folders or point an SMB writer at them.

### Release and access

Stage a Kustomize management overlay outside the
[ApplicationSet](../../../argocd/applicationsets/management/apps-control-plane.yaml)
until its diff is reviewed. Registration on `main` enables automatic sync,
pruning and self-healing. Initially keep the server and ingress held back.

- Start validation with the [official OCI chart 0.14.0](https://github.com/immich-app/immich-charts/tree/immich-0.14.0)
  and [Immich v4.0.1](https://github.com/immich-app/immich/releases/tag/v4.0.1).
  Pin compatible versions and image digests. Supply the prebound library claim
  and enable Valkey explicitly. Keep the queue internal. After queue loss,
  re-run unfinished processing and verify assets against storage.
- Use the lab's PostgreSQL 18 standard image family and the
  [CNPG extension pattern](https://github.com/immich-app/immich-charts/blob/immich-0.14.0/local/cloudnative-pg.yaml)
  with the matching `ghcr.io/pgsty/cnpg/vchord:1.5.0-18` image. Preload
  `vchord.so` and install `vector`, `vchord`, `cube` and `earthdistance`.
  Prove extension loading, migrations and restore as part of commissioning.
  Use the CNPG-generated application credentials. Keep other credentials in
  1Password and inject workload secrets through External Secrets.
- Enroll the owner via port-forward before enabling the private ingress. Use the
  native Immich login. Keep PostgreSQL and Valkey internal. No public tunnel,
  forwarded WAN port, extra login proxy or new subnet router is needed.
- Check that the existing route for `10.253.0.0/24` permits the iPhone to reach
  HTTPS. TrueNAS applies source NAT. Grants to the shared IP cover multiple
  hosts, so verify existing access before expanding it. Configure
  [Tailscale VPN On Demand](https://tailscale.com/docs/features/client/ios-vpn-on-demand)
  for Wi-Fi and test the same URL away from home. Preserve headers,
  WebSockets, `/.well-known/immich` and [large uploads](https://docs.immich.app/administration/reverse-proxy).
  Verify that an outside client with Tailscale off cannot reach the service.

## Prove the backup before importing 400 GB

Start with a small pilot album. Use disposable items for deletion tests.
Keep filenames, locations, checksums and per-item reports private. Record
only aggregate counts and sanitized failures in Linear and monitoring.

| Test | Required evidence |
| --- | --- |
| Travel | Upload on the home LAN and another Wi-Fi network over Tailscale. Interrupt a large 4K video, reconnect and verify one complete, playable original. Check that cellular alone leaves a new item pending. |
| Background | Lock the phone overnight, check pending and failed items, then foreground the app to finish. Stop the server briefly and verify catch-up. |
| Originals | Test HEIC, a video, a Live Photo and an older cloud-only item if present. Compare downloaded originals with Apple's unmodified exports by content, date, resolution, motion and sound. |
| Edits | Crop before the first upload, edit after upload, trim a video and change a Live Photo. Retrieve both versions outside the phone's Photos library. Check the visible crop, color, duration and effect against Apple Photos. A still alone cannot demonstrate motion. |
| Independence | Put one item in two albums. Confirm supported album membership, then delete a disposable item in Apple Photos and verify its server copy after another sync. |

### One-time Mac import

Rehearse these steps with the pilot album first. Expand to the full library
only after the edit and isolated restore tests pass.

1. Check iCloud Photos, Optimize iPhone Storage, free device space and which
   items the Mac can actually see. Leave iCloud settings unchanged.
   [Immich fetches cloud assets temporarily](https://docs.immich.app/features/mobile-backup).
   Test a full-resolution download before assuming local files are complete.
2. Inventory the Mac library and compare coverage with the iPhone. Use
   [Photos export](https://support.apple.com/guide/photos/export-photos-videos-slideshows-and-memories-pht6e157c5f/mac)
   or a tested [OSXPhotos export report](https://rhettbull.github.io/osxphotos/cli.html)
   to capture unmodified originals and the current renders of edited items.
   Keep both parts of Live Photos. Export in restartable batches to temporary
   storage outside Immich. Record an asset identifier, version, capture time,
   component checksums and import result for each item.
3. Use the [Immich CLI](https://docs.immich.app/features/command-line-interface)
   or API with the same account. Dry-run first, leave checksum deduplication
   on and never delete the source. Keep a private mapping between original,
   render and server IDs even when Immich groups them in a stack. Count an
   identical file once while preserving its album memberships.
4. Let the iPhone cover remaining items over several charging sessions. Enable
   the full personal library and supported one-way album sync. Reconcile
   pending, failed, excluded, duplicate and cloud-only items with the report.
   Live pairs, renders and duplicates make raw file counts misleading. Resolve
   every missing required version before declaring the import complete.

### After the Mac is gone

iOS decides when [background uploads](https://docs.immich.app/features/mobile-backup)
run. Check the queue after travel or important shoots. Open Immich on Wi-Fi
to finish outstanding transfers. Server monitoring cannot detect a photo that
has never left the phone.

Review [Recently Edited](https://support.apple.com/guide/iphone/find-receipts-qr-codes-edited-photos-iph995007f21/ios)
after editing sessions. [Stacking](https://github.com/immich-app/immich/releases/tag/v3.3.0)
can associate a new upload with an earlier one. It cannot prove the original
arrived before the edit. For a missing version, use
[Export Unmodified Original](https://support.apple.com/en-us/111762)
or share the current rendered copy to Files, then upload through Immich's
web file picker. For motion effects, verify an exported playable rendition
alongside the original pair. Check both downloads independently before marking
the item complete. If an effect cannot be preserved, retain the Apple source
and record the exception. Unresolved pilot exceptions block the full import.

## Recovering Immich

**Keep 30 days of nightly snapshots.** A scheduled job briefly pauses the server
and waits for the writer to stop. Keep PostgreSQL running. Write a matching
`pg_dump` archive to a separate recovery directory on the media dataset.
Check the archive, atomically publish it with the version and run ID, then
request and confirm a TrueNAS ZFS snapshot of that entire dataset. Include
the private version mapping. Keep `upload`, `library`, `profile`, previews,
transcodes and integrity markers together. Follow the
[Immich backup ordering](https://docs.immich.app/administration/backup-and-restore).

Prevent overlapping runs. If scaling the Deployment to pause, scope the Argo
CD replica exception to that Deployment and verify self-healing cannot restart
it mid-dump. Bound the pause and resume the server on success, failure or a
stalled job. Use a dedicated NAS credential for snapshot operations. Protect
the last good set if the dump or snapshot fails. Only count a backup as
successful after confirming the corresponding snapshot and archive. Keep
only the latest verified archive in the live recovery directory. Older dumps
remain in their snapshots until those expire.

Extend the [ZFS sampler](../../../../docker-compose/truenas-monitoring/collect-zfs.py)
to include this dataset. Alert through Prometheus if a run fails, the latest
recovery set is missing or over 26 hours old, the server fails to resume,
or less than 20% of the quota remains. Check the database volume too.
Exercise failure and recovery with test data. The monitoring stack also uses
TrueNAS, so a complete NAS outage can silence these alerts.

**Restore in isolation.** Clone a snapshot, use a fresh database and queue,
recreate roles and extensions, restore the dump, and start the matching
Immich version against the cloned paths with no production ingress. Verify
login, albums, dates, original checksums, renders and Live Photo playback.
Measure recovery time. Repeat after the bulk import and before risky upgrades.
Keep live claims intact and roll back schema changes using a tested pair.

**Accepted limits.** A nightly restore may need up to a day of uploads replayed
after a successful run. Pending phone items and edits awaiting review are
outside that recovery point. The snapshots share the NAS with the library.
If the NAS is lost, only the material still in Apple Photos or elsewhere
survives. Offsite replication, high availability and AI indexing are deferred.
