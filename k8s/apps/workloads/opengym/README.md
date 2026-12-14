# OpenGym pilot on the management cluster

`https://opengym.apps.fondevilla.io` is the confirmed permanent origin for
LAN-only access. The passkey RP ID is `opengym.apps.fondevilla.io`.
The **install hold** keeps `in-cluster-opengym` at zero replicas. The Cilium
Ingress stays in place so ExternalDNS publishes the hostname and cert-manager
requests TLS before the owner is enrolled. A separate reviewed revision starts
the application. A healthy held application is not a working pilot.

This is separate from `in-cluster-hwpo-flex`. No Flex claim, bridge, active
training queue, AI provider or real athlete data. Scoped API tokens and MCP
are explicitly off; native device pairing is independent. Use a disposable
pilot profile and synthetic workouts until the recovery and completion gates pass.

## Before merging

The management ApplicationSet tracks `main` with automatic sync, pruning and
self-healing. Obtain approval for each revision. Never apply the manifests
directly. Verify the DNS target and LAN isolation **before** enrollment. Keep
`ORIGIN`, `RP_ID`, the Ingress host, DNS annotation and TLS hosts aligned.
A previously registered passkey is not portable to a new RP ID. Render from
the repository root:

```sh
kustomize build k8s/argocd
kustomize build k8s/apps/workloads/opengym/overlays/management
python3 -m unittest discover -s k8s/tests -p test_opengym.py  # both phases
```

On an authorized operator host, set `MGMT_CONTEXT` to the verified management
context. Define `get` and `host` for all phases. Run the inventory checks
that follow them **only for a new install**. Stop on any error,
existing ownership or ambiguity; missing read access is not a clean result.

```bash
set -euo pipefail
get() { kubectl --context "${MGMT_CONTEXT:?select the management context}" get "$@"; }
host=opengym.apps.fondevilla.io
```

```bash
get namespace opengym --ignore-not-found -o name | awk 'NF {exit 1}'
get -n argocd applications.argoproj.io in-cluster-opengym --ignore-not-found -o name | awk 'NF {exit 1}'
get pv -o json | jq -e 'all(.items[]; .spec.claimRef.namespace != "opengym")'
get ingress,httproutes.gateway.networking.k8s.io,certificates.cert-manager.io,dnsendpoints.externaldns.k8s.io -A -o json |
  jq -e --arg host "$host" '
    [.items[].spec | (.rules[]?.host, .tls[]?.hosts[]?, .hostnames[]?, .dnsNames[]?, .endpoints[]?.dnsName)
      | strings | ascii_downcase | rtrimstr(".")]
    | all(.[]; . != $host and . != ("*." + ($host | split(".")[1:] | join("."))))'
get ingressclass cilium -o json | jq -e '.spec.controller == "cilium.io/ingress-controller"'
get crd ciliumnetworkpolicies.cilium.io -o json | jq -e 'any(.status.conditions[]; .type == "Established" and .status == "True")'
get clusterissuer letsencrypt-prod -o json | jq -e 'any(.status.conditions[]; .type == "Ready" and .status == "True")'
get storageclass truenas-iscsi -o json | jq -e '
  .provisioner == "org.democratic-csi.control-plane.iscsi" and
  .reclaimPolicy == "Retain" and .volumeBindingMode == "Immediate"'
```

Check the read-only Argo inventory for other applications targeting this
namespace/path and the health of Cilium, cert-manager, ExternalDNS, iSCSI and
Flex. Record Flex's application, Deployment, PVC and PV UIDs privately for
comparison. Inspect catch-all routes, tunnels and DNS overrides separately.
Verify Cilium policy enforcement and the shared ingress VIP on the approved
LAN. The pod policy permits the ingress identity on web port 8080 only, not
port 3000. It **cannot** distinguish a LAN user from a WAN user behind that
ingress. Confirm edge and inter-network restrictions for IPv4 and IPv6,
including access through the shared VIP from untrusted workloads. Require
confirmation of no public proxy, port-forward or tunnel.

Management ExternalDNS watches Ingresses and publishes the assigned Cilium
VIP in Cloudflare (DNS only, proxy disabled). Do not create a manual DNS
record or hard-code the VIP. The private address can be publicly resolvable;
network restrictions, not DNS, enforce LAN access. `letsencrypt-prod` uses
DNS-01 and the hostname appears in certificate transparency logs.

## First approved sync: hold

Keep `- path: install-hold.yaml` in `overlays/management/kustomization.yaml`.
For a new install expect the namespace, Cilium policy, retained RWO claim,
ClusterIP Service, stopped Deployment and Ingress. For an existing held
installation without a route, the diff should only add the Ingress. Check
for competing host ownership first. No resources should be pruned or replaced,
and Flex must remain unchanged. After sync verify zero pods and the separate
`opengym-data` claim. `Immediate` binding means no temporary app writer is
needed. Retain the PVC/PV UIDs privately.

```bash
get -n opengym pods -o json | jq -e '.items | length == 0'
get -n opengym ingress opengym -o wide
get -n opengym certificate opengym-tls -o json | jq -e 'any(.status.conditions[]; .type == "Ready" and .status == "True")'
get -n opengym endpointslices -l kubernetes.io/service-name=opengym -o json | jq -e '[.items[].endpoints[]?] == []'
dig +short "$host" A
dig +short "$host" AAAA
get -n opengym pvc opengym-data -o json | jq -e '
  .status.phase == "Bound" and .spec.accessModes == ["ReadWriteOnce"] and
  .spec.storageClassName == "truenas-iscsi" and (.spec.volumeName | length > 0)'
volume=$(get -n opengym pvc opengym-data -o jsonpath='{.spec.volumeName}')
get pv "$volume" -o json | jq -e '
  .status.phase == "Bound" and .spec.persistentVolumeReclaimPolicy == "Retain" and
  .spec.claimRef.namespace == "opengym" and .spec.claimRef.name == "opengym-data"'
```

