#!/usr/bin/env python3
"""Verify the Semaphore GX10 catalog and launch a check through each entry point."""
import argparse
import asyncio
import datetime as dt
import hmac
import hashlib
import json
import os
import re
import subprocess
from uuid import uuid4
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import provision  # noqa: E402  (same directory; reuse Api, catalog, 1Password helpers)

# Terminal task statuses (pkg/task_logger: IsFinished).
TERMINAL_STATUSES = ("success", "error", "stopped")

class VerifyError(RuntimeError):
    """A verification check failed. Messages never carry secrets."""


# --- HMAC webhook signing (api/integration.go isValidHmacPayload) -------------


def hmac_signature(secret, body):
    """Lowercase hex HMAC-SHA256 of the raw body, no prefix (empty prefix)."""
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def gx10_recap(output):
    plain = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", output)
    found = re.search(r"^gx10\s*:\s*ok=(\d+)\s+changed=(\d+)\s+unreachable=(\d+)\s+failed=(\d+)", plain, re.M)
    if found:
        ok, changed, unreachable, failed = map(int, found.groups())
        if not ok or failed or unreachable:
            raise VerifyError("GX10 recap reports an incomplete or failed run.")
        return f"ok={ok} changed={changed} unreachable={unreachable} failed={failed}"
    return None


def mcp_result(reply):
    if reply.isError:
        raise VerifyError("The MCP adapter returned a tool error.")
    data = reply.structuredContent
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    if data is None:
        text = reply.content[0].text
        try:
            data = json.loads(text)
        except ValueError:
            data = text
    if isinstance(data, dict) and "error" in data:
        raise VerifyError("The MCP adapter could not complete its Semaphore request.")
    return data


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


