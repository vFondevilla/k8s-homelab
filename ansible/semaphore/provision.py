#!/usr/bin/env python3
"""Provision the Semaphore UI CE catalog for k8s-homelab (configuration half).

Idempotent, re-runnable convergence of ansible/semaphore/catalog.yml against a
live Semaphore UI instance through its native REST API (the same API the WebUI
and the official CLI use). Verified against Semaphore UI v2.20.23.

Design rules:

- The catalog is the source of truth. Resources are ensured by name; there is
  no state file, so nothing to lose, corrupt, or protect.
- Secret values are read from 1Password at run time, sent once to the Semaphore
  key store (encrypted at rest there), and never written to Git, disk, logs, or
  any state file. Generated secrets (the task-runner API token, the webhook
  URL) are stored back into the 1Password item as CONCEALED fields.
- Key store secrets are only written at creation. Existing keys are type-checked
  but never overwritten; rotate them through the WebUI or
  PUT /api/project/<pid>/keys/<id> with "override_secret": true (see README).
- --plan inspects drift with GETs and reports what would change: no API writes,
  no 1Password writes, and no provisioning secrets (SSH key, HMAC secret,
  task-runner password) are read. Admin authentication still happens exactly
  as in a normal run.

Credentials and environment:

  SEMAPHORE_URL          required, e.g. https://semaphore.apps.fondevilla.io
  SEMAPHORE_ADMIN_TOKEN  optional; skip the admin login when set (bearer)

1Password (vault and item from the catalog; fields matched by label, following
the convention of scripts/bootstrap-github-arc.py):

  admin username / admin password      bootstrap admin (matches k8s Secret
                                       `semaphore-admin`, platform-owned)
  task-runner password                 dedicated task-runner user
  gx10 ssh private key                 inventory SSH credential (required)
  gx10 ssh passphrase                  optional
  webhook hmac secret                  integration HMAC shared secret
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("PyYAML is required: pip install pyyaml (already an Ansible dependency)")

CATALOG_PATH = Path(__file__).resolve().with_name("catalog.yml")

# Local 5-field cron sanity check mirroring cron.ParseStandard. The server's
# POST /api/project/<pid>/schedules/validate remains authoritative.
CRON_FIELDS = 5

# 1Password input fields that must hold a value before applying the catalog.
REQUIRED_INPUTS = (
    "admin_username",
    "admin_password",
    "task_runner_password",
    "gx10_ssh_private_key",
    "webhook_hmac_secret",
)


class ProvisionError(RuntimeError):
    """Fatal, user-actionable provisioning failure. Messages never carry secrets."""


class ApiError(RuntimeError):
    """API call failed. Messages carry the server's response, never request bodies."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Api:
    """Minimal JSON client for the Semaphore REST API (stdlib only)."""

    def __init__(self, base_url, token=None, cookie_jar=None, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        handlers = []
        if cookie_jar is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
        self.opener = urllib.request.build_opener(*handlers)

    def request(self, method, path, body=None, ok=(200, 201, 204)):
        url = self.base_url + "/api" + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                status = response.status
                resp_headers = dict(response.headers)
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read() or b"{}")
                detail = str(payload.get("error") or payload.get("message") or "")
            except Exception:  # noqa: BLE001 - error bodies are best-effort
                pass
            raise ApiError(
                f"{method} {path}: HTTP {exc.code}" + (f": {detail}" if detail else ""),
                status=exc.code,
            ) from None
        except urllib.error.URLError as exc:
            raise ApiError(f"{method} {path}: cannot reach {self.base_url}: {exc.reason}") from None
        if status not in ok:
            raise ApiError(f"{method} {path}: unexpected HTTP {status}", status=status)
        parsed = json.loads(raw) if raw else None
        return status, resp_headers, parsed

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)[2]

    def post(self, path, body=None, **kwargs):
        return self.request("POST", path, body=body, **kwargs)[2]

    def put(self, path, body=None, **kwargs):
        return self.request("PUT", path, body=body, **kwargs)[2]


