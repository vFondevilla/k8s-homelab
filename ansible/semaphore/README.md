# Semaphore UI CE automation — catalog and caller

Configuration and caller half of the approved Semaphore UI CE automation for
k8s-homelab. This directory owns the declarative catalog, the idempotent
provisioner, the end-to-end verifier, the MCP launcher, and their offline
tests. The Kubernetes component (namespace, Service `semaphore`, bootstrap
Secret `semaphore-admin`, ApplicationSet) is owned by the platform agent and
is deliberately not touched here.

Nothing in this directory deploys, modifies live systems, or stores secrets:
the catalog carries names and 1Password field references only, and the
scripts read credential values at run time from 1Password (vault `Lab`).

## Versions and sources

| Component | Pin | Verified against |
|---|---|---|
| Semaphore UI (server) | v2.20.23 | released source: `api/integration.go`, `api/router.go`, `db/*.go`, `services/tasks/local_executor.go`, `services/schedules/SchedulePool.go`, `db/sql/migrations/v2.20.12.sql`, `v2.20.17.sql`, `v2.20.18.sql` |
| MCP adapter | `cloin/semaphore-mcp` v1.0.6 (PyPI `semaphore-mcp==1.0.6`, image `ghcr.io/cloin/semaphore-mcp:1.0.6`) | released source: `src/semaphore_mcp/` (stdio transport, `SEMAPHORE_API_TOKEN` auth, tool schemas) |

Behavior facts the catalog and verifier rely on (all confirmed in the pinned
sources):

- **Webhook = "integration".** Public endpoint `POST /api/integrations/<alias>`;
  the alias is generated server-side (`random.String(16)`) and is a locator,
  not the auth. `auth_method: hmac` verifies a lowercase hex HMAC-SHA256 of the
  raw request body in the integration's fixed `auth_header`, no prefix
  (`isValidHmacPayload`, sha256, empty prefix).
- **Receipts.** A started task answers HTTP 204 with `X-Semaphore-Task-ID`
  (plus `X-Semaphore-Template-ID`, `X-Semaphore-Project-ID`,
  `X-Semaphore-Integration-ID`, `X-Semaphore-Inventory-ID`). Invalid
  signatures are silently skipped and also answer 204 — **without** the
  receipt header — so the receipt is the only acceptance oracle.
- **Key store wiring.** The integration secret is an access key (`string` or
  `login_password` type) referenced by `auth_secret_id`; the value is
  encrypted at rest (`SerializeSecret`) and never returned by the API.
  Inventory SSH credentials are access keys of type `ssh`
  (`{login, private_key, passphrase}`), loaded into a per-task ssh-agent and
  passed to ansible as `--user <login>`.
- **Template-owned `--check`.** Template `arguments` (a JSON array string) are
  appended to every `ansible-playbook` invocation of the template
  (`local_executor.go getCLIArgs`); with `allow_override_args_in_task: false`
  a task cannot inject competing arguments. `task_params.limit: ["gx10"]`
  becomes `--limit=gx10` on every run. `hide_dry_run`/`hide_diff` remove the
  per-task toggles so no caller can add a second `--check`/`--diff`.
- **Concurrency.** `project.max_parallel_tasks: 1` makes the task pool queue
  new tasks while one is active for the project (`TaskPool.go`).
- **Native UTC cron.** Schedules store a 5-field `cron_format`; the scheduler
  evaluates cron in `SEMAPHORE_SCHEDULE_TIMEZONE` (server default `UTC`),
  reported by `GET /api/info` as `schedule_timezone`. The server validates
  cron natively via `POST /api/project/<pid>/schedules/validate`.
- **Roles.** Built-in roles are seeded by migration v2.20.12
  (`owner` 15, `manager` 5, `task_runner` 1, `guest` 0); v2.20.18 adds
  `CanReadProject` (128) to every role, so the built-in `task_runner` can run
  tasks *and* read task status/raw output — exactly what the MCP path needs.
