# BookOrbit for a Kindle running KOReader

**Start with private access.** Use the BookOrbit plugin on the Kindle to
browse, download and sync. At home the Kindle uses ordinary Wi-Fi. Away from
home it joins a travel router that runs Tailscale. The same saved address works
in both places. No BookOrbit endpoint needs to be public.

**Remote pilot blocked as of 17 December 2026.** The `local-lan` Connector
reports Ready, but its StatefulSet has **zero of one** replicas running.
Kubernetes rejected the privileged `sysctler` and `tailscale` containers
under baseline Pod Security. Start with the LAN pilot. Before enabling the
travel route, resolve connector admission separately and verify a ready pod
and an end-to-end connection. Keep the public tunnel disabled.

Choose the direct option if carrying a router is inconvenient and the Kindle
passes the TLS checks below. Both designs use one library, one BookOrbit
instance and one reader account. Neither requires Amazon delivery, a separate
OPDS catalog or a second progress server.

## Two ways to reach the library

![The Tailscale and Cloudflare routes converge on the KOReader gateway. The private web reader uses Cilium. BookOrbit reads Calibre over NFS and uses separate TrueNAS iSCSI volumes for PostgreSQL and application files.](diagrams/access.png)

The hostnames are proposals. Choose one Kindle route. The web address stays
private in both cases.

| Decision | Private via Tailscale · recommended | Direct via Cloudflare Tunnel |
|---|---|---|
| Kindle server | `https://reader.apps.fondevilla.io` | `https://reader.fondevilla.io` |
| Away from home | Join a dedicated travel-router Wi-Fi network | Join Wi-Fi or a personal hotspot |
| At home | Reach the private address directly | Use the same public endpoint, which depends on Internet access |
| Exposure | A private IP on TCP 443, restricted to approved clients | Internet-facing device API. Cloudflare terminates TLS and can see the credentials and book contents |
| Main cost | Carry and maintain a router that can forward clients into Tailscale | Maintain a public authentication surface, tunnel and abuse controls |

### Private route

Give the reader gateway its own internal LoadBalancer address through Cilium
IPAM and BGP. Reserve that address for the gateway. The shared ingress IP also
serves other applications, so granting the router access to that IP would give
it a route to those applications too. Use ExternalDNS in DNS-only mode and
cert-manager's `letsencrypt-prod` DNS challenge. The name can resolve publicly
to a private address. Enforce access at the network boundary.

The `local-lan` Tailscale Connector is configured to advertise `10.253.0.0/24`.
Verify route approval and forwarding. Have the travel router accept this route,
forward only Kindle traffic to the reserved address on TCP 443 and apply source
NAT so Tailscale sees the router's identity. Limit that identity to the same
single IP and port. Check for broader grants. Give the Kindle a separate Wi-Fi
network and ensure its DNS resolver returns the private address even with DNS
rebinding protection. An ordinary phone hotspot alone does not provide this
route. The Kindle needs no VPN client.

### Direct route

Publish only the reader hostname through a dedicated Cloudflare Tunnel. An
in-cluster connector opens the tunnel outbound and can reach only the reader
gateway for application traffic. Use a verified TLS connection to the gateway.
Keep the public DNS record under the tunnel's ownership. No router port
forward, public Kubernetes address or route to the web login is needed.

Disable shared caching, browser challenges and interactive Access login on
this hostname. KOReader expects API responses and book files. Have the gateway
accept client IP information only from the trusted connector. Rate-limit failed
authentication by client IP while allowing bursts of cover requests and sync
batches. Disable the public route to withdraw remote access independently.

