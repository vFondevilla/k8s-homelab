# OpenGym backup and recovery

The management overlay does not select this component. Its first sync would
replace the enrolled writer. Keep the existing deployment invite-only and
use the [management change process](../README.md#before-merging) for each
revision. Never apply these files directly to management.

The homelab operator owns storage, backup checks, alert response, retention
and recovery. The owner approves service interruptions and cutover, checks
sign-in and reconciles recent changes. Keep Flex serving on its own storage.
Its SQLite backup and recovery procedure is separate.

## Recovery targets

| Target | Policy |
| --- | --- |
| Frequency | Daily at 03:00 UTC. No overlap, 15 minutes to start, 10 minutes to finish, no automatic retry. |
| Recovery point | At most 24 hours of changes in normal operation. Investigate every miss, even before the overdue alarm. |
| Recovery time | Aim for verified sign-in within one hour of starting recovery. Include mirror transfer, storage provisioning and validation. Measure with the actual repository before relying on this target. |
| Retention | Keep all complete pairs for at least 30 days, plus reconciliation holds and the last known good copy. Protect object versions against deletion by the cluster for at least 35 days. |
| Verification | Check writer health and the latest successful Job daily. Read back the entire repository weekly and rehearse a restore monthly and before upgrades. |

Restic encrypts the whole API `/data` tree together, including `db.json`,
its durable copy, users, passkeys, profile JSON, workouts, uploads, push
keys, integrations and the signing file `secret`. Only the filesystem's
`lost+found` is excluded. Never regenerate or replace the signing file
independently. A retained PV alone cannot recover a lost storage system.

## Before enabling the schedule

1. Confirm the approved, dedicated HTTPS S3 repository, region, TLS trust,
   capacity, egress restrictions and retention with the storage operator.
   Require a failure domain independent of the application volume. The
   observability Garage instance shares the NAS. Never use its buckets.
   Allow the cluster identity to list, read and write only the dedicated
   prefix and delete only Restic locks. Reserve pruning and recovery of
   protected object versions for an offline identity.
2. Use the pinned Restic client to check the existing repository. Initialize
   only a confirmed new repository with operator authorization. A failed
   check is never permission to initialize. Have the operator map the
   approved item through the management `1password` ClusterSecretStore.
   [ExternalSecret](external-secret.yaml) expects item `opengym-backup`
   with fields `repository` (Restic S3 over HTTPS), `password`,
   `access-key-id`, `secret-access-key` and `region`. Change references
   during review if the approved item differs. Keep actual endpoints,
   credentials, snapshot IDs and user content out of Git, logs and tickets.
3. Escrow the encryption password, read-only recovery access, DNS/TLS
   procedure and storage recovery instructions outside the cluster and
   the repository. A new S3 key cannot replace the encryption password.
   On each approved revision, archive the workload and Argo configuration,
   rendered manifests without resolved secrets, Kustomize version and
   the digest-pinned API, web and Restic images in separately encrypted
   offline storage. Verify checksums and reproduce the render from that
   archive. From the repository root, use a protected destination.

   ```sh
   git archive --output="${offline_dir:?}/opengym-config.tar" "${approved_revision:?}" -- \
     k8s/apps/workloads/opengym k8s/argocd
   ```

4. Prove the read-only, same-node RWO mount, shared locks and UID 1000
   access on disposable storage using the intended driver. Confirm the
   status metrics and operator notification route. Review a separate PR
   adding `components: [../../recovery]` to the management Kustomization
   only for the enrolled, running 1.4.7 pair. Review egress to the approved
   endpoint and the daily interruption with the owner. Never combine this
   with the signup or hold patch. The only existing resource that should
   change is the Deployment. Expect two generated script ConfigMaps,
   the ExternalSecret, a PrometheusRule and a CronJob. No prune or rebind.
5. After approval and sync, verify that the ExternalSecret is Ready, the
   writer is running the wrapper, both apps remain healthy on their
   original retained claims, and the rules are loaded. Only the Job
   receives the backup credentials. Confirm a controller-created Job
   with the expected CronJob owner, schedule timestamp and completion.
   Privately record the Job name, image digests, snapshot IDs, time and
   writable health after recovery. Keep external publishing disabled.

## What happens during writes

The Job checks repository access before requesting a stop. Its mount is
read-only. An exclusive advisory lock on the data directory blocks API
startup. The wrapper checks every two seconds and drains Node with SIGTERM
on contention. Readiness can lag. Clients can see errors during capture
and must retry interrupted writes. Check the last acknowledged revision
before replaying any uncertain edit.

The 1.4.7 server can exit zero after a failed final save or a forced drain.
The wrapper requires exit zero in under 4.9 seconds, replacement of both
account files, matching nonempty contents and no pending temporary file.
Only then does it remove the locked writer marker. The Job requires a
cooperating writer, successful lock handoff, the signing file and a
populated account database. Do not run any other writer, maintenance,
upgrade, manual Job or prune concurrently.

After a clean drain, the writer resumes when the lock releases, including
on a capture error. The data command has 300 seconds plus a 10-second
kill grace period. Liveness allows 400 seconds. A failed drain leaves
the marker, fails the backup and forces the wrapper to restart. Check
health, mounts, logs privately and pending writes before any retry.

A partial Restic backup may leave a snapshot. Only a successful data
command produces a second encrypted snapshot at `/complete` containing
the exact `/data` ID. Both use the same Job tag and host. Require a
successful scheduled Job and a unique matching pair. Never choose
`latest` or a prefix.

## Alerts and maintenance

- `OpenGymBackupFailed` fires after two minutes for a failed backup Job
  until a newer scheduled success. Inspect writer health, the stage that
  failed, secret readiness, storage capacity and locks.
- `OpenGymBackupOverdue` fires after ten minutes without the CronJob
  series, or ten minutes beyond 26 hours since success or creation.
  Check the schedule, suspension, placement, metrics and alert routing.
  A scrape failure can also remove the series.
- Preserve the last good pair, repair the cause and supervise a new
  capture. Verify receipt, writable health and alert resolution. Notify
  the owner of the actual recovery gap. Never remove a lock without
  establishing that its holder is gone.
- During a weekly maintenance freeze, run `restic check --read-data`
  with the offline identity. Inspect `restic forget --host opengym
  --group-by host,paths --keep-within 30d --dry-run` against the verified
  pairs. Retain both members at a cutoff, all holds and a last good pair.
  Remove only individually reviewed expired IDs, then prune and recheck.
  Never expire individual repository objects by age.

## One isolated exercise

Use a separate disposable cluster for the synthetic source or an approved
GitOps target with no access to live storage. Never substitute a live
profile. Use the same synthetic HTTPS origin and RP ID (`opengym.test`)
on both sides, a private trusted certificate, a fresh client profile and
a loopback-only TLS proxy to the correct pod's web port 8080. Verify SNI
and the selected pod. Do not publish a Service, Ingress, DNS record or
tunnel. Keep management and Flex out of the drill.

1. With the pinned pair, use disposable passkeys, close registration,
   invite a non-admin and check that invite and pairing codes are
   single-use. Sync two distinct synthetic routines in a known order,
   one finished test workout and a nonempty image. Check that the second
   routine is next. Record a private baseline of roles, revisions,
   identifiers, media checksum and expected history. Replace only this
   pod. Require a changed pod UID, unchanged retained bindings, fresh
   sign-in and identical state from both sessions. Freeze edits.
2. Run the same backup component on this source with a separate empty test
   repository, restricted credentials and a test alert receiver. The
   [controlled failure](../tests/failure-job.yaml) has no mounts, token
   or credentials. Select it **only on the disposable cluster**, with the
   same namespace and rules. Observe firing, delivery and resolution on
   the next successful scheduled run. Never break a real backup or send
   an external notification without approval. Use the scheduler, not a
   manually created backup Job.
3. Select the successful scheduled pair. Start the recovery timer.
   Suspend further captures and pruning, wait for writers to the repository
   to finish, and make a byte-for-byte encrypted mirror using read-only
   access. Verify it with `restic --no-cache --no-lock check --read-data`.
   `restic copy` into another repository can change IDs. Present the mirror
   as a separate read-only `opengym-archive` claim accessible to UID 1000.
   The temporary `opengym-drill` 1Password item needs only `password`,
   `successful-job` and the full `snapshot-id` of the data snapshot.
4. Use the phase directories below in order. Render each separately with
   `kustomize build`. Keep them outside management discovery. Verify the
   namespace, lack of routes, mounts and policy enforcement before attaching
   data. Use a matching control and a restricted probe to check DNS, other
   pods and outbound access. Block access to production at the network
   boundary as well. Stop if storage identity or isolation is uncertain.

| Phase under `recovery/isolated/` | Required state |
| --- | --- |
| `standby` | Fresh `opengym-recovery` namespace, deny all ingress and egress, zero replicas, new empty retained `opengym-restored` claim. Compare claim and PV UIDs and backing handles with source, archive and Flex. |
| `restore` | Same stopped pair plus a suspended Job, script and drill ExternalSecret. Verify the mounted mirror and empty target. No S3 credentials, live mounts or integrations. Review changing only Job suspension to false on the drill target. |
| `standby` | Require successful verified restore. On failure quarantine the partial target and start with a fresh claim. Confirm Job, archive mount, script and secret removal before any API starts. Compare every file's checksum, owner and mode privately, including `secret`. |
| `verify` | Start one pinned pair. Check writable health, rejected signup, fresh passkey sign-in, roles, pairing, replay rejection and re-pairing. Compare the original revision, routines, finished history, media and next routine. Record elapsed time through sign-in. |

5. For a synthetic rollback only, return to `standby`, wait for zero pods
   and detach, then select `rollback` to run the [previous pinned pair](../README.md#acceptance-and-rollback)
   and its matching init check on the same restored claim. Repeat all checks,
   select `standby` again, wait for detach and repeat on `verify`. The
   1.4.6 API may exhaust the termination grace period. Keep writes frozen,
   wait for complete termination and check integrity before restarting.
   Never use the 1.4.7 backup wrapper with an untested version.
6. Stop the drill and confirm detach. Remove sessions, temporary mapping,
   proxy, test receivers, credentials, Jobs and mirror. Pruning protection
   deliberately retains the namespace and target. Verify identities and
   arrange approved erasure of only the disposable volumes, including
   retained backing storage. Recheck both live applications and bindings.
   Record only sanitized timings, versions, comparisons and cleanup.

## Real recovery and upgrades

Freeze client traffic and offline sync. Before an upgrade obtain a
verified pair. Suspend the CronJob through Git, then wait for every Job
to finish and detach. Remove the component in a separate approved
revision, review its writer restart and deletion of backup resources only,
and monitor manually. Select the [install hold](../README.md#acceptance-and-rollback)
separately. Verify zero writers and endpoints, unchanged retained storage
and preserved ingress, DNS and TLS. Never delete or overwrite the original
claim or run two application writers.

Preserve a stopped immutable copy of newer data and outstanding client
changes. Check schema compatibility in isolation. If a downgrade needs
older data, restore a known-good pre-upgrade pair onto **fresh** storage
first. For a real recovery use the archived original origin and RP ID
inside an isolated network. Synthetic passkeys cannot verify a different
RP ID. Reconcile newer logs, completion IDs, account changes, revocations,
tokens and integrations with the owner. Revoke or reissue credentials
that may have rolled back before reconnecting. Never infer completions
from dates or promote drill credentials. Stay held on uncertainty.
Require approved GitOps cutover of both pins and the sole writer,
health, fresh login, correct history and next workout, unchanged Flex
and resumed verified backups before releasing clients.

## Regression checks

Run from the repository root with Kustomize, Python 3, PyYAML and
Prometheus 3.1 promtool. The offline Docker regression needs Bash, jq,
OpenSSL, UID/GID 1000 and cached pinned API and Restic images. Append
`--sudo` only if local Docker requires passwordless sudo. It uses no
network, published ports, cluster credentials or external data.

```sh
python3 -m unittest discover -s k8s/tests -p test_opengym.py
bash k8s/apps/workloads/opengym/tests/alerts.sh
bash k8s/apps/workloads/opengym/tests/rehearsal-local.sh
```

The regression checks cannot establish notification delivery, real device
access, management CSI behavior or independent production storage.
