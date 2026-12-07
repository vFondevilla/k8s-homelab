# Run the GX10 Ansible check

The `homelab-ansible` Semaphore project exposes `gx10-check` through MCP, a UTC cron schedule and a signed webhook. All three launch `ansible/gx10.yml` from `main`, using the repository inventory, the GX10 host limit and a fixed `--check` argument. A single global runner executes one job at a time. Semaphore records each task's ID, Git commit, output and final status. [Platform deployment and topology](../../k8s/apps/workloads/semaphore/README.md)

## Provision the catalog

Run these commands from the repository root on a machine that can reach the private Semaphore ingress. Use Python 3.10 or later, Git, and a signed-in 1Password CLI. The provisioner needs write access to the caller credential items in `Lab` and read access to the existing GX10 SSH identity. First run the platform credential bootstrap and deploy Semaphore through Argo CD. [Platform setup](../../k8s/apps/workloads/semaphore/README.md)

```sh
python3 -m venv ~/.local/share/semaphore-client
. ~/.local/share/semaphore-client/bin/activate
python -m pip install -r ansible/semaphore/requirements.txt
export SEMAPHORE_URL=https://semaphore.apps.fondevilla.io
python ansible/semaphore/provision.py --plan
python ansible/semaphore/provision.py
python ansible/semaphore/verify.py
```

The plan shows drift. Applying the catalog makes the registered runner active and default, resolves resources by name, and enables the schedule after creating the template and caller credentials. Reruns preserve existing credential values and reuse a valid MCP token. The production interval in the catalog is **daily at 03:17 UTC**. To change it, edit `schedule.cron_format` or `schedule.active` and rerun the provisioner. [Catalog](catalog.yml)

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

Use `list_projects` and `list_templates` to resolve the project and template IDs. Call `run_task(project_id, template_id)` and pass the returned task ID to `get_task` or `get_task_raw_output`. The built-in Task Runner role can launch every template in its project. For another trusted client, mint a separate token as the same project user and point `SEMAPHORE_MCP_TOKEN_REF` at that client's 1Password field. [Project roles](https://semaphoreui.com/docs/user-guide/team)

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

`verify.py` checks the catalog wiring before launching a job. It uses the client's actual stdio launcher, a temporary native cron schedule and the signed integration. Each run must reach GX10, report a successful Ansible recap, and record the expected Git SHA. A final request checks that an invalid signature creates zero webhook tasks. The temporary schedule is removed after verification.

```sh
python ansible/semaphore/verify.py --checks info,shapes
python ansible/semaphore/verify.py --checks mcp --expect-sha "$(git rev-parse origin/main)"
python -m unittest discover -s ansible/semaphore/tests
```