- **MCP v1.0.6.** stdio transport always authenticates with
  `SEMAPHORE_API_TOKEN` (`Authorization: Bearer`); launch tool `run_task`,
  status tools `get_task` / `get_task_raw_output`. Note: the adapter's
  top-level `dry_run` argument is a no-op on v2.20.23 (the task model reads
  `dry_run` from `params`), which is another reason `--check` is
  template-owned and never passed by callers.

## Architecture

```
MCP client (agent/IDE)                      fixed HMAC webhook caller
      | stdio                                        |
run-mcp.sh  ── op read (1Password) ─┐               |
      |                             v               v
semaphore-mcp v1.0.6        POST /api/integrations/<alias>   (X-Homelab-Signature)
      | Authorization: Bearer <task-runner token>    |
      v                                              v
+--------------------------- Semaphore UI v2.20.23 ---------------------------+
| project homelab-ansible (concurrency 1)                                     |
|   repository k8s-homelab (https, main, none-key)                            |
|   inventory homelab-inventory (file: ansible/inventory.yml, ssh key gx10-ssh)|
|   template gx10-check (ansible/gx10.yml, arguments ["--check"], limit gx10)  |
|   schedule gx10-check-daily (cron "30 5 * * *", UTC, active)                |
|   integration gx10-check-webhook (hmac, X-Homelab-Signature, key webhook-hmac)|
|   user task-runner (role task_runner) + API token (1Password)               |
+----------------------------------------------------------------------------+
      | ansible-playbook --inventory ansible/inventory.yml --limit=gx10 --check
      v
gx10 (10.1.1.230, user victor, SSH key from key store)
```

No custom orchestrator and no custom MCP server: provisioning uses the native
REST API (the same one the WebUI and the official `semaphore` CLI use — the
CLI lacks integration/webhook coverage, hence the API path), and the MCP half
uses the published adapter pinned to v1.0.6.

## Names, IDs, and how they are resolved

There is no state file. Every resource is ensured **by name** against the live
API on each run, so re-running is safe and the catalog stays the single source
of truth. Numeric IDs are assigned by the server and discovered by name.

| Object | Name (catalog) | Notes |
|---|---|---|
| Project | `homelab-ansible` | `max_parallel_tasks: 1` |
| Repository | `k8s-homelab` | `https://github.com/vFondevilla/k8s-homelab.git`, branch `main`, credential `github-public-anonymous` (type `none`; the repo is public) |
| Inventory | `homelab-inventory` | type `file`, path `ansible/inventory.yml`, SSH key `gx10-ssh` |
| Access keys | `github-public-anonymous`, `gx10-ssh`, `webhook-hmac` | types `none`, `ssh`, `string` |
| Template | `gx10-check` | playbook `ansible/gx10.yml`, arguments `["--check"]`, `task_params.limit: ["gx10"]` |
| Schedule | `gx10-check-daily` | cron `30 5 * * *` (UTC), active |
| Integration | `gx10-check-webhook` | `hmac`, header `X-Homelab-Signature`, secret key `webhook-hmac` |
| Webhook alias | server-generated | URL built by the server from its web host; stored in 1Password |
| User | `task-runner` | built-in role `task_runner` in the project |
| MCP token | name `mcp-stdio` | minted for the task-runner user, stored in 1Password |

## Credentials and 1Password references

Vault `Lab`, item `Semaphore UI` (fields matched by label, the convention of
`scripts/bootstrap-github-arc.py`).

Input fields (must exist before provisioning; 1Password is the source of
credentials):

| Field | Used for |
|---|---|
| `admin username` / `admin password` | bootstrap admin login; must match the k8s Secret `semaphore-admin` the platform seeds from the same item |
| `task-runner password` | creating/signing in the task-runner user to mint its API token |
| `gx10 ssh private key` | inventory SSH credential (user `victor` on gx10); optional `gx10 ssh passphrase` |
| `webhook hmac secret` | integration HMAC shared secret (key store `webhook-hmac`) |

