#!/usr/bin/env python3
"""End-to-end verification of the Semaphore UI CE automation (caller half).

Verifies the catalog provisioned by provision.py against a live Semaphore UI
instance, using the published cloin/semaphore-mcp v1.0.6 adapter over local
stdio and the native webhook (integration) endpoint. Verified against
Semaphore UI v2.20.23 behavior:

- info:      GET /api/info reports the schedule timezone (cron is UTC-native)
             and the server version the catalog targets.
- shapes:    every catalog object exists live with the catalog's fields
             (project concurrency 1, template-owned --check and --limit=gx10,
             native cron schedule, HMAC integration, key store wiring,
             task-runner membership, webhook URL in 1Password).
- mcp:       launches the pinned adapter over stdio with the task-runner API
             token, performs the MCP handshake, lists tools (run_task,
             get_task, get_task_raw_output), launches a real task through
             run_task, reads it to a terminal status through get_task, reads
             its raw output, and checks the task's commit against the
             expected repository SHA.
- schedule:  validates the live cron through the native validate endpoint,
             then proves a real scheduler firing with a temporary one-shot
             (run_at) schedule that is always deleted afterwards. The live
             cron schedule is never modified.
- webhook:   POSTs a body signed with the fixed HMAC-SHA256 secret and expects
             HTTP 204 plus the X-Semaphore-Task-ID receipt, then reads the
             launched task to a terminal status and checks its commit SHA.
- webhook-negative:
             POSTs with an invalid signature; the receiver must answer 204
             without an X-Semaphore-Task-ID receipt (invalid signatures are
             silently skipped, so the receipt is the only oracle).

Secrets (webhook URL, HMAC secret, MCP token) are read from 1Password or the
environment and never printed. Environment overrides:

  SEMAPHORE_URL             required, the API base
  SEMAPHORE_ADMIN_TOKEN     optional, skip the admin login
  SEMAPHORE_MCP_TOKEN       optional, override the task-runner API token
  SEMAPHORE_WEBHOOK_URL     optional, override the stored webhook URL
  SEMAPHORE_WEBHOOK_SECRET  optional, override the stored HMAC secret
"""

import argparse
import datetime as dt
import hmac
import hashlib
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import provision  # noqa: E402  (same directory; reuse Api, catalog, 1Password helpers)

# Terminal task statuses (pkg/task_logger: IsFinished).
TERMINAL_STATUSES = ("success", "error", "stopped")

# MCP protocol version negotiated by the pinned adapter (mcp>=1.9.3,<2).
MCP_PROTOCOL_VERSION = "2024-11-05"

GITHUB_COMMIT_API = "https://api.github.com/repos/vFondevilla/k8s-homelab/commits/main"


class VerifyError(RuntimeError):
    """A verification check failed. Messages never carry secrets."""


# --- HMAC webhook signing (api/integration.go isValidHmacPayload) -------------


def hmac_signature(secret, body):
    """Lowercase hex HMAC-SHA256 of the raw body, no prefix (empty prefix)."""
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# --- MCP stdio client ----------------------------------------------------------


class StdioMcp:
    """Minimal MCP client speaking newline-delimited JSON-RPC 2.0 over stdio."""

    def __init__(self, command, env, stderr_path, timeout=60):
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_path,
            env=env,
            text=True,
            bufsize=1,
        )
        self.timeout = timeout
        self._next_id = 0

    def _send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def _await(self, request_id, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.proc.stdout], [], [],
                                        min(1.0, max(0.05, deadline - time.monotonic())))
            if not ready:
                if self.proc.poll() is not None:
                    raise VerifyError("the MCP adapter exited unexpectedly; see the captured stderr")
                continue
            line = self.proc.stdout.readline()
            if not line:
                raise VerifyError("the MCP adapter closed stdout; see the captured stderr")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue  # ignore non-JSON noise on stdout
            if message.get("id") == request_id:
                if "error" in message:
                    raise VerifyError(f"MCP error: {message['error']}")
                return message.get("result")
        raise VerifyError(f"MCP request {request_id} timed out")

    def request(self, method, params, timeout=None):
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return self._await(request_id, timeout or self.timeout)

    def notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def call_tool(self, name, arguments, timeout=None):
        """Call a tool and return (text, parsed_json_or_None)."""
        result = self.request("tools/call", {"name": name, "arguments": arguments},
                              timeout=timeout)
        if result.get("isError"):
            raise VerifyError(f"MCP tool {name} reported an error: {result}")
        content = result.get("content") or []
        text = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
        try:
            return text, json.loads(text)
        except ValueError:
            return text, None

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# --- shared helpers -------------------------------------------------------------


