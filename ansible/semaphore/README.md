# Run the GX10 Ansible check

For Gufo on llm01, use the [llm01 Semaphore project](#run-llm01-from-semaphore).

The `homelab-ansible` Semaphore project exposes `gx10-check` through MCP, a UTC cron schedule and a signed webhook. All three launch `ansible/gx10.yml` from `main`, using the repository inventory, the GX10 host limit and a fixed `--check` argument. A single global runner executes one job at a time. Semaphore records each task's ID, Git commit, output and final status. [Platform deployment and topology](../../k8s/apps/workloads/semaphore/README.md)

## Sign in and run a check

Open Semaphore from the management network. For administrator access, sign in as `semaphore-admin`. Copy the **password** field from **1Password → Lab → semaphore-admin**, or read it with the 1Password CLI. [Open Semaphore](https://semaphore.apps.fondevilla.io)

```sh
op read 'op://Lab/semaphore-admin/password'
```

The project's Task Runner role is sufficient to launch a check.

1. Select the `homelab-ansible` project and open **Task Templates**.
2. Select the play button beside `gx10-check`, then **Run** in the **New Task** dialog.
3. Open the new task in **Dashboard → History**. Check the Git commit in the task details and the `gx10` row under `PLAY RECAP` in the log. [Project history](https://semaphore.apps.fondevilla.io/project/1/history)

A successful check reports at least one `ok` task for `gx10`, with `unreachable=0` and `failed=0`. The `changed` count shows how many tasks would change GX10 if the playbook were applied.

## Provision the catalog

Run these commands from the repository root on a machine that can reach the private Semaphore ingress. Use Python 3.10 or later, Git, and a signed-in 1Password CLI. The provisioner needs write access to the caller credential items in `Lab` and read access to the existing GX10 SSH identity. First run the platform credential bootstrap and deploy Semaphore through Argo CD. [Platform setup](../../k8s/apps/workloads/semaphore/README.md)

```sh
python3 -m venv ~/.local/share/semaphore-client
. ~/.local/share/semaphore-client/bin/activate
python -m pip install -r ansible/semaphore/requirements.txt
export SEMAPHORE_URL=https://semaphore.apps.fondevilla.io
python ansible/semaphore/provision.py --plan
python ansible/semaphore/provision.py
```

The plan shows drift. Applying the catalog makes the registered runner active and default, resolves resources by name, and enables the schedule after creating the template and caller credentials. Reruns preserve existing credential values and reuse a valid MCP token. [Catalog](catalog.yml)

| Credential | Used by |
| --- | --- |
| `semaphore-admin/username`, `semaphore-admin/password` | Server bootstrap and catalog administration |
| Existing GX10 private key from the repository's inventory instructions | Semaphore's encrypted inventory key for SSH as `victor` |
| `semaphore-task-runner/password` | Provisioner, to mint tokens as the dedicated non-admin user |
| `semaphore-mcp/token` | Local stdio adapter, scoped to the project's Task Runner identity |
| `semaphore-webhook/hmac-secret`, `semaphore-webhook/url` | Webhook sender |

The catalog names the full 1Password references. The bootstrap creates the password and HMAC inputs. The provisioner stores the server-generated webhook URL and MCP token after creation. Existing SSH and HMAC keys in Semaphore are write-only. For rotation, update the corresponding key in Semaphore and the source credential in 1Password. [GX10 credential](../gx10.md)

## MCP

Point the client's stdio configuration at the launcher in this checkout. Set `SEMAPHORE_MCP_COMMAND` to the installed adapter executable when the client has a different PATH. The launcher reads the token from 1Password each time it starts. [Published adapter](https://github.com/cloin/semaphore-mcp/tree/v1.0.6)

```json
{
  "mcpServers": {
    "semaphore": {
      "command": "/absolute/path/to/k8s-homelab/ansible/semaphore/run-mcp.sh",
      "env": {
        "SEMAPHORE_MCP_COMMAND": "/absolute/path/to/semaphore-client/bin/semaphore-mcp"
      }
    }
  }
}
```

To launch `gx10-check` from an MCP client, call `run_task` with the current production IDs.

```json
{"project_id": 1, "template_id": 1}
```

Open `web_urls.task_detail` from the response to follow the run in a browser. In MCP, pass the same `project_id` and the value of `task.id` as `task_id` to `get_task` for status or `get_task_raw_output` for the Ansible log. After a rebuild, use `list_projects` and `list_templates(project_id)` to look up the IDs by name.

The built-in Task Runner role can launch every template in its project. For another trusted client, mint a separate token as the same project user and point `SEMAPHORE_MCP_TOKEN_REF` at that client's 1Password field. [Project roles](https://semaphoreui.com/docs/user-guide/team)

## Daily schedule

In the project's **Schedule** view, `gx10-check-daily` runs the same template at **03:17 UTC every day** (`17 3 * * *`). To change the time, edit `schedule.cron_format` in the catalog. To pause the daily run, set `schedule.active` to `false`. Review the catalog plan and rerun the provisioner to apply either change. [Catalog](catalog.yml) · [Provision the catalog](#provision-the-catalog)

## Webhook

The sender must be able to reach the private ingress. Sign the exact request bytes with HMAC-SHA256 and put the lowercase hex digest in `X-Homelab-Signature`. A successful POST returns HTTP 204 and `X-Semaphore-Task-ID`. A rejected signature also returns 204, so use the task ID as the receipt. [Semaphore webhook implementation](https://github.com/semaphoreui/semaphore/blob/v2.20.23/api/integration.go)

```mermaid
sequenceDiagram
    participant Caller as Webhook sender
    participant UI as Semaphore
    participant Runner as Management runner
    participant GX10
    Caller->>UI: POST signed body to template alias
    UI-->>Caller: 204 and X-Semaphore-Task-ID
    Runner->>UI: Poll for work
    UI-->>Runner: GX10 check template and inventory
    Runner->>GX10: Run Ansible over SSH in check mode
    Runner->>UI: Record commit, status and output
```

This example launches one check and prints its task ID.

```python
import hashlib
import hmac
import subprocess
import urllib.request

def credential(field):
    return subprocess.check_output(["op", "read", f"op://Lab/semaphore-webhook/{field}"]).rstrip(b"\r\n")

body = b'{"event":"gx10-check"}'
signature = hmac.new(credential("hmac-secret"), body, hashlib.sha256).hexdigest()
request = urllib.request.Request(
    credential("url").decode(), data=body,
    headers={"Content-Type": "application/json", "X-Homelab-Signature": signature},
)
with urllib.request.urlopen(request, timeout=30) as response:
    task_id = response.headers.get("X-Semaphore-Task-ID")
    if not task_id:
        raise SystemExit("Webhook returned without a task receipt")
    print(task_id)
```

## Verification

To inspect the server and catalog, run the read-only checks from the repository root.

```sh
python ansible/semaphore/verify.py --checks info,shapes
```

If a task stays in `waiting`, check project history for another running task. If the runner is idle, confirm that `management-global` is online, active and marked default. [Runner readiness](../../k8s/apps/workloads/semaphore/README.md#deploy-and-check-readiness)

For an end-to-end check, run the full verifier. It launches three GX10 checks using the client's stdio launcher, a temporary native schedule and the signed webhook. Each run must report a successful Ansible recap and record the expected Git SHA. The verifier also checks that an invalid signature creates zero tasks and removes its temporary schedule.

```sh
python ansible/semaphore/verify.py
```

Use `--checks mcp` for a single MCP launch and `--expect-sha <commit>` to verify a particular revision. Run the offline suite with `python -m unittest discover -s ansible/semaphore/tests`.

## Run llm01 from Semaphore

The `homelab-llm01` project provides two manually launched templates. Both
run `ansible/llm01.yml` from `main` with the `llm01` host limit.

- `llm01-check` runs with `--check --diff` to preview host and Gufo configuration.
- `llm01-apply` stages the pinned Gufo image and selected model on llm01.
  The default Qwen3.8 Flash-Next download is 112.6 GB. Ansible waits for
  Gufo to go idle before restarting it. Loading the model interrupts service.
  [llm01 runbook](../llm01.md)

After Argo CD syncs the Semaphore runner's SSH host key and network policy
from `main`, provision the project with the Semaphore administrator
credential. The catalog uses the existing 1Password SSH identity verified
for `victor` on llm01.

```bash
export SEMAPHORE_URL=https://semaphore.apps.fondevilla.io
python3 ansible/semaphore/provision.py --catalog ansible/semaphore/catalog-llm01.yml --plan
python3 ansible/semaphore/provision.py --catalog ansible/semaphore/catalog-llm01.yml
```

In Semaphore, open **homelab-llm01**, run **llm01-check**, and review the
`llm01` play recap and Git commit in task history. Run **llm01-apply** when
ready for the cutover. The separate project limits apply access to Semaphore
administrators and any users they explicitly add to the project.
