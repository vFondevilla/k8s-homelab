"""Bootstrap Portainer and let its GitOps source track the Connect stack."""

import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


PORTAINER = Path("/opt/portainer")
CONNECT = Path("/opt/1password-connect")
BOOTSTRAP_FILE = Path("/root/portainer-bootstrap-password")
REPOSITORY = "https://github.com/vFondevilla/k8s-homelab"
REFERENCE = "refs/heads/main"
COMPOSE_FILE = "docker-compose/1password-connect/compose.yaml"
INTERVAL = "5m"


def install_credentials():
    target = CONNECT / "1password-credentials.json"
    if target.exists():
        if not target.stat().st_size:
            sys.exit("Existing Connect credentials file is empty. Check it before retrying.")
        return
    data = sys.stdin.buffer.read()
    try:
        document = json.loads(data)
    except ValueError:
        sys.exit("Expected a JSON document from the 1Password vault.")
    if not isinstance(document, dict) or not all(
        document.get(key) for key in ("verifier", "encCredentials", "uniqueKey")
    ):
        sys.exit("Invalid Connect credentials document.")
    temp = target.with_suffix(".tmp")
    temp.write_bytes(data)
    temp.chmod(0o400)
    os.chown(temp, 999, 999)
    temp.replace(target)


def initialize_admin(api):
    # Portainer emits a single-use token at startup on an empty volume.
    logs = subprocess.check_output(
        ["docker", "compose", "logs", "--no-color", "portainer"],
        cwd=PORTAINER, text=True,
    )
    tokens = re.findall(r"setup_token=([a-f0-9]+)", logs)
    if not tokens:
        sys.exit("No setup token found. Check the Portainer container's startup logs privately.")
    # Reuse the same protected password if the initial request was interrupted.
    if not BOOTSTRAP_FILE.exists():
        with BOOTSTRAP_FILE.open("x") as password:
            password.write(secrets.token_urlsafe(32) + "\n")
    api("users/admin/init", login_details(), {"X-Setup-Token": tokens[-1]})


def login_details():
    return {"Username": "admin", "Password": BOOTSTRAP_FILE.read_text().strip()}


def git_source(api):
    # Portainer 2.45 schedules polling on the source shared by its workflows.
    sources = api("gitops/sources?type=git&limit=0")
    matches = [s for s in sources if s["url"].rstrip("/").removesuffix(".git") == REPOSITORY]
    if not matches:
        source = api("gitops/sources/git", {
            "name": "k8s-homelab",
            "url": REPOSITORY,
            "administratorsOnly": True,
            "interval": INTERVAL,
        })
    elif len(matches) == 1:
        source = matches[0]
    else:
        sys.exit("Multiple Portainer Git sources match k8s-homelab. Check their access settings.")

    # Avoid changing access or enabling polling for unrelated stacks.
    detail = api(f"gitops/sources/{source['id']}")
    if (
        detail.get("interval") != INTERVAL
        or detail["connection"]["tlsSkipVerify"]
        or detail["connection"].get("authentication")
        or detail["access"]
    ):
        sys.exit("Expected an admin-only k8s-homelab source with verified TLS, anonymous Git and 5m polling.")
    return source["id"]


def connect_stack(api, endpoint, ip):
    source_id = git_source(api)
    stack = next((s for s in api("stacks") if s["Name"] == CONNECT.name and s["EndpointId"] == endpoint), None)
    if stack is None:
        stack = api(f"stacks/create/standalone/repository?endpointId={endpoint}", {
            "Name": CONNECT.name,
            "SourceID": source_id,
            "RepositoryReferenceName": REFERENCE,
            "ComposeFile": COMPOSE_FILE,
            "Env": [{"name": "GUEST_IP", "value": ip}],
        })

    # Creation is asynchronous. A healthy API alone cannot prove GitOps is active.
    for _ in range(60):
        stack = api(f"stacks/{stack['Id']}")
        if stack["Status"] != 3:  # deploying
            break
        time.sleep(2)
    git = stack.get("GitConfig") or {}
    if (
        stack.get("GitSourceId") != source_id
        or git.get("ReferenceName") != REFERENCE
        or git.get("ConfigFilePath") != COMPOSE_FILE
    ):
        sys.exit("Existing Connect stack has a different source. See the GitOps migration runbook.")
    if stack["Status"] != 1:
        sys.exit("Connect deployment is not active. Check Portainer's stack deployment logs.")
    print(f"Connect follows {REFERENCE} at {git['ConfigHash']}.")


def bootstrap(ip):
    tls = ssl.create_default_context(cafile=PORTAINER / "tls/server.crt")
    headers = {"Content-Type": "application/json"}

    def api(path, body=None, extra_headers=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(f"https://{ip}:9443/api/{path}", data=data,
                          headers=headers | (extra_headers or {}))
        with urlopen(request, context=tls, timeout=90) as response:
            return json.loads(response.read() or b"null")

    for attempt in range(30):
        try:
            api("users/admin/check")
            break
        except HTTPError as exc:
            if exc.code != 404:
                raise
            initialize_admin(api)
            break
        except URLError:
            if attempt == 29:
                raise
            time.sleep(1)

    # Once the administrator rotates the password and removes the file, the
    # installer has no further need for access to the management API.
    if not BOOTSTRAP_FILE.exists():
        print("Bootstrap password removed. Skipping Portainer setup. Verify the GitOps workflow in Portainer.")
        return
    login = api("auth", login_details())
    headers["Authorization"] = "Bearer " + login["jwt"]
    if not api("licenses/info")["valid"]:
        sys.exit(f"Activate Portainer Business Edition at https://{ip}:9443 as admin, then rerun task provision.")

    for _ in range(30):
        local = [e for e in api("endpoints") if e["URL"] == "unix:///var/run/docker.sock"]
        if local:
            break
        time.sleep(1)
    else:
        sys.exit("Portainer did not register the local Docker environment.")

    connect_stack(api, local[0]["Id"], ip)


if __name__ == "__main__":
    os.umask(0o077)
    install_credentials()
    bootstrap(sys.argv[1])