def tail(text, lines=15):
    if not text:
        return "<empty>"
    return "\n".join(text.splitlines()[-lines:])


def wait_for_task(api, project_id, task_id, timeout):
    """Poll a task to a terminal status; returns the task dict."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = api.get(f"/project/{project_id}/tasks/{task_id}")
        if last.get("status") in TERMINAL_STATUSES:
            return last
        time.sleep(5)
    raise VerifyError(f"task {task_id} did not reach a terminal status within {timeout}s "
                      f"(last status: {(last or {}).get('status')})")


def expected_commit_sha(opts):
    if opts.expect_sha:
        return opts.expect_sha.lower()
    request = urllib.request.Request(
        GITHUB_COMMIT_API, headers={"Accept": "application/vnd.github+json",
                                    "User-Agent": "k8s-homelab-verify"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)["sha"].lower()
    except Exception as exc:  # noqa: BLE001
        raise VerifyError(f"cannot resolve the expected main SHA from GitHub: {exc}; "
                          "pass --expect-sha to verify against a pinned SHA") from None


def check_commit(task, sha):
    actual = (task.get("commit_hash") or "").lower()
    if not actual:
        raise VerifyError(f"task {task.get('id')} has no commit_hash; the repository "
                          "checkout did not record one")
    if actual != sha:
        raise VerifyError(f"task {task.get('id')} ran commit {actual}, expected {sha}")


# --- the verifier ----------------------------------------------------------------


class Verifier:
    def __init__(self, catalog, api, fields, opts, expected_sha):
        self.catalog = catalog
        self.api = api
        self.fields = fields          # 1Password/env-resolved values, never printed
        self.opts = opts
        self.expected_sha = expected_sha
        self.results = []

    # -- resolution

    def resolve_project(self):
        name = self.catalog["project"]["name"]
        for project in self.api.get("/projects") or []:
            if project.get("name") == name:
                return project
        raise VerifyError(f"project {name!r} not found; run provision.py first")

    def resolve_template(self, project_id):
        name = self.catalog["template"]["name"]
        for template in self.api.get(f"/project/{project_id}/templates") or []:
            if template.get("name") == name:
                return template
        raise VerifyError(f"template {name!r} not found; run provision.py first")

    # -- reporting

    def record(self, name, ok, detail=""):
        self.results.append((name, ok))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    def run_check(self, name, fn):
        try:
            detail = fn()
            self.record(name, True, detail or "")
        except VerifyError as exc:
            self.record(name, False, str(exc))
        except Exception as exc:  # noqa: BLE001 - report, never crash the run
            self.record(name, False, f"unexpected error: {exc}")

    # -- checks

    def check_info(self):
        info = self.api.get("/info")
        expected_tz = self.catalog["semaphore"].get("schedule_timezone", "UTC")
        actual_tz = info.get("schedule_timezone") or "UTC"
        if actual_tz != expected_tz:
            raise VerifyError(f"server schedule timezone is {actual_tz!r}, the catalog "
                              f"requires {expected_tz!r} (SEMAPHORE_SCHEDULE_TIMEZONE)")
        version = info.get("version", "?")
        expected = str(self.catalog["semaphore"].get("expected_version", ""))
        note = "" if version == expected else f" (catalog targets {expected})"
        return f"version {version}{note}, schedule timezone {actual_tz}"

    def check_shapes(self):
        catalog = self.catalog
        project = self.resolve_project()
        project_id = project["id"]
        if project.get("max_parallel_tasks") != catalog["project"]["max_parallel_tasks"]:
            raise VerifyError(f"project concurrency is {project.get('max_parallel_tasks')}, "
                              f"catalog requires {catalog['project']['max_parallel_tasks']}")

        keys = {k.get("name"): k for k in self.api.get(f"/project/{project_id}/keys") or []}
        for spec in catalog["keys"]:
            key = keys.get(spec["name"])
            if key is None:
                raise VerifyError(f"key {spec['name']!r} missing")
            if key.get("type") != spec["type"]:
                raise VerifyError(f"key {spec['name']!r} type is {key.get('type')!r}, "
                                  f"catalog requires {spec['type']!r}")

        repository = next((r for r in self.api.get(f"/project/{project_id}/repositories") or []
                           if r.get("name") == catalog["repository"]["name"]), None)
        if repository is None:
            raise VerifyError("repository missing")
        if repository.get("git_url") != catalog["repository"]["git_url"] or \
                repository.get("git_branch") != catalog["repository"]["git_branch"]:
            raise VerifyError("repository URL or branch drifted from the catalog")

        inventory = next((i for i in self.api.get(f"/project/{project_id}/inventory") or []
                          if i.get("name") == catalog["inventory"]["name"]), None)
        if inventory is None:
            raise VerifyError("inventory missing")
        if inventory.get("type") != catalog["inventory"]["type"] or \
                inventory.get("inventory") != catalog["inventory"]["path"]:
            raise VerifyError("inventory type or path drifted from the catalog")
        if not inventory.get("ssh_key_id"):
            raise VerifyError("inventory has no SSH key attached (key store wiring)")

        template = self.resolve_template(project_id)
        if template.get("playbook") != catalog["template"]["playbook"]:
            raise VerifyError("template playbook drifted from the catalog")
        try:
            arguments = json.loads(template.get("arguments") or "null")
        except ValueError:
            arguments = None
        if arguments != catalog["template"]["arguments"]:
            raise VerifyError(f"template arguments are {template.get('arguments')!r}, "
                              f"catalog requires {catalog['template']['arguments']!r} (JSON)")
        task_params = template.get("task_params") or {}
        if task_params.get("limit") != catalog["template"]["task_params"]["limit"]:
            raise VerifyError("template limit drifted from the catalog (GX10 only)")
        for flag in ("hide_dry_run", "hide_diff"):
            if not task_params.get(flag):
                raise VerifyError(f"template task_params.{flag} must be true (template-owned --check)")
        if template.get("allow_override_args_in_task"):
            raise VerifyError("template must not allow task argument overrides")

        schedule = next((s for s in self.api.get(f"/project/{project_id}/schedules") or []
                         if s.get("name") == catalog["schedule"]["name"]), None)
        if schedule is None:
            raise VerifyError("schedule missing")
        if schedule.get("cron_format") != catalog["schedule"]["cron_format"] or \
                not schedule.get("active"):
            raise VerifyError("schedule cron or active state drifted from the catalog")

        integration = next((i for i in self.api.get(f"/project/{project_id}/integrations") or []
                            if i.get("name") == catalog["integration"]["name"]), None)
        if integration is None:
            raise VerifyError("integration (webhook) missing")
        if integration.get("auth_method") != catalog["integration"]["auth_method"] or \
                integration.get("auth_header") != catalog["integration"]["auth_header"]:
            raise VerifyError("integration auth drifted from the catalog")
        if integration.get("template_id") != template["id"]:
            raise VerifyError("integration does not target the catalog template")
        if not integration.get("auth_secret_id"):
            raise VerifyError("integration has no key store secret (auth_secret_id)")

        members = self.api.get(f"/project/{project_id}/users") or []
        member = next((m for m in members
                       if m.get("username") == catalog["identity"]["username"]), None)
        if member is None or catalog["identity"].get("project_role", "task_runner") \
                not in (member.get("roles") or []):
            raise VerifyError("task-runner user is not a member with the catalog role")

        if not self.fields.get("webhook_url") and not self.opts.webhook_url:
            raise VerifyError("webhook URL is not stored in 1Password and not provided via "
                              "SEMAPHORE_WEBHOOK_URL; run provision.py")
        return (f"project {project['id']}, template {template['id']}, "
                f"schedule {schedule['id']}, integration {integration['id']}")

    def mcp_env(self):
        token = self.opts.mcp_token or self.fields.get("mcp_api_token")
        if not token:
            raise VerifyError("no task-runner MCP token: run provision.py or set "
                              "SEMAPHORE_MCP_TOKEN")
        base_url = os.environ.get(
            self.catalog["semaphore"].get("url_env", "SEMAPHORE_URL"), "")
        env = dict(os.environ)
        env["SEMAPHORE_URL"] = base_url
        env["SEMAPHORE_API_TOKEN"] = token
        env["MCP_TRANSPORT"] = self.catalog["mcp"].get("transport", "stdio")
        return env

    def check_mcp(self):
        catalog = self.catalog
        command = self.opts.mcp_command or catalog["mcp"].get("command", "semaphore-mcp")
        if not shutil.which(command.split()[0]):
            raise VerifyError(f"{command!r} not found; install the pinned adapter: "
                              f"pip install {catalog['mcp']['package']}=={catalog['mcp']['version']}")
        project = self.resolve_project()
        template = self.resolve_template(project["id"])
        env = self.mcp_env()

        stderr_file = tempfile.NamedTemporaryFile("r+", prefix="semaphore-mcp-verify-",
                                                  suffix=".log", delete=False)
        client = StdioMcp(command.split(), env, stderr_file)
        try:
            client.request("initialize", {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "k8s-homelab-verify", "version": "1.0.0"},
            }, timeout=30)
            client.notify("notifications/initialized")

            tools = client.request("tools/list", {}, timeout=30).get("tools") or []
            names = {tool.get("name") for tool in tools}
            required = set(catalog["mcp"]["tools"].values())
            missing = required - names
            if missing:
                raise VerifyError(f"adapter v{catalog['mcp']['version']} is missing tools "
                                  f"{sorted(missing)}; expected {sorted(required)}")

            _, launched = client.call_tool(catalog["mcp"]["tools"]["launch"], {
                "template_id": template["id"],
                "project_id": project["id"],
                "message": "verify: MCP launch",
            }, timeout=60)
            task_id = (launched or {}).get("task", {}).get("id")
            if not task_id:
                raise VerifyError(f"run_task did not return a task id: {launched}")

            task = None
            deadline = time.monotonic() + self.opts.task_timeout
            while time.monotonic() < deadline:
                _, task = client.call_tool(catalog["mcp"]["tools"]["status"], {
                    "project_id": project["id"],
                    "task_id": task_id,
                }, timeout=30)
                if (task or {}).get("status") in TERMINAL_STATUSES:
                    break
                time.sleep(5)
            if not task or task.get("status") not in TERMINAL_STATUSES:
                raise VerifyError(f"MCP-launched task {task_id} did not reach a terminal "
                                  f"status within {self.opts.task_timeout}s")
            check_commit(task, self.expected_sha)
            if task.get("status") != "success":
                _, raw = client.call_tool(catalog["mcp"]["tools"]["raw_output"], {
                    "project_id": project["id"],
                    "task_id": task_id,
                }, timeout=60)
                raise VerifyError(f"MCP-launched task {task_id} finished with status "
                                  f"{task.get('status')!r}; output tail:\n{tail(raw)}")

            # Prove the raw-output read path with a real call.
            client.call_tool(catalog["mcp"]["tools"]["raw_output"], {
                "project_id": project["id"],
                "task_id": task_id,
            }, timeout=60)
            return f"task {task_id} success via run_task/get_task/get_task_raw_output, " \
                   f"commit {self.expected_sha[:12]}"
        except Exception as exc:  # noqa: BLE001 - attach adapter stderr for diagnosis
            stderr_file.seek(0)
            err_tail = stderr_file.read().strip()
            detail = str(exc) + (f"\nadapter stderr tail:\n{tail(err_tail)}"
                                 if err_tail else "")
            raise VerifyError(detail) from None
        finally:
            client.close()
            stderr_file.close()
            try:
                os.unlink(stderr_file.name)
            except OSError:
                pass

    def check_schedule(self):
        catalog = self.catalog
        project = self.resolve_project()
        project_id = project["id"]
        template = self.resolve_template(project_id)

        # Native cron validation of the live expression.
        self.api.post(f"/project/{project_id}/schedules/validate",
                      {"cron_format": catalog["schedule"]["cron_format"]}, ok=(200,))

        # A real scheduler firing, proven with a temporary one-shot schedule so
        # the live cron schedule is never touched. run_at is native (v2.20.23
        # ScheduleTypeRunAt) and the pool arms it on creation.
        run_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=self.opts.schedule_delay)
        name = f"{catalog['template']['name']}-verify-{int(time.time())}"
        schedule = self.api.post(f"/project/{project_id}/schedules", {
            "name": name,
            "project_id": project_id,
            "template_id": template["id"],
            "type": "run_at",
            "run_at": run_at.isoformat().replace("+00:00", "Z"),
            "active": True,
        })
        schedule_id = schedule["id"]
        try:
            task = self.wait_for_scheduled_task(project_id, schedule_id,
                                                self.opts.task_timeout + self.opts.schedule_delay + 60)
            check_commit(task, self.expected_sha)
            if task.get("status") != "success":
                raw = self.api.get(f"/project/{project_id}/tasks/{task['id']}/raw_output")
                raise VerifyError(f"scheduler-fired task {task['id']} finished with status "
                                  f"{task.get('status')!r}; output tail:\n{tail(raw)}")
            return f"schedule {schedule_id} fired task {task['id']} to {task.get('status')}, " \
                   f"commit {self.expected_sha[:12]}"
        finally:
            try:
                self.api.request("DELETE", f"/project/{project_id}/schedules/{schedule_id}",
                                 ok=(200, 204))
            except provision.ApiError as exc:
                print(f"WARNING: temporary schedule {schedule_id} could not be deleted: {exc}",
                      file=sys.stderr)

    def wait_for_scheduled_task(self, project_id, schedule_id, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for task in self.api.get(f"/project/{project_id}/tasks/last") or []:
                if task.get("schedule_id") == schedule_id:
                    return wait_for_task(self.api, project_id, task["id"], timeout)
            time.sleep(5)
        raise VerifyError(f"no task was created by schedule {schedule_id} within {timeout}s")

    def webhook_request(self, url, secret, invalid=False):
        body = json.dumps({"source": "k8s-homelab-verify"}).encode()
        signature = hmac_signature(secret + ("-invalid" if invalid else ""), body)
        header = self.catalog["integration"]["auth_header"]
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json", header: signature})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                # Keep the message headers: Go canonicalizes receipt header
                # names on the wire (X-Semaphore-Task-Id), so lookups must be
                # case-insensitive.
                return response.status, response.headers
        except urllib.error.HTTPError as exc:
            raise VerifyError(f"webhook POST answered HTTP {exc.code}; the endpoint must "
                              "answer 204 for both valid and invalid signatures") from None

    def check_webhook(self):
        url = self.opts.webhook_url or self.fields.get("webhook_url")
        secret = self.opts.webhook_secret or self.fields.get("webhook_hmac_secret")
        if not url or not secret:
            raise VerifyError("webhook URL or HMAC secret unavailable; run provision.py or "
                              "set SEMAPHORE_WEBHOOK_URL / SEMAPHORE_WEBHOOK_SECRET")
        status, headers = self.webhook_request(url, secret)
        if status != 204:
            raise VerifyError(f"webhook POST answered HTTP {status}, expected 204")
        task_id = headers.get("X-Semaphore-Task-ID")
        if not task_id:
            raise VerifyError("webhook POST answered 204 without an X-Semaphore-Task-ID "
                              "receipt; the integration did not start a task")
        project = self.resolve_project()
        task = wait_for_task(self.api, project["id"], int(task_id), self.opts.task_timeout)
        check_commit(task, self.expected_sha)
        if task.get("status") != "success":
            raw = self.api.get(f"/project/{project['id']}/tasks/{task_id}/raw_output")
            raise VerifyError(f"webhook-launched task {task_id} finished with status "
                              f"{task.get('status')!r}; output tail:\n{tail(raw)}")
        return f"task {task_id} launched with a valid signature, receipt honored, " \
               f"commit {self.expected_sha[:12]}"

    def check_webhook_negative(self):
        url = self.opts.webhook_url or self.fields.get("webhook_url")
        secret = self.opts.webhook_secret or self.fields.get("webhook_hmac_secret")
        if not url or not secret:
            raise VerifyError("webhook URL or HMAC secret unavailable; run provision.py or "
                              "set SEMAPHORE_WEBHOOK_URL / SEMAPHORE_WEBHOOK_SECRET")
        project = self.resolve_project()
        before = max((t.get("id", 0) for t in self.api.get(f"/project/{project['id']}/tasks/last")
                      or []), default=0)
        status, headers = self.webhook_request(url, secret, invalid=True)
        if status != 204:
            raise VerifyError(f"invalid-signature POST answered HTTP {status}, expected 204")
        if headers.get("X-Semaphore-Task-ID"):
            raise VerifyError("invalid signature was accepted: the response carried an "
                              "X-Semaphore-Task-ID receipt")
        after = max((t.get("id", 0) for t in self.api.get(f"/project/{project['id']}/tasks/last")
                     or []), default=0)
        detail = "no task started (no receipt)"
        if after > before:
            detail = (f"no receipt, but task ids advanced ({before} -> {after}); confirm the "
                      "new task is unrelated (it has no integration_id)")
        return f"invalid signature rejected silently, {detail}"


# --- entry point ------------------------------------------------------------------


def read_op_fields(catalog, needed):
    """Resolve needed catalog field names (input or output) to 1Password values."""
    opcfg = catalog["onepassword"]
    labels = {}
    for group in ("inputs", "outputs"):
        for key, label in opcfg.get(group, {}).items():
            labels[key] = label
    item = provision.find_item(opcfg["vault"], opcfg["item"])
    fields = {}
    for key in needed:
        label = labels.get(key)
        if not label:
            raise VerifyError(f"catalog references unknown 1Password field {key!r}")
        fields[key] = provision.item_field(item, label)
    return fields


def resolve_admin_api(catalog, base_url):
    opcfg = catalog["onepassword"]
    token = os.environ.get("SEMAPHORE_ADMIN_TOKEN")
    if token:
        return provision.Api(base_url, token=token)
    item = provision.find_item(opcfg["vault"], opcfg["item"])
    if item is None:
        raise VerifyError(f"1Password item {opcfg['item']!r} not found in vault {opcfg['vault']!r}")
    api = provision.Api(base_url, cookie_jar=CookieJar())
    api.post("/auth/login", {
        "auth": provision.item_field(item, opcfg["inputs"]["admin_username"]),
        "password": provision.item_field(item, opcfg["inputs"]["admin_password"]),
        "method": "password",
    })
    return api


CHECKS = ("info", "shapes", "mcp", "schedule", "webhook", "webhook-negative")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", help="path to catalog.yml (default: alongside this script)")
    parser.add_argument("--checks", default=",".join(CHECKS),
                        help=f"comma-separated subset of: {','.join(CHECKS)}")
    parser.add_argument("--expect-sha", help="expected repository SHA (default: live main HEAD)")
    parser.add_argument("--task-timeout", type=int, default=900,
                        help="seconds to wait for a task to reach a terminal status")
    parser.add_argument("--schedule-delay", type=int, default=90,
                        help="seconds before the temporary run_at schedule fires")
    parser.add_argument("--mcp-command", help="override the MCP adapter command")
    parser.add_argument("--mcp-token", help="override the task-runner API token")
    parser.add_argument("--webhook-url", help="override the stored webhook URL")
    parser.add_argument("--webhook-secret", help="override the stored HMAC secret")
    opts = parser.parse_args(argv)

    selected = [c.strip() for c in opts.checks.split(",") if c.strip()]
    unknown = [c for c in selected if c not in CHECKS]
    if unknown:
        parser.error(f"unknown checks: {unknown}")

    try:
        catalog = provision.load_catalog(
            Path(opts.catalog) if opts.catalog else provision.CATALOG_PATH)
        base_url = os.environ.get(catalog["semaphore"].get("url_env", "SEMAPHORE_URL"), "")
        if not base_url:
            raise VerifyError("SEMAPHORE_URL must be set to the Semaphore API base, e.g. "
                              "https://semaphore.apps.fondevilla.io")

        needed = ("webhook_hmac_secret", "mcp_api_token", "webhook_url")
        try:
            fields = read_op_fields(catalog, needed)
        except provision.ProvisionError as exc:
            fields = {}
            print(f"note: 1Password fields unavailable ({exc}); relying on environment "
                  "overrides where possible", file=sys.stderr)

        api = resolve_admin_api(catalog, base_url)
        expected_sha = expected_commit_sha(opts)
        verifier = Verifier(catalog, api, fields, opts, expected_sha)

        methods = {
            "info": verifier.check_info,
            "shapes": verifier.check_shapes,
            "mcp": verifier.check_mcp,
            "schedule": verifier.check_schedule,
            "webhook": verifier.check_webhook,
            "webhook-negative": verifier.check_webhook_negative,
        }
        for name in selected:
            verifier.run_check(name, methods[name])

        failed = [name for name, ok in verifier.results if not ok]
        print()
        if failed:
            print(f"verification failed: {', '.join(failed)}")
            return 1
        print("verification passed: MCP launch/read, scheduler firing, signed webhook, "
              "invalid-signature rejection, expected repository SHA")
        return 0
    except VerifyError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    except provision.ProvisionError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    except provision.ApiError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