# --- 1Password helpers (convention: scripts/bootstrap-github-arc.py) ---------


def op(*args, payload=None):
    result = subprocess.run(
        ["op", *args, "--format=json"],
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        # Do not echo CLI output: it can contain submitted credentials.
        raise ProvisionError("1Password command failed. Check CLI authentication and vault access.")
    return json.loads(result.stdout)


def find_item(vault, title):
    matches = [item for item in op("item", "list", "--vault", vault) if item["title"] == title]
    if len(matches) > 1:
        raise ProvisionError(
            f"Multiple 1Password items named {title!r}. Resolve duplicates before continuing.")
    return op("item", "get", matches[0]["id"], "--vault", vault) if matches else None


def item_field(item, label):
    if item is None:
        return ""
    return next((f.get("value", "") for f in item.get("fields", []) if f.get("label") == label), "")


def item_has_field(item, label):
    return any(f.get("label") == label for f in (item or {}).get("fields", []))


def upsert_item_fields(vault, title, values, concealed=()):
    """Create or update one 1Password item, touching only the named fields."""
    item = find_item(vault, title)
    if item is None:
        item = {"title": title, "category": "SECURE_NOTE", "fields": []}
        for label, value in values.items():
            item["fields"].append({
                "id": label,
                "label": label,
                "type": "CONCEALED" if label in concealed else "STRING",
                "value": str(value),
            })
        op("item", "create", "--vault", vault, "-", payload=item)
        return
    fields = item.setdefault("fields", [])
    for label, value in values.items():
        matches = [f for f in fields if f.get("label") == label]
        if len(matches) > 1:
            raise ProvisionError(f"Duplicate 1Password field {label!r} in item {title!r}.")
        if matches:
            matches[0]["value"] = str(value)
        else:
            fields.append({
                "id": label,
                "label": label,
                "type": "CONCEALED" if label in concealed else "STRING",
                "value": str(value),
            })
    op("item", "edit", item["id"], "--vault", vault, "-", payload=item)


# --- catalog ------------------------------------------------------------------


def load_catalog(path=CATALOG_PATH):
    with open(path, encoding="utf-8") as handle:
        catalog = yaml.safe_load(handle)
    for section in ("semaphore", "onepassword", "identity", "project", "repository",
                    "inventory", "keys", "template", "schedule", "integration", "mcp"):
        if not catalog.get(section):
            raise ProvisionError(f"catalog.yml is missing the '{section}' section")
    return catalog


def cron_fields_ok(expression):
    """Local 5-field cron sanity check; the server validates authoritatively."""
    fields = str(expression).split()
    return len(fields) == CRON_FIELDS and all(fields)


def mask_webhook_url(url):
    """Hide the alias segment: the webhook URL is a locator secret."""
    if not url:
        return "<missing>"
    head, sep, tail = url.rpartition("/api/integrations/")
    if not sep:
        return url
    return f"{head}/api/integrations/<alias stored in 1Password>"


def same_json(left, right):
    """Compare two JSON values ignoring key order and scalar re-serialization."""
    try:
        return json.loads(json.dumps(left)) == json.loads(json.dumps(right))
    except (TypeError, ValueError):
        return left == right


# --- provisioner ---------------------------------------------------------------


class Provisioner:
    def __init__(self, catalog, api, secrets, plan=False, op_write=True, vault=None, item_title=None):
        self.catalog = catalog
        self.api = api
        self.secrets = secrets
        self.plan = plan
        self.op_write = op_write and not plan
        self.vault = vault or catalog["onepassword"]["vault"]
        self.item_title = item_title or catalog["onepassword"]["item"]
        self.report = []

    # -- reporting

    def note(self, resource, action, detail=""):
        line = f"{resource}: {action}" + (f" ({detail})" if detail else "")
        self.report.append(line)
        prefix = "would " if self.plan and not action.startswith("ok") else ""
        print(prefix + line)

    # -- lookups

    @staticmethod
    def by_name(items, name):
        for item in items or []:
            if item.get("name") == name:
                return item
        return None

    def ensure_project(self):
        spec = self.catalog["project"]
        existing = self.by_name(self.api.get("/projects"), spec["name"])
        if existing:
            if existing.get("max_parallel_tasks") != spec["max_parallel_tasks"]:
                if self.plan:
                    self.note(f"project {spec['name']}", "would update",
                              f"max_parallel_tasks {existing.get('max_parallel_tasks')} -> "
                              f"{spec['max_parallel_tasks']}")
                else:
                    body = dict(existing)
                    body["max_parallel_tasks"] = spec["max_parallel_tasks"]
                    self.api.put(f"/project/{existing['id']}", body)
                    self.note(f"project {spec['name']}", "updated", f"id={existing['id']}")
            else:
                self.note(f"project {spec['name']}", "ok", f"id={existing['id']}")
            return existing
        if self.plan:
            self.note(f"project {spec['name']}", "would create",
                      f"max_parallel_tasks={spec['max_parallel_tasks']}")
            return {"id": None, "name": spec["name"]}
        created = self.api.post("/projects", {
            "name": spec["name"],
            "max_parallel_tasks": spec["max_parallel_tasks"],
        })
        self.note(f"project {spec['name']}", "created", f"id={created['id']}")
        return created

    def ensure_key(self, project_id, spec):
        existing = self.by_name(self.api.get(f"/project/{project_id}/keys"), spec["name"])
        if existing:
            if existing.get("type") != spec["type"]:
                raise ProvisionError(
                    f"key {spec['name']!r} exists with type {existing.get('type')!r} but the catalog "
                    f"requires {spec['type']!r}. Keys are never type-changed or secret-overwritten "
                    "automatically; fix the catalog or the key store entry deliberately.")
            self.note(f"key {spec['name']}", "ok", f"id={existing['id']} type={existing['type']}")
            return existing
        if self.plan:
            self.note(f"key {spec['name']}", "would create", f"type={spec['type']}")
            return {"id": None, "name": spec["name"], "type": spec["type"]}
        body = {"name": spec["name"], "type": spec["type"], "project_id": project_id}
        if spec["type"] == "ssh":
            private_key = self.secrets.get(spec.get("secret_field"))
            if not private_key:
                raise ProvisionError(
                    f"1Password field for key {spec['name']!r} is empty; the inventory SSH "
                    "credential cannot be created.")
            ssh = {"login": spec["login"], "private_key": private_key}
            passphrase = self.secrets.get(spec.get("passphrase_field") or "")
            if passphrase:
                ssh["passphrase"] = passphrase
            body["ssh"] = ssh
        elif spec["type"] == "string":
            secret = self.secrets.get(spec.get("secret_field"))
            if not secret:
                raise ProvisionError(f"1Password field for key {spec['name']!r} is empty.")
            body["string"] = secret
        elif spec["type"] != "none":
            raise ProvisionError(f"unsupported key type {spec['type']!r} for key {spec['name']!r}")
        created = self.api.post(f"/project/{project_id}/keys", body)
        self.note(f"key {spec['name']}", "created", f"id={created['id']} type={created['type']}")
        return created

    def ensure_repository(self, project_id):
        spec = self.catalog["repository"]
        credential = self.by_name(self.api.get(f"/project/{project_id}/keys"), spec["credential"])
        if credential is None:
            raise ProvisionError(f"repository credential key {spec['credential']!r} was not provisioned")
        desired = {
            "git_url": spec["git_url"],
            "git_branch": spec["git_branch"],
            "ssh_key_id": credential["id"],
        }
        existing = self.by_name(self.api.get(f"/project/{project_id}/repositories"), spec["name"])
        if existing:
            drift = {k: v for k, v in desired.items() if existing.get(k) != v}
            if drift:
                if self.plan:
                    self.note(f"repository {spec['name']}", "would update", f"{sorted(drift)}")
                else:
                    body = dict(existing)
                    body.update(desired)
                    self.api.put(f"/project/{project_id}/repositories/{existing['id']}", body)
                    self.note(f"repository {spec['name']}", "updated",
                              f"id={existing['id']} {sorted(drift)}")
            else:
                self.note(f"repository {spec['name']}", "ok", f"id={existing['id']}")
            return existing
        if self.plan:
            self.note(f"repository {spec['name']}", "would create",
                      f"{spec['git_url']}@{spec['git_branch']}")
            return {"id": None, "name": spec["name"]}
        body = {"name": spec["name"], "project_id": project_id, **desired}
        created = self.api.post(f"/project/{project_id}/repositories", body)
        self.note(f"repository {spec['name']}", "created", f"id={created['id']}")
        return created

    def ensure_inventory(self, project_id):
        spec = self.catalog["inventory"]
        ssh_key = self.by_name(self.api.get(f"/project/{project_id}/keys"), spec["ssh_key"])
        if ssh_key is None:
            raise ProvisionError(f"inventory SSH key {spec['ssh_key']!r} was not provisioned")
        if ssh_key.get("type") != "ssh":
            raise ProvisionError(f"inventory SSH key {spec['ssh_key']!r} must be of type ssh")
        desired = {
            "inventory": spec["path"],
            "type": spec["type"],
            "ssh_key_id": ssh_key["id"],
        }
        existing = self.by_name(self.api.get(f"/project/{project_id}/inventory"), spec["name"])
        if existing:
            drift = {k: v for k, v in desired.items() if existing.get(k) != v}
            if drift:
                if self.plan:
                    self.note(f"inventory {spec['name']}", "would update", f"{sorted(drift)}")
                else:
                    body = dict(existing)
                    body.update(desired)
                    self.api.put(f"/project/{project_id}/inventory/{existing['id']}", body)
                    self.note(f"inventory {spec['name']}", "updated",
                              f"id={existing['id']} {sorted(drift)}")
            else:
                self.note(f"inventory {spec['name']}", "ok", f"id={existing['id']}")
            return existing
        if self.plan:
            self.note(f"inventory {spec['name']}", "would create",
                      f"type={spec['type']} path={spec['path']}")
            return {"id": None, "name": spec["name"]}
        body = {"name": spec["name"], "project_id": project_id, **desired}
        created = self.api.post(f"/project/{project_id}/inventory", body)
        self.note(f"inventory {spec['name']}", "created", f"id={created['id']}")
        return created

    def ensure_template(self, project_id, repository, inventory):
        spec = self.catalog["template"]
        desired = {
            "repository_id": repository["id"],
            "inventory_id": inventory["id"],
            "playbook": spec["playbook"],
            "app": spec.get("app", "ansible"),
            "arguments": json.dumps(spec["arguments"]),
            "task_params": spec["task_params"],
            "allow_override_args_in_task": False,
        }
        existing = self.by_name(self.api.get(f"/project/{project_id}/templates"), spec["name"])
        if existing:
            drift = []
            for key, value in desired.items():
                current = existing.get(key)
                if key == "arguments":
                    # The server stores a JSON string; compare parsed values.
                    try:
                        matched = json.loads(current) == json.loads(value)
                    except (TypeError, ValueError):
                        matched = current == value
                elif key == "task_params":
                    matched = same_json(current or {}, value)
                else:
                    matched = current == value
                if not matched:
                    drift.append(key)
            if drift:
                if self.plan:
                    self.note(f"template {spec['name']}", "would update", f"{sorted(drift)}")
                else:
                    body = dict(existing)
                    body.update(desired)
                    self.api.put(f"/project/{project_id}/templates/{existing['id']}", body)
                    self.note(f"template {spec['name']}", "updated",
                              f"id={existing['id']} {sorted(drift)}")
            else:
                self.note(f"template {spec['name']}", "ok", f"id={existing['id']}")
            return existing
        if self.plan:
            self.note(f"template {spec['name']}", "would create",
                      f"playbook={spec['playbook']} arguments={spec['arguments']}")
            return {"id": None, "name": spec["name"]}
        body = {"name": spec["name"], "project_id": project_id, **desired}
        created = self.api.post(f"/project/{project_id}/templates", body)
        self.note(f"template {spec['name']}", "created", f"id={created['id']}")
        return created

    def ensure_schedule(self, project_id, template):
        spec = self.catalog["schedule"]
        if not cron_fields_ok(spec["cron_format"]):
            raise ProvisionError(
                f"schedule {spec['name']!r}: {spec['cron_format']!r} is not a 5-field cron expression")
        if not self.plan:
            # Native validation (services/schedules.ValidateCronFormat via the API).
            self.api.post(f"/project/{project_id}/schedules/validate",
                          {"cron_format": spec["cron_format"]}, ok=(200,))
        desired = {
            "template_id": template["id"],
            "cron_format": spec["cron_format"],
            "active": bool(spec.get("active", True)),
        }
        existing = self.by_name(self.api.get(f"/project/{project_id}/schedules"), spec["name"])
        if existing:
            drift = {k: v for k, v in desired.items() if existing.get(k) != v}
            if drift:
                if self.plan:
                    self.note(f"schedule {spec['name']}", "would update", f"{sorted(drift)}")
                else:
                    body = dict(existing)
                    body.update(desired)
                    self.api.put(f"/project/{project_id}/schedules/{existing['id']}", body)
                    self.note(f"schedule {spec['name']}", "updated",
                              f"id={existing['id']} {sorted(drift)}")
            else:
                self.note(f"schedule {spec['name']}", "ok",
                          f"id={existing['id']} cron={existing.get('cron_format')}")
            return existing
        if self.plan:
            self.note(f"schedule {spec['name']}", "would create",
                      f"cron={spec['cron_format']} (UTC)")
            return {"id": None, "name": spec["name"]}
        body = {"name": spec["name"], "project_id": project_id, "type": "", **desired}
        created = self.api.post(f"/project/{project_id}/schedules", body)
        self.note(f"schedule {spec['name']}", "created",
                  f"id={created['id']} cron={created.get('cron_format')}")
        return created

    def ensure_integration(self, project_id, template):
        spec = self.catalog["integration"]
        secret_key = self.by_name(self.api.get(f"/project/{project_id}/keys"), spec["auth_secret_key"])
        if secret_key is None:
            raise ProvisionError(
                f"integration secret key {spec['auth_secret_key']!r} was not provisioned")
        if secret_key.get("type") not in ("string", "login_password"):
            raise ProvisionError(
                f"integration secret key {spec['auth_secret_key']!r} must be of type string or "
                "login_password (api/integration.go AcceptsKeyType)")
        desired = {
            "template_id": template["id"],
            "auth_method": spec["auth_method"],
            "auth_header": spec["auth_header"],
            "auth_secret_id": secret_key["id"],
            "searchable": bool(spec.get("searchable", False)),
        }
        existing = self.by_name(self.api.get(f"/project/{project_id}/integrations"), spec["name"])
        if existing:
            drift = {k: v for k, v in desired.items() if existing.get(k) != v}
            if drift:
                if self.plan:
                    self.note(f"integration {spec['name']}", "would update", f"{sorted(drift)}")
                else:
                    body = dict(existing)
                    body.update(desired)
                    self.api.put(f"/project/{project_id}/integrations/{existing['id']}", body)
                    self.note(f"integration {spec['name']}", "updated",
                              f"id={existing['id']} {sorted(drift)}")
            else:
                self.note(f"integration {spec['name']}", "ok", f"id={existing['id']}")
            return existing
        if self.plan:
            self.note(f"integration {spec['name']}", "would create",
                      f"auth={spec['auth_method']} header={spec['auth_header']}")
            return {"id": None, "name": spec["name"]}
        body = {"name": spec["name"], "project_id": project_id, **desired}
        created = self.api.post(f"/project/{project_id}/integrations", body)
        self.note(f"integration {spec['name']}", "created", f"id={created['id']}")
        return created

    def ensure_alias(self, project_id, integration):
        if integration.get("id") is None:
            self.note("webhook alias", "would create" if self.plan else "skipped",
                      "integration id unknown in plan mode")
            return None
        aliases = self.api.get(f"/project/{project_id}/integrations/{integration['id']}/aliases") or []
        url = aliases[0].get("url", "") if aliases else None
        if url is None and not self.plan:
            created = self.api.post(f"/project/{project_id}/integrations/{integration['id']}/aliases", {})
            url = (created or {}).get("url", "")
            self.note("webhook alias", "created", mask_webhook_url(url))
        elif url is None:
            self.note("webhook alias", "would create", "server-generated alias")
            return None
        else:
            self.note("webhook alias", "ok", mask_webhook_url(url))
        if url and not url.startswith("http"):
            print("WARNING: the server-built webhook URL is not absolute; the platform must set "
                  "the Semaphore web host (SEMAPHORE_WEB_HOST) for alias URLs to be usable.",
                  file=sys.stderr)
        self._store_webhook_url(url)
        return url

    def _store_webhook_url(self, url):
        if not url or not self.op_write:
            return
        field = self.catalog["onepassword"]["outputs"]["webhook_url"]
        item = find_item(self.vault, self.item_title)
        if item_has_field(item, field) and item_field(item, field) == url:
            self.note("1Password", "webhook url ok", "unchanged (never printed)")
            return
        upsert_item_fields(self.vault, self.item_title, {field: url}, concealed=(field,))
        self.note("1Password", "webhook url stored",
                  f"item {self.item_title!r} field {field!r}")

    def ensure_task_runner(self, project_id):
        spec = self.catalog["identity"]
        users = self.api.get("/users") or []
        user = next((u for u in users if u.get("username") == spec["username"]), None)
        if user is None:
            if self.plan:
                self.note(f"user {spec['username']}", "would create",
                          "global user + project membership")
                return None
            password = self.secrets.get("task_runner_password")
            if not password:
                raise ProvisionError("1Password field 'task-runner password' is empty; the "
                                     "task-runner user cannot be created.")
            user = self.api.post("/users", {
                "username": spec["username"],
                "name": spec.get("name") or spec["username"],
                "email": spec["email"],
                "password": password,
                "admin": False,
                "pro": False,
            })
            self.note(f"user {spec['username']}", "created", f"id={user['id']}")
        else:
            self.note(f"user {spec['username']}", "ok", f"id={user['id']}")
        members = self.api.get(f"/project/{project_id}/users") or []
        member = next((m for m in members if m.get("id") == user["id"]), None)
        role = spec.get("project_role", "task_runner")
        if member is None:
            if self.plan:
                self.note(f"membership {spec['username']}", "would add", f"role={role}")
            else:
                self.api.post(f"/project/{project_id}/users", {"user_id": user["id"], "role": role})
                self.note(f"membership {spec['username']}", "added", f"role={role}")
        elif role not in (member.get("roles") or []):
            if self.plan:
                self.note(f"membership {spec['username']}", "would set role", role)
            else:
                self.api.put(f"/project/{project_id}/users/{user['id']}", {"role": role})
                self.note(f"membership {spec['username']}", "role set", role)
        else:
            self.note(f"membership {spec['username']}", "ok", f"role={role}")
        return user

    def ensure_mcp_token(self):
        field = self.catalog["onepassword"]["outputs"]["mcp_api_token"]
        item = find_item(self.vault, self.item_title)
        if item_has_field(item, field) and item_field(item, field):
            self.note("mcp api token", "ok", "reused from 1Password (never printed)")
            return
        if self.plan:
            self.note("mcp api token", "would create",
                      "and store in 1Password (field empty or absent)")
            return
        password = self.secrets.get("task_runner_password")
        if not password:
            raise ProvisionError("1Password field 'task-runner password' is empty; the MCP token "
                                 "cannot be minted for the task-runner identity.")
        # API tokens are per-user and cannot be listed in full (GET truncates
        # ids), so the mint response is the only capture point. Log in as
        # task-runner to mint a token for that identity.
        jar = CookieJar()
        runner_api = Api(self.api.base_url, cookie_jar=jar)
        runner_api.post("/auth/login", {
            "auth": self.catalog["identity"]["username"],
            "password": password,
            "method": "password",
        })
        token = runner_api.post("/user/tokens", {"name": "mcp-stdio"})
        value = (token or {}).get("id")
        if not value:
            raise ProvisionError("the API returned a token object without an id")
        upsert_item_fields(self.vault, self.item_title, {field: value}, concealed=(field,))
        self.note("mcp api token", "created", "stored in 1Password (never printed)")


def resolve_secrets(catalog, plan):
    """Read 1Password input fields; keyed by catalog input name. Never logged.

    Plan mode extracts only the admin login fields; provisioning secrets (SSH
    key, HMAC secret, task-runner password) are read only when applying.
    """
    opcfg = catalog["onepassword"]
    item = find_item(opcfg["vault"], opcfg["item"])
    if item is None:
        raise ProvisionError(f"1Password item {opcfg['item']!r} not found in "
                             f"vault {opcfg['vault']!r}")
    names = ("admin_username", "admin_password") if plan else tuple(opcfg["inputs"])
    secrets = {key: item_field(item, opcfg["inputs"][key]) for key in names}
    if plan:
        return secrets
    missing = [k for k in REQUIRED_INPUTS if not secrets.get(k)]
    if missing:
        labels = ", ".join(repr(opcfg["inputs"][k]) for k in missing)
        raise ProvisionError(f"1Password fields empty in item {opcfg['item']!r}: {labels}")
    return secrets


def build_admin_api(catalog, secrets, base_url):
    token = os.environ.get("SEMAPHORE_ADMIN_TOKEN")
    if token:
        return Api(base_url, token=token)
    jar = CookieJar()
    api = Api(base_url, cookie_jar=jar)
    api.post("/auth/login", {
        "auth": secrets["admin_username"],
        "password": secrets["admin_password"],
        "method": "password",
    })
    return api


def run(args):
    catalog = load_catalog(Path(args.catalog) if args.catalog else CATALOG_PATH)
    env_name = catalog["semaphore"].get("url_env", "SEMAPHORE_URL")
    base_url = os.environ.get(env_name, "")
    if not base_url:
        raise ProvisionError(f"{env_name} must be set to the Semaphore API base, "
                             "e.g. https://semaphore.apps.fondevilla.io")
    secrets = resolve_secrets(catalog, plan=args.plan)
    api = build_admin_api(catalog, secrets, base_url)
    if args.plan:
        print("plan mode: no API writes, no 1Password writes")

    provisioner = Provisioner(catalog, api, secrets, plan=args.plan,
                              op_write=not args.no_op_write)
    project = provisioner.ensure_project()
    project_id = project.get("id")

    for spec in catalog["keys"]:
        provisioner.ensure_key(project_id, spec)

    repository = provisioner.ensure_repository(project_id)
    inventory = provisioner.ensure_inventory(project_id)
    template = provisioner.ensure_template(project_id, repository, inventory)
    provisioner.ensure_schedule(project_id, template)
    integration = provisioner.ensure_integration(project_id, template)
    provisioner.ensure_alias(project_id, integration)
    provisioner.ensure_task_runner(project_id)
    provisioner.ensure_mcp_token()

    print()
    print("provisioning complete; no secret values were written to Git, disk, or logs")
    print("next: python3 ansible/semaphore/verify.py   (end-to-end verification)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", help="path to catalog.yml (default: alongside this script)")
    parser.add_argument("--plan", action="store_true",
                        help="inspect drift without writes; no provisioning secrets are read")
    parser.add_argument("--no-op-write", action="store_true",
                        help="do not write generated values (webhook URL, MCP token) to 1Password")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ProvisionError, ApiError) as exc:
        print(f"provisioning failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