After DNS propagation, compare the answers with the assigned private Ingress
address(es). Require a matching address and no unexpected targets. With no
backends the Ingress may return HTTP 503; do not expect API health yet.

The one API writer owns `/data` as UID/GID 1000. Back up the entire volume,
including the generated signing secret, profiles, passkeys, logs and uploads.
Retention is not a backup. Use 1Password / External Secrets for any future
credentials; never put them or enrollment material in Git or Linear.

## First owner, once only

Keep the cluster locked on every revision. An empty instance cannot issue
its own first invite. Never turn on open enrollment behind the shared
ingress, not even briefly. Skip seeding if an owner already exists.

1. For a new installation, prepare the first profile **off-cluster** with
   the rendered image pins and an empty, encrypted, owner-only data directory.
   Use an isolated workstation, a loopback-only HTTPS proxy and a local-only
   hostname override. Use the final `ORIGIN` and `RP_ID` with a trusted
   certificate for that hostname. Do not export the cluster's TLS key. Make
   sure neither container port is reachable from another machine and no
   other user can access this workstation. If this is not possible, stop.
2. Override only `INVITE_ONLY=0` and `FIRST_USER_ADMIN=1` on this private
   API. Register one owner passkey, verify admin access and exactly one
   profile, then stop both containers even on failure. Restart against the
   same directory with the unmodified locked settings. Verify fresh sign-in
   and HTTP 403 for an uninvited registration. Stop both containers again.
3. Keep the hold in place. Have the operator seed the bound claim via the
   approved encrypted restore procedure. Verify the destination has no app
   files and no writer is running. Transfer the **whole** stopped `/data`, including `secret`,
   retaining UID/GID 1000 and restrictive modes. Never overlay an existing
   instance, put profile data in Git, or use the Flex claim. If secure
   seeding is unavailable, defer enrollment rather than opening sign-up.
4. Verify the copy, detach the restore mount, and remove the local override
   and proxy. The read-only `require-seed` init container checks for readable,
   nonempty `db.json` and `secret` before the API can generate new files. It
   does not verify the owner or the integrity of a restore. On failure keep
   the writer stopped; never bypass the check or open registration.

## Second approved sync: activate

Remove **only** the `- path: install-hold.yaml` line, not the file. Re-render
and review: only `replicas: 0 → 1` should differ. Recheck
host ownership, DNS, edge isolation and claim identities before approval.
The existing Ingress serves only web; nginx proxies `/api` over loopback.
Wait for the expected revision, Synced/Healthy, one ready pod and a Ready
`opengym-tls` certificate.

## Acceptance and rollback

Use the read-only account in the home-agent homelab tools guide. Check the
original Flex identities and HTTPS service before and after each sync. From
the trusted network with the context and `get` function above:

```sh
get -n opengym deploy,pod,pvc,ingress,certificate
curl -fsS "https://$host/api/health" | jq -e '.ok and .writable and .users == 1'
curl -fsS "https://$host/api/config" | jq -e \
  '.invite_only == true and .allow_guest == false and (.password_login != true)'
```

Run the one-user check before issuing the first invite. Verify HTTP redirects
to HTTPS, trusted TLS on phone and desktop, fresh owner passkey login and
HTTP 403 on registration without an invite. Verify denial of both web and API
from an unapproved network, including the direct VIP with the hostname/SNI;
NXDOMAIN alone is not proof. Check alternate ingress routes and direct pod
ports from an untrusted workload. Stop on unexpected access.

Dispose of staging copies securely. Issue one single-use invite, verify the
pilot is not an admin, pair the phone and browser and complete initial sync.
Create a synthetic routine and finished workout. After an approved GitOps
pod replacement, verify a new pod UID, unchanged PVC/PV UIDs, fresh login,
pairing and both records on both devices. Record only revisions and sanitized
results. Never put passkeys, invites, profiles or raw API responses in issues.

**Stop/rollback:** restore the hold line through an approved Git revision.
Expect only a scale-down to zero and no pruning. Verify the pod has exited,
the Service has no endpoints and the same PV and PVC remain Bound. Keep the
Ingress, DNS and TLS in place.
Never remove the namespace, PVC, PV or ApplicationSet entry. `create-update`
does not stop an existing Application when its entry disappears.

Before changing versions, preserve new logs, verify an isolated whole-volume
restore and check compatibility on a stopped copy. Revert both image pins
together through Git while held, then repeat activation and acceptance. If
incompatible, stay held and use a separately reviewed restored copy. Never
run two writers. The 1.4.7 pair adds graceful API shutdown. The matching
1.4.6 pair for a **synthetic** rollback rehearsal is:

```text
ghcr.io/duartesantos8/opengym-api:1.4.6@sha256:1913df42d97a3187a02281359b4b8b4835c844ea0f6665cb17cca07e74ec7f00
ghcr.io/duartesantos8/opengym-web:1.4.6@sha256:0090133859add25df7e53d707176071d10654bac4611ab57924430b76f6b0d53
```

[Upstream hosting](https://github.com/DuarteSantos8/openGym/blob/v1.4.7/docs/SELF_HOSTING.md)
· [Kubernetes](https://github.com/DuarteSantos8/openGym/blob/v1.4.7/docs/SELF_HOSTING_KUBERNETES.md)