**Check the Kindle's TLS behavior before using untrusted Wi-Fi.** The KOReader
v2026.07.1 release predates the [upstream certificate verification change](https://github.com/koreader/koreader-base/commit/a85fba9e9707030bf225e60c5c386c4763ee7570).
The BookOrbit v3.13.0 [HTTP proxy transport](https://github.com/bookorbit/bookorbit/blob/v3.13.0/koreader-plugin/bookorbit.koplugin/bookorbit_proxy.lua)
also disables certificate verification. Leave KOReader's HTTP proxy off. With
no reader credentials entered, check that the installed build rejects an
untrusted issuer and a wrong hostname on controlled test endpoints. If either
is accepted, keep the Kindle on trusted Wi-Fi behind the private router and
update the reader before enabling direct access.

## What the Kindle can reach

Use a small reverse proxy as the reader gateway. It accepts just the selected
hostname, validates normalized paths and methods, and streams responses from
BookOrbit. Preserve the `X-Auth-User` and `X-Auth-Key` headers and required
query parameters. Treat the key as a reusable password. Exclude credentials,
query strings, book titles and request bodies from logs and traces.

For [BookOrbit v3.13.0](https://github.com/bookorbit/bookorbit/releases/tag/v3.13.0),
the [plugin client](https://github.com/bookorbit/bookorbit/blob/v3.13.0/koreader-plugin/bookorbit.koplugin/bookorbit_api.lua)
uses the following operations beneath `/api/v1/koreader`. Allow only the
specific routes used by the pinned plugin within these groups.

| Operation | Device access |
|---|---|
| Authenticate | GET `users/auth` |
| Pull and push position | GET `syncs/progress/{document}` and PUT `syncs/progress` |
| Browse and download | GET catalog lists, details, images, manifests and files under `plugin/catalog/`. POST book queries. PUT rating and read status |
| Match and sync | POST the plugin's match, reading statistics, book state, progress, sweep, annotation and bookmark exchange requests, including acknowledgements |
| Device preferences | GET and PUT device delivery settings. GET plugin version |

Deny all other requests, including the website, setup, credentials, device
administration and plugin packages. Install updates manually from a trusted
release. Recheck the device routes when upgrading. A blanket rule for the
whole KOReader prefix would also forward [management endpoints](https://github.com/bookorbit/bookorbit/blob/v3.13.0/server/src/modules/koreader/koreader.controller.ts).

## How reading and sync work

![The Kindle downloads an EPUB, reads offline, then sends a note and progress to BookOrbit. A web reader adds a highlight that returns on the next Kindle open.](diagrams/sync.png)

1. On the trusted LAN, create the owner using the setup token. Create a
   non-admin account for daily reading with access to the intended library and
   `koreader_sync`. Sign in to the web reader with that account. In **Settings
   → KOReader**, enable sync and generate a unique KOReader login.
2. Install the [matching unconfigured plugin](https://github.com/bookorbit/bookorbit/tree/v3.13.0/koreader-plugin#install-manual)
   and sign in using the selected Kindle server above, without an API suffix.
   The [preconfigured download](https://github.com/bookorbit/bookorbit/blob/v3.13.0/client/src/features/koreader/composables/useKoreaderSync.ts#L105-L111)
   embeds the browser's origin and a reusable key. Downloading it from the
   private web UI would point the Kindle at the wrong host.
3. Enable **Auto-sync** and **Two-way highlights & bookmarks**. Leave KOReader's
   built-in Progress sync unconfigured to avoid duplicate updates. Download
   the original EPUB from the plugin catalog. BookOrbit matches files by
   fingerprint. A separately converted or edited copy can lose exact position
   and highlight matching even when the title is identical.
4. Open a book to pull the latest position. When online, closing or suspending
   pushes changes. After offline reading, reconnect and use **Sync now** for
   that book before switching devices. Review any position conflict before
   jumping. Web-to-Kindle positions can be approximate. A whole-library sweep
   is manual.

## Homelab placement and data ownership

Read-only inspection on 17 December 2026 found a running Calibre deployment,
its bound `calibre-library` claim and healthy CloudNativePG databases.
No BookOrbit namespace or Argo application was present. Cilium and the
Tailscale operator reported Healthy and OutOfSync. The connector pod was
absent. Verify the actual route before relying on it.

| Component | Proposed design |
|---|---|
| BookOrbit | One pod in the management cluster's `bookorbit` namespace. One internal service on port 3000. Use a pinned release and a single writer during upgrades. |
| Web UI | `https://bookorbit.apps.fondevilla.io` as the application URL. Private Cilium ingress, DNS-only ExternalDNS and cert-manager. Restrict the full UI and API to the trusted LAN. Allow only that ingress and the reader gateway to reach the app. |
| Source books | Calibre continues to own the 100 GiB TrueNAS NFS library. Reference the export behind `calibre-library-truenas` through a separate retained volume and claim in BookOrbit's namespace. Use a read-only NAS identity, a read-only `/books` mount and BookOrbit's **Read-only library** setting. Schedule scans after Calibre imports settle. Leave Calibre's database, claim and files untouched. |
| Catalog and sync | Dedicated single-instance CloudNativePG PostgreSQL 18 database with a non-superuser owner. Provision `vector`, `pg_trgm`, `uuid-ossp` and `unaccent`. Only BookOrbit needs application access on port 5432. |
| Writable storage | Use the management cluster's `truenas-iscsi` class for two retained ReadWriteOnce volumes. CloudNativePG requests 20 GiB for PostgreSQL with in-use expansion enabled. BookOrbit requests 10 GiB for `/data`. Keep `/tmp` on `emptyDir`. |
| Secrets | 1Password through External Secrets for the setup token, JWT signing key and optional tunnel token. CloudNativePG manages the database login. Keep KOReader credentials separate from the owner login. |

[BookOrbit's storage guidance](https://github.com/bookorbit/bookorbit/blob/v3.13.0/docs/STORAGE.md)
calls for local writable filesystems and lists writable network storage as
unsupported. It gives no specific assurance for iSCSI. This pilot follows the
cluster's existing CloudNativePG setup. TrueNAS presents a block device for
each claim, and the worker mounts ext4 to provide file locking and atomic
renames. After a safe detach, another worker can mount the same volume.
All three volumes depend on TrueNAS availability.

Back up the database, application files and recovery keys as a set, separately
from the Calibre library. Stop BookOrbit while taking a PostgreSQL-consistent
backup and copying `/data`. Keep encrypted nightly backups outside this TrueNAS
system and test an isolated restore before upgrading. A rescan can rebuild the
catalog but cannot recover reading history.

Monitor the internal `/api/v1/health` check, free disk space, certificate
expiry and time since the last successful backup. If the library mount is
unavailable, pause scans until it returns to avoid marking books missing.

## Pilot and acceptance

- **Stage privately.** The [management ApplicationSet](../../../argocd/applicationsets/management/apps-control-plane.yaml)
  already lists BookOrbit and Calibre. Adding a BookOrbit management
  overlay to `main` can trigger
  automatic sync and pruning. Keep the owner setup and first scan private.
- **Prove isolation.** Test the approved travel router, an unrelated tailnet
  client and an external network. Only the approved route should work in
  private mode. Deny the router access to the shared ingress, Calibre and
  PostgreSQL. On the reader hostname, missing credentials should return 401
  on the auth route. The web root, setup and credential routes should be
  blocked even with valid reader credentials.
- **If using the tunnel**, repeat those device checks from a mobile hotspot.
  Confirm the Kindle receives JSON and cover images without redirects, and
  that a second request without credentials cannot retrieve a cached book.
  Stop the tunnel and verify that the LAN web reader still works.
- **Prove sync.** Download a DRM-free EPUB away from home. Read offline, add a
  note, reconnect and sync. Check it in the web reader, make a second highlight
  there and confirm it returns on the Kindle. Verify that Calibre's source file
  is unchanged. Repeat after a pod restart.
- **Recover safely.** If the Kindle is lost, disable sync immediately and
  rotate the KOReader credentials. This disconnects every device using that
  reader login and preserves server history. For a service rollback, withdraw
  the reader route and stop the app while preserving its data. Restore a
  matching backup if a database migration prevents downgrading.

Further reading — [KOReader plugin](https://bookorbit.app/koreader-plugin) ·
[Sync behavior](https://bookorbit.app/koreader) ·
[File matching](https://github.com/bookorbit/bookorbit/blob/v3.13.0/docs/KOREADER_HASH_MATCHING.md) ·
[External PostgreSQL](https://bookorbit.app/installation#external-database) ·
[Tailscale subnet routers](https://tailscale.com/docs/features/subnet-routers) ·
[Cloudflare Tunnel on Kubernetes](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/deployment-guides/kubernetes/)
