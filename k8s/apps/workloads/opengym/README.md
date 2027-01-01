# OpenGym pilot on the management cluster

`https://opengym.apps.fondevilla.io` is the confirmed permanent origin for
LAN-only access. The passkey RP ID is `opengym.apps.fondevilla.io`.
The install hold provisions DNS, TLS and storage with zero replicas. The
owner creates the first profile in a browser on the trusted LAN. After
registration, the same instance runs invite-only on the same volume.

OpenGym uses separate storage from `in-cluster-hwpo-flex`. After enrollment,
a profile can create a scoped REST API token in **Settings → Integrations →
API tokens**. For importing saved routines, give **Plans & routines** the
**Change directly** permission and leave the other categories off. The
pilot uses Flex for workout order and completion. MCP is disabled.

The [backup and recovery runbook](recovery/README.md) covers the optional
schedule, alert tests, fresh-claim restore and application rollback. For
an enrolled instance, keep signup closed throughout recovery. The isolated
exercise uses disposable profiles and leaves the live training data alone.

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
python3 -m unittest discover -s k8s/tests -p test_opengym.py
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

## Create the owner profile

When the owner is ready, replace the `install-hold.yaml` patch in the
management Kustomization with `owner-signup.yaml` and merge that revision.
Argo starts one pod. Signup is open on the trusted LAN until the invite-only
revision syncs. The first profile created becomes the owner.

1. Once the pod is Ready, open `https://opengym.apps.fondevilla.io` in your
   usual browser on the LAN. Select **Create profile** and save your passkey
   on your phone, security key or personal passkey manager.
2. Open **Settings → Account → Admin dashboard** and confirm yours is the
   only profile. Close registration as soon as the profile exists.

The signup pod accepts the fresh claim and tolerates the files OpenGym
creates before registration. A replacement signup pod stops if it finds an
account database or other application data. For an existing owner, use
invite-only mode directly.

## Close registration

Remove the `- path: owner-signup.yaml` line from the management
Kustomization. Merge and wait for Argo to show the revision Synced and
Healthy. The replacement pod uses the same claim, requires the existing
database and signing key, and runs with `INVITE_ONLY=1` and
`FIRST_USER_ADMIN=0`. Sign out and sign back in with the owner's passkey.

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

On the isolated synthetic instance, issue one single-use invite, verify the
pilot is not an admin, pair the phone and browser and complete initial sync.
Create a synthetic routine and finished workout. After an approved GitOps
pod replacement, verify a new pod UID, unchanged PVC/PV UIDs, fresh login,
pairing and both records on both devices. Record only revisions and sanitized
results. Never put passkeys, invites, profiles or raw API responses in issues.

To stop at either stage, select `install-hold.yaml` as the only phase patch
through Git. This stops the writer and restores the invite-only settings.
Verify the pod has exited, the Service has no endpoints and the same PV and
PVC remain Bound. Resume an enrolled installation by removing the hold
patch. Keep the Ingress, DNS and TLS in place.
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