Output fields (written by `provision.py` on first run, CONCEALED):

| Field | Used for |
|---|---|
| `mcp api token` | task-runner API token for the MCP adapter (`SEMAPHORE_API_TOKEN`) |
| `webhook url` | full webhook URL including the server-generated alias |

Environment overrides (all optional): `SEMAPHORE_URL` (required — the API
base), `SEMAPHORE_ADMIN_TOKEN` (skip the admin login), `SEMAPHORE_MCP_TOKEN`,
`SEMAPHORE_WEBHOOK_URL`, `SEMAPHORE_WEBHOOK_SECRET`.

Secret handling rules: values are read at run time, sent once to the encrypted
key store or the 1Password item, and never written to Git, disk, logs, or any
state file. The webhook URL contains the alias (a locator secret) and is only
ever stored in 1Password and printed masked. Key store secrets are written
only at creation; to rotate one, use the WebUI or
`PUT /api/project/<pid>/keys/<id>` with the new secret and
`"override_secret": true` (then keep the 1Password field in sync).

## Agreement points (integration with the platform agent)

1. **API base**: `https://semaphore.apps.fondevilla.io` (Service `semaphore`,
   platform namespace). Supplied via `SEMAPHORE_URL`; never hardcoded.
2. **Bootstrap admin**: the k8s Secret `semaphore-admin` username/password
   must equal the 1Password fields `admin username` / `admin password`. The
   bootstrap user needs global admin (to create the project, the task-runner
   user, and memberships).
3. **Web host for alias URLs**: the server builds webhook alias URLs from its
   configured web host (`GetPublicHost`). The platform must set the Semaphore
   web host to `https://semaphore.apps.fondevilla.io`, otherwise the alias URL
   is `http://localhost:3000/...` and the webhook is unreachable externally.
   `provision.py` warns when the returned URL is not absolute.
4. **UTC cron**: `SEMAPHORE_SCHEDULE_TIMEZONE` must remain `UTC` (the server
   default). `verify.py` asserts it through `GET /api/info` (`schedule_timezone`).
5. **Task execution environment**: whatever executor runs the tasks (local
   executor in the pod or a registered runner) must reach gx10
   (`10.1.1.230:22`) over SSH and provide `ansible` plus the
   `community.docker` collection (the playbook uses `community.docker.*`; the
   repo has no `requirements.yml`, so the galaxy step is a no-op and the
   collection must be present in the environment). The repo's
   `ansible/group_vars/all/secrets.yml` holds `community.general.onepassword`
   lookups for other services; Ansible resolves those lazily and `gx10.yml`
   never references them, so the executor needs neither 1Password access nor
   `community.general` for gx10 runs. The template's pinned `--limit=gx10`
   (with `allow_override_limit: false`) keeps every other host and its
   lookups out of reach.
6. **Global concurrency**: `SEMAPHORE_MAX_PARALLEL_TASKS` (default 9999) must
   stay >= 1; the project-level `1` is the binding constraint.
7. **Repository visibility**: the catalog assumes `vFondevilla/k8s-homelab`
   stays public (anonymous HTTPS clone). If it becomes private, replace the
   `github-public-anonymous` none-key with an SSH deploy key or
   login/password key and point `repository.credential` at it.

## Provisioning (reproducible, re-runnable)

```bash
export SEMAPHORE_URL=https://semaphore.apps.fondevilla.io
python3 ansible/semaphore/provision.py --plan   # GET-only drift inspection
python3 ansible/semaphore/provision.py          # converge to the catalog
```

- Idempotent: resources are created when missing, updated when drifted
  (project concurrency, repository, inventory, template, schedule,
  integration, membership), and left alone when equal. Keys are never
  overwritten. The generated alias and MCP token are reused when already
  stored in 1Password.
