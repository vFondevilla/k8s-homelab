#!/usr/bin/env python3
"""Provision an Ansible catalog through the Semaphore UI 2.20 REST API."""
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

class ProvisionError(RuntimeError):
    """Fatal, user-actionable provisioning failure. Messages never carry secrets."""


class ApiError(RuntimeError):
    """HTTP failure with a redacted path and status."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def safe_path(path):
    if path.startswith("/user/tokens/"):
        return "/user/tokens/<id>"
    return path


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
            # Error bodies and token-revocation URLs can contain credentials.
            raise ApiError(f"{method} {safe_path(path)} returned HTTP {exc.code}",
                           status=exc.code) from None
        except urllib.error.URLError as exc:
            raise ApiError(f"{method} {path}: cannot reach {self.base_url}: {exc.reason}") from None
        if status not in ok:
            raise ApiError(f"{method} {safe_path(path)}: unexpected HTTP {status}", status=status)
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
        capture_output=True, timeout=30,
    )
    if result.returncode:
        # Do not echo CLI output: it can contain submitted credentials.
        raise ProvisionError("1Password command failed. Check CLI authentication and vault access.")
    return json.loads(result.stdout)


def read_ref(ref):
    parts = ref.removeprefix("op://").split("/") if isinstance(ref, str) else []
    if len(parts) not in (3, 4) or not ref.startswith("op://") or not all(parts):
        raise ProvisionError("Expected a 1Password field reference in the catalog.")
    result = subprocess.run(["op", "read", ref], capture_output=True, text=True, timeout=30)
    if result.returncode or not result.stdout.strip():
        raise ProvisionError(f"Unable to read the populated 1Password field {ref}.")
    return result.stdout.rstrip("\r\n")


def output_location(ref):
    location = ref.removeprefix("op://").split("/")
    if not ref.startswith("op://") or len(location) != 3 or not all(location):
        raise ProvisionError("Invalid 1Password output reference in catalog.")
    return location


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
            if label in concealed:
                matches[0]["type"] = "CONCEALED"
        else:
            fields.append({
                "id": label,
                "label": label,
                "type": "CONCEALED" if label in concealed else "STRING",
                "value": str(value),
            })
    op("item", "edit", item["id"], "--vault", vault, payload=item)


# --- catalog ------------------------------------------------------------------


def load_catalog(path=CATALOG_PATH):
    with open(path, encoding="utf-8") as handle:
        catalog = yaml.safe_load(handle)
    sections = ["semaphore", "onepassword", "project", "repository", "inventory", "keys", "runner"]
    if "templates" in catalog:
        sections.append("templates")
    else:
        sections.extend(("identity", "template", "schedule", "integration", "mcp"))
    for section in sections:
        if not catalog.get(section):
            raise ProvisionError(f"catalog.yml is missing the '{section}' section")
    return catalog


def cron_fields_ok(expression):
    """Local 5-field cron sanity check; the server validates authoritatively."""
    fields = str(expression).split()
    return len(fields) == 5 and all(fields)


def equivalent(key, current, desired):
    # The API omits false top-level flags and serializes template arguments as JSON.
    if key == "arguments":
        try:
            return json.loads(current or "null") == json.loads(desired)
        except (ValueError, TypeError):
            return False
    if key == "task_params":
        return all(equivalent(k, (current or {}).get(k), v) for k, v in desired.items())
    if current is None and desired is False:
        return True
    return current == desired


class Provisioner:
    def __init__(self, catalog, api, secrets, plan=False, op_write=True):
        self.catalog = catalog
        self.api = api
        self.secrets = secrets
        self.plan = plan
        self.op_write = op_write and not plan

    def note(self, resource, action, detail=""):
        print(f"{resource}: {action}" + (f" ({detail})" if detail else ""))

    @staticmethod
    def by_name(items, name):
        matches = [item for item in items or [] if item.get("name") == name]
        if len(matches) > 1:
            raise ProvisionError(f"Multiple resources named {name!r}. Resolve the duplicate.")
        return matches[0] if matches else None

    def ensure_runner(self):
        name = self.catalog["runner"]["name"]
        runner = self.by_name(self.api.get("/runners"), name)
        if not runner or not runner.get("registered"):
            if not self.plan:
                raise ProvisionError(f"Wait for global runner {name!r} to register, then rerun.")
            self.note(name, "awaiting runner registration")
            return
        desired = {"active": True, "is_default": True, "max_parallel_tasks": 1}
        if all(runner.get(k) == v for k, v in desired.items()):
            self.note(name, "ok")
        elif self.plan:
            self.note(name, "would set active and default", "one concurrent task")
        else:
            self.api.put(f"/runners/{runner['id']}", {**runner, **desired})
            self.note(name, "set active and default", "one concurrent task")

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
        existing = self.by_name(self.api.get(f"/project/{project_id}/keys") if project_id else [], spec["name"])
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
            ssh = {"login": spec["login"], "private_key": private_key.rstrip() + "\n"}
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

    def resource(self, project_id, collection, name, desired):
        path = f"/project/{project_id}/{collection}"
        existing = self.by_name(self.api.get(path) if project_id else [], name)
        if existing:
            drift = [k for k, value in desired.items()
                     if not equivalent(k, existing.get(k), value)]
            if not drift:
                self.note(name, "ok", f"id={existing['id']}")
            elif self.plan:
                self.note(name, "would update", ", ".join(drift))
            else:
                self.api.put(f"{path}/{existing['id']}", {**existing, **desired})
                self.note(name, "updated", ", ".join(drift))
            return existing
        if self.plan:
            self.note(name, "would create")
            return {"id": None, "name": name}
        result = self.api.post(path, {"project_id": project_id, "name": name, **desired})
        self.note(name, "created", f"id={result['id']}")
        return result

    def key_id(self, project_id, name, allowed_types):
        key = self.by_name(self.api.get(f"/project/{project_id}/keys") if project_id else [], name)
        if key is None and self.plan:
            return None
        if key is None or key.get("type") not in allowed_types:
            raise ProvisionError(f"Expected a {', '.join(allowed_types)} key named {name!r}.")
        return key["id"]

    def ensure_repository(self, project_id):
        spec = self.catalog["repository"]
        return self.resource(project_id, "repositories", spec["name"], {
            "git_url": spec["git_url"], "git_branch": spec["git_branch"],
            "ssh_key_id": self.key_id(project_id, spec["credential"], ("none", "ssh", "login_password")),
        })

    def ensure_inventory(self, project_id):
        spec = self.catalog["inventory"]
        return self.resource(project_id, "inventory", spec["name"], {
            "type": spec["type"], "inventory": spec["path"],
            "ssh_key_id": self.key_id(project_id, spec["ssh_key"], ("ssh",)),
        })

    def ensure_template(self, project_id, repository, inventory, spec):
        return self.resource(project_id, "templates", spec["name"], {
            "repository_id": repository["id"], "inventory_id": inventory["id"],
            "playbook": spec["playbook"], "app": spec["app"],
            "arguments": json.dumps(spec["arguments"]), "task_params": spec["task_params"],
            "git_branch": self.catalog["repository"]["git_branch"],
            "allow_override_branch_in_task": False, "allow_override_args_in_task": False,
        })

    def ensure_schedule(self, project_id, template):
        spec = self.catalog["schedule"]
        if not cron_fields_ok(spec["cron_format"]):
            raise ProvisionError("Expected a five-field cron expression.")
        if not self.plan:
            self.api.post(f"/project/{project_id}/schedules/validate",
                          {"cron_format": spec["cron_format"]}, ok=(200,))
        return self.resource(project_id, "schedules", spec["name"], {
            "template_id": template["id"], "cron_format": spec["cron_format"],
            "active": spec["active"],
        })

    def ensure_integration(self, project_id, template):
        spec = self.catalog["integration"]
        return self.resource(project_id, "integrations", spec["name"], {
            "template_id": template["id"], "auth_method": spec["auth_method"],
            "auth_header": spec["auth_header"], "searchable": spec["searchable"],
            "auth_secret_id": self.key_id(project_id, spec["auth_secret_key"], ("string", "login_password")),
        })

    def ensure_alias(self, project_id, integration):
        if integration.get("id") is None:
            self.note("webhook alias", "would create" if self.plan else "skipped",
                      "integration id unknown in plan mode")
            return None
        aliases = self.api.get(f"/project/{project_id}/integrations/{integration['id']}/aliases") or []
        path = f"/project/{project_id}/integrations/{integration['id']}/aliases"
        if not aliases:
            if self.plan:
                self.note("webhook alias", "would create")
                return
            self.api.post(path, {})
            aliases = self.api.get(path)
        if len(aliases) != 1:
            raise ProvisionError("Expected one alias for the catalog webhook.")
        url = aliases[0]["url"]
        if not url.startswith(self.api.base_url + "/api/integrations/"):
            raise ProvisionError("Set the Semaphore web root to the private API base URL.")
        vault, title, field = output_location(self.catalog["onepassword"]["outputs"]["webhook_url"])
        if item_field(find_item(vault, title), field) != url:
            if self.op_write:
                upsert_item_fields(vault, title, {field: url}, concealed=(field,))
                self.note("webhook URL", "stored in 1Password")
            elif self.plan:
                self.note("webhook URL", "would store in 1Password")
        else:
            self.note("webhook URL", "ok")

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
            if user.get("admin") or user.get("external"):
                raise ProvisionError("The MCP identity must be a dedicated local non-admin user.")
            self.note(f"user {spec['username']}", "ok", f"id={user['id']}")
        members = self.api.get(f"/project/{project_id}/users") if project_id else []
        member = next((m for m in members if m.get("id") == user["id"]), None)
        role = spec.get("project_role", "task_runner")
        if member is None:
            if self.plan:
                self.note(f"membership {spec['username']}", "would add", f"role={role}")
            else:
                self.api.post(f"/project/{project_id}/users", {"user_id": user["id"], "role": role})
                self.note(f"membership {spec['username']}", "added", f"role={role}")
        elif set(member.get("roles") or []) != {role}:
            if self.plan:
                self.note(f"membership {spec['username']}", "would set role", role)
            else:
                self.api.put(f"/project/{project_id}/users/{user['id']}", {"role": role})
                self.note(f"membership {spec['username']}", "role set", role)
        else:
            self.note(f"membership {spec['username']}", "ok", f"role={role}")
        return user

    def ensure_mcp_token(self, project_id):
        username = self.catalog["identity"]["username"]
        vault, title, field = output_location(self.catalog["onepassword"]["outputs"]["mcp_api_token"])
        existing = item_field(find_item(vault, title), field)
        if existing:
            client = Api(self.api.base_url, token=existing)
            try:
                self.check_scope(client, username, project_id)
            except ApiError as exc:
                if exc.status != 401:
                    raise
            else:
                self.note("MCP token", "ok", "verified project identity")
                return
        if not self.op_write:
            self.note("MCP token", "would mint and store" if self.plan else "skipped")
            return
        client = Api(self.api.base_url, cookie_jar=CookieJar())
        client.post("/auth/login", {"auth": username, "password": self.secrets["task_runner_password"]})
        self.check_scope(client, username, project_id)
        value = client.post("/user/tokens")["id"]
        try:
            upsert_item_fields(vault, title, {field: value}, concealed=(field,))
        except Exception:
            client.request("DELETE", "/user/tokens/" + value)
            raise
        self.note("MCP token", "stored in 1Password")

    @staticmethod
    def check_scope(client, username, project_id):
        user = client.get("/user")
        if user.get("admin") or user.get("global_permissions") or user.get("username") != username:
            raise ProvisionError("The MCP credential belongs to a different or privileged identity.")
        if {p["id"] for p in client.get("/projects")} != {project_id}:
            raise ProvisionError("The dedicated MCP identity must belong only to the catalog project.")


def resolve_secrets(catalog, plan):
    refs = catalog["onepassword"]["inputs"]
    names = [] if os.environ.get("SEMAPHORE_ADMIN_TOKEN") else ["admin_username", "admin_password"]
    if not plan:
        names.extend(name for name in refs if name not in ("admin_username", "admin_password"))
    return {key: read_ref(refs[key]) for key in names}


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
    provisioner.ensure_runner()
    project = provisioner.ensure_project()
    project_id = project.get("id")

    for spec in catalog["keys"]:
        provisioner.ensure_key(project_id, spec)

    repository = provisioner.ensure_repository(project_id)
    inventory = provisioner.ensure_inventory(project_id)
    if "templates" in catalog:
        for spec in catalog["templates"]:
            provisioner.ensure_template(project_id, repository, inventory, spec)
    else:
        template = provisioner.ensure_template(project_id, repository, inventory, catalog["template"])
        integration = provisioner.ensure_integration(project_id, template)
        provisioner.ensure_alias(project_id, integration)
        provisioner.ensure_task_runner(project_id)
        provisioner.ensure_mcp_token(project_id)
        provisioner.ensure_schedule(project_id, template)

    print("Catalog plan complete." if args.plan else "Catalog provisioned.")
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
    except (ProvisionError, ApiError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"provisioning failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