def expected_commit_sha(opts, repository=None):
    if opts.expect_sha:
        return opts.expect_sha.lower()
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", repository["git_url"], "refs/heads/" + repository["git_branch"]],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise VerifyError("Cannot resolve the catalog Git branch. Supply --expect-sha to pin the commit.")
    return result.stdout.split()[0].lower()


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
        actual_tz = info.get("schedule_timezone")
        if actual_tz != expected_tz:
            raise VerifyError(f"server schedule timezone is {actual_tz!r}, the catalog "
                              f"requires {expected_tz!r} (SEMAPHORE_SCHEDULE_TIMEZONE)")
        version = info.get("version", "?")
        expected = str(self.catalog["semaphore"].get("expected_version", ""))
        if version.removeprefix("v").split("-")[0] != expected:
            raise VerifyError(f"Server version {version} differs from catalog version {expected}.")
        return f"version {version}, schedule timezone {actual_tz}"

    def check_shapes(self):
        catalog = self.catalog
        project = self.resolve_project()
        project_id = project["id"]
        if project.get("max_parallel_tasks") != catalog["project"]["max_parallel_tasks"]:
            raise VerifyError(f"project concurrency is {project.get('max_parallel_tasks')}, "
                              f"catalog requires {catalog['project']['max_parallel_tasks']}")

        runner = provision.Provisioner.by_name(self.api.get("/runners"), catalog["runner"]["name"])
        if not runner or not all(runner.get(k) for k in ("active", "registered", "is_default")):
            raise VerifyError("The registered global runner must be active and default.")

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
        if repository.get("ssh_key_id") != keys[catalog["repository"]["credential"]]["id"]:
            raise VerifyError("Repository checkout credential drifted from the catalog.")
        if inventory.get("ssh_key_id") != keys[catalog["inventory"]["ssh_key"]]["id"]:
            raise VerifyError("inventory has no SSH key attached (key store wiring)")

        template = self.resolve_template(project_id)
        if template.get("inventory_id") != inventory["id"] or template.get("repository_id") != repository["id"]:
            raise VerifyError("Template repository or inventory differs from the catalog.")
        if template.get("app") != "ansible" or template.get("playbook") != catalog["template"]["playbook"]:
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
        if not provision.equivalent("task_params", task_params, catalog["template"]["task_params"]):
            raise VerifyError("Template runtime options differ from the catalog.")
        if (template.get("allow_override_args_in_task") or template.get("allow_override_branch_in_task")
                or template.get("git_branch") != catalog["repository"]["git_branch"]):
            raise VerifyError("Template must pin the catalog branch and disable runtime branch and argument overrides.")

        schedule = next((s for s in self.api.get(f"/project/{project_id}/schedules") or []
                         if s.get("name") == catalog["schedule"]["name"]), None)
        if schedule is None:
            raise VerifyError("schedule missing")
        if schedule.get("cron_format") != catalog["schedule"]["cron_format"] or \
                bool(schedule.get("active")) != catalog["schedule"]["active"] or schedule.get("template_id") != template["id"]:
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
        if integration.get("auth_secret_id") != keys[catalog["integration"]["auth_secret_key"]]["id"]:
            raise VerifyError("integration has no key store secret (auth_secret_id)")

        members = self.api.get(f"/project/{project_id}/users") or []
        member = next((m for m in members
                       if m.get("username") == catalog["identity"]["username"]), None)
        if member is None or set(member.get("roles") or []) != {catalog["identity"]["project_role"]}:
            raise VerifyError("The MCP user must have the Task Runner project role.")
        aliases = self.api.get(f"/project/{project_id}/integrations/{integration['id']}/aliases")
        if len(aliases) != 1 or aliases[0]["url"] != self.fields["webhook_url"]:
            raise VerifyError("Stored webhook URL differs from the integration alias.")
        return (f"project {project_id}, template {template['id']}, "
                f"schedule {schedule['id']}, integration {integration['id']}")

    async def launch_mcp(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        project = self.resolve_project()
        template = self.resolve_template(project["id"])
        tools = self.catalog["mcp"]["tools"]
        # Exercise the same launcher an operator configures in the MCP client.
        env = {k: v for k, v in os.environ.items()
               if k.startswith("OP_") or k in ("PATH", "SEMAPHORE_URL", "SEMAPHORE_MCP_COMMAND", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
        env["SEMAPHORE_MCP_TOKEN_REF"] = self.catalog["onepassword"]["outputs"]["mcp_api_token"]
        command = str(Path(__file__).with_name("run-mcp.sh"))
        params = StdioServerParameters(command=command, env=env)
        with open(os.devnull, "w") as err:
            async with stdio_client(params, errlog=err) as streams, ClientSession(*streams) as client:
                await client.initialize()
                available = {tool.name for tool in (await client.list_tools()).tools}
                if not set(tools.values()).issubset(available):
                    raise VerifyError("The MCP adapter is missing a required task tool.")
                launch = mcp_result(await client.call_tool(tools["launch"], {
                    "project_id": project["id"], "template_id": template["id"],
                }))
                task_id = launch["task"]["id"]
                args = {"project_id": project["id"], "task_id": task_id}
                while True:
                    task = mcp_result(await client.call_tool(tools["status"], args))
                    if task["status"] in TERMINAL_STATUSES:
                        self.check_success(task)
                        raw = mcp_result(await client.call_tool(tools["raw_output"], args))
                        recap = gx10_recap(raw)
                        if recap:
                            return f"task {task_id}, {task['commit_hash'][:12]}, {recap}"
                    await asyncio.sleep(1)

    def check_mcp(self):
        return asyncio.run(asyncio.wait_for(self.launch_mcp(), self.opts.task_timeout))

    def check_success(self, task):
        if task["status"] != "success":
            raise VerifyError(f"Task {task['id']} ended with status {task['status']}.")
        check_commit(task, self.expected_sha)

    def check_task(self, project_id, task_id):
        task = wait_for_task(self.api, project_id, task_id, self.opts.task_timeout)
        self.check_success(task)
        # Task state and final output arrive in separate updates.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = self.api.get(f"/project/{project_id}/tasks/{task_id}/output")
            recap = gx10_recap("\n".join(row["output"] for row in rows))
            if recap:
                return f"task {task_id}, {task['commit_hash'][:12]}, {recap}"
            time.sleep(1)
        raise VerifyError(f"Task {task_id} has no GX10 recap.")

    def check_schedule(self):
        catalog = self.catalog
        project = self.resolve_project()
        project_id = project["id"]
        template = self.resolve_template(project_id)

        # Native cron validation of the live expression.
        self.api.post(f"/project/{project_id}/schedules/validate",
                      {"cron_format": catalog["schedule"]["cron_format"]}, ok=(200,))

        # Exercise recurring cron at the next UTC minute, with sufficient lead
        # time to register it. The daily catalog schedule stays in place.
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=70)
        cron = f"{when.minute} {when.hour} {when.day} {when.month} *"
        schedule = self.api.post(f"/project/{project_id}/schedules", {
            "name": f"gx10-check-verify-{uuid4().hex[:8]}",
            "project_id": project_id, "template_id": template["id"],
            "cron_format": cron, "active": True,
        })
        schedule_id = schedule["id"]
        try:
            deadline = time.monotonic() + 110
            while time.monotonic() < deadline:
                for task in self.api.get(f"/project/{project_id}/tasks/last"):
                    if task.get("schedule_id") == schedule_id:
                        return self.check_task(project_id, task["id"])
                time.sleep(2)
            raise VerifyError(f"Temporary cron schedule {schedule_id} did not fire.")
        finally:
            self.api.request("DELETE", f"/project/{project_id}/schedules/{schedule_id}")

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
        url = self.fields.get("webhook_url")
        secret = self.fields.get("webhook_hmac_secret")
        if not url or not secret:
            raise VerifyError("Provision the webhook URL and HMAC credential in 1Password.")
        status, headers = self.webhook_request(url, secret)
        if status != 204:
            raise VerifyError(f"webhook POST answered HTTP {status}, expected 204")
        task_id = headers.get("X-Semaphore-Task-ID")
        if not task_id:
            raise VerifyError("webhook POST answered 204 without an X-Semaphore-Task-ID "
                              "receipt; the integration did not start a task")
        project = self.resolve_project()
        return self.check_task(project["id"], int(task_id))

    def check_webhook_negative(self):
        url = self.fields.get("webhook_url")
        secret = self.fields.get("webhook_hmac_secret")
        if not url or not secret:
            raise VerifyError("Provision the webhook URL and HMAC credential in 1Password.")
        project = self.resolve_project()
        prefix = f"/project/{project['id']}"
        name = self.catalog["integration"]["name"]
        integration = provision.Provisioner.by_name(self.api.get(prefix + "/integrations"), name)

        def matching_tasks():
            return {t["id"] for t in self.api.get(prefix + "/tasks")
                    if t.get("integration_id") == integration["id"]}

        before = matching_tasks()
        status, headers = self.webhook_request(url, secret, invalid=True)
        if status != 204 or headers.get("X-Semaphore-Task-ID"):
            raise VerifyError("An invalid signature must return 204 without a task receipt.")
        if matching_tasks() - before:
            raise VerifyError("The integration created a task during the invalid-signature check.")
        return "zero new webhook tasks"


CHECKS = ("info", "shapes", "mcp", "schedule", "webhook", "webhook-negative")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", help="path to catalog.yml (default: alongside this script)")
    parser.add_argument("--checks", default=",".join(CHECKS),
                        help=f"comma-separated subset of: {','.join(CHECKS)}")
    parser.add_argument("--expect-sha", help="expected repository SHA (default: live main HEAD)")
    parser.add_argument("--task-timeout", type=int, default=900,
                        help="seconds to wait for a task to reach a terminal status")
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

        fields = {}
        selected = list(dict.fromkeys(selected))
        if not selected:
            parser.error("select at least one check")
        triggers = set(selected) & {"mcp", "schedule", "webhook", "webhook-negative"}
        if triggers:
            selected = ["shapes", *(name for name in selected if name != "shapes")]
        if "shapes" in selected:
            fields["webhook_url"] = provision.read_ref(catalog["onepassword"]["outputs"]["webhook_url"])
        if triggers & {"webhook", "webhook-negative"}:
            fields["webhook_hmac_secret"] = provision.read_ref(catalog["onepassword"]["inputs"]["webhook_hmac_secret"])
        api = provision.build_admin_api(catalog, provision.resolve_secrets(catalog, plan=True), base_url)
        expected_sha = expected_commit_sha(opts, catalog["repository"]) if triggers else None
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
            if name in ("shapes", "info") and not verifier.results[-1][1]:
                break

        failed = [name for name, ok in verifier.results if not ok]
        print()
        if failed:
            print(f"verification failed: {', '.join(failed)}")
            return 1
        print("Verified " + ", ".join(selected))
        return 0
    except (VerifyError, provision.ProvisionError, provision.ApiError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