- `--plan` performs no API writes, no 1Password writes, and reads no
  provisioning secrets (admin auth still happens).
- `--no-op-write` skips writing generated values back to 1Password.
- The cron expression is validated by the server's native endpoint before the
  schedule is created or updated.
- Re-running after a full teardown (or on a fresh instance) rebuilds
  everything from the catalog alone; IDs differ, names do not.

## Schedule: live vs. example firing

- The **live** schedule is `gx10-check-daily` (catalog cron, active). Nothing
  in the verification path modifies or deletes it.
- Proving "a real scheduler firing" without waiting for the daily cron uses a
  **temporary example** schedule: `verify.py --checks schedule` creates a
  native one-shot (`type: run_at`) schedule named
  `gx10-check-verify-<epoch>` that fires ~90s later, waits for the task it
  creates to reach a terminal status, checks the commit SHA, and always
  deletes the temporary schedule afterwards (cleanup in `finally`; a failure
  to delete is reported as a warning with the schedule id).
- To prove the **cron expression itself** fires end-to-end (manual, optional):
  temporarily set the live schedule to every minute, wait for one firing, then
  restore:

  ```bash
  # find the schedule id, then (UI: Project -> Schedules) or:
  curl -sS -X PUT "$SEMAPHORE_URL/api/project/<pid>/schedules/<sid>" \
       -H "Authorization: Bearer $SEMAPHORE_ADMIN_TOKEN" \
       -H "Content-Type: application/json" \
       -d '{"id": <sid>, "project_id": <pid>, "template_id": <tid>,
            "cron_format": "* * * * *", "active": true}'
  # ...wait for one task from schedule gx10-check-daily, then restore:
  python3 ansible/semaphore/provision.py   # converges cron back to the catalog
  ```

  `provision.py` restores the catalog cron on its next run, so the temporary
  change cannot persist accidentally.

## MCP caller configuration

Install the pinned adapter once:

```bash
pip install semaphore-mcp==1.0.6
```

Point any MCP client at the launcher (fetches the task-runner token from
1Password at launch; the token never sits in the client config):

```json
{
  "mcpServers": {
    "semaphore": {
      "command": "/abs/path/to/k8s-homelab/ansible/semaphore/run-mcp.sh"
    }
  }
}
```

The launcher sets `SEMAPHORE_URL`, `SEMAPHORE_API_TOKEN` (from the 1Password
field `mcp api token`), and `MCP_TRANSPORT=stdio`, then execs
`semaphore-mcp --transport stdio`. Environment overrides:
`SEMAPHORE_OP_VAULT`, `SEMAPHORE_OP_ITEM`, `SEMAPHORE_OP_TOKEN_FIELD`,
`SEMAPHORE_URL`, `SEMAPHORE_MCP_COMMAND`.

Verified tool names at v1.0.6: `run_task` (launch), `get_task` (status),
`get_task_raw_output` (output). Auth: the static `SEMAPHORE_API_TOKEN` always
wins on stdio; the token belongs to the `task-runner` user, so the adapter
acts with the task-runner project identity (least privilege: run tasks + read
project, nothing else).

## End-to-end verification

Prerequisites: provisioned catalog, `op` signed in, `semaphore-mcp==1.0.6`
installed, network path to the API base, GitHub, and 1Password.

```bash
export SEMAPHORE_URL=https://semaphore.apps.fondevilla.io
python3 ansible/semaphore/verify.py                 # all checks
python3 ansible/semaphore/verify.py --checks info,shapes
python3 ansible/semaphore/verify.py --checks mcp --expect-sha <sha>
```

| Check | What it proves |
|---|---|
| `info` | server reports `schedule_timezone: UTC` (native UTC cron) and the expected version |
| `shapes` | every catalog object exists live with the catalog's fields: concurrency 1, template-owned `--check` + `--limit=gx10`, native cron, HMAC integration with key store secret, inventory SSH wiring, task-runner membership, webhook URL stored |
| `mcp` | the pinned adapter launches over stdio with the task-runner token, the MCP handshake and `tools/list` expose `run_task`/`get_task`/`get_task_raw_output`, a real task is launched through `run_task`, read to a terminal status through `get_task`, its raw output read, and its commit checked against the expected SHA |
| `schedule` | the live cron passes the server's native validation, and a real scheduler firing (temporary one-shot schedule, always cleaned up) produces a task that reaches `success` with the expected commit |
| `webhook` | a body signed with the fixed HMAC secret answers 204 **with** an `X-Semaphore-Task-ID` receipt; the launched task reaches `success` with the expected commit |
| `webhook-negative` | an invalid-signature POST answers 204 **without** a receipt (silently skipped, no task started) |

Expected repository SHA: by default `verify.py` resolves the current `main`
HEAD from the GitHub API and compares it with each task's `commit_hash`
(recorded by the server at task creation). Pass `--expect-sha <sha>` to pin a
SHA (useful offline or during a moving-branch window).

Each check prints `[PASS]`/`[FAIL]` with a detail line; the exit code is
non-zero when any check fails. Tasks run for real on gx10 in check mode;
concurrency 1 serializes them. Allow `--task-timeout` (default 900s) per task.

## Operational prerequisites

- Python 3.10+ with PyYAML (already an Ansible dependency) on the machine
  running the scripts; `op` CLI authenticated to vault `Lab`.
- `semaphore-mcp==1.0.6` installed for the MCP check and for client use.
- Semaphore UI v2.20.23 reachable at `SEMAPHORE_URL` with password login
  enabled for the bootstrap admin.
- The executor environment can SSH to gx10 as `victor` with the key stored in
  `gx10 ssh private key` (authorized on the host), and has the
  `community.docker` collection.
- Offline tests (no network/1Password/live server):

  ```bash
  python3 -m pytest ansible/semaphore/tests/ -v
  # or: python3 -m unittest discover -s ansible/semaphore/tests -v
  ```

## Security notes

- The webhook secret is a fixed shared secret in the encrypted key store; the
  signature is hex HMAC-SHA256 of the raw body in `X-Homelab-Signature`.
  Invalid signatures get no oracle (204, no receipt, no task).
- The alias in the webhook URL is a locator secret: it is stored only in
  1Password (`webhook url`) and printed masked. Rotate by deleting the alias
  (`DELETE /api/project/<pid>/integrations/<iid>/aliases/<aid>`) and re-running
  `provision.py`.
- The MCP token is a per-user API token of the least-privileged `task-runner`
  user; tokens cannot be listed in full afterwards (the API truncates ids), so
  the mint response is the only capture point and it goes straight to
  1Password.
- Check mode is structurally enforced: template arguments own `--check`, task
  argument overrides are off, and the per-task dry-run/diff toggles are hidden.

## Troubleshooting

- **401 on every call**: wrong/revoked token or expired admin session; check
  `SEMAPHORE_ADMIN_TOKEN` or the 1Password admin fields.
- **403 creating the project**: the bootstrap user lacks global admin.
- **Webhook 204 but no receipt**: signature mismatch (header name, hex, raw
  body bytes) or the integration targets another template; re-run
  `verify.py --checks shapes`.
- **Webhook URL is `http://localhost:3000/...`**: the platform has not set the
  Semaphore web host (agreement point 3).
- **MCP check fails to launch**: `pip install semaphore-mcp==1.0.6`; the
  launcher prints the 1Password field state when the token field is empty.
- **Task stuck `waiting`**: another task is active (concurrency 1) — wait or
  stop it; the pool queues by design.
- **Task fails at SSH**: verify the `gx10-ssh` key matches the key authorized
  for `victor@gx10` and that the executor environment can reach 10.1.1.230.
