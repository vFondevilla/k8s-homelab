#!/usr/bin/env python3
"""Create the stable 1Password inputs for Semaphore and its GX10 catalog."""
import argparse
import base64
import json
import secrets
import subprocess
import sys


def op(*args, payload=None):
    result = subprocess.run(
        ["op", *args, "--format", "json"],
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        # CLI output on a write can contain the submitted item.
        raise RuntimeError(f"1Password {' '.join(args[:2])} failed. Check vault access.")
    return json.loads(result.stdout)


def encryption_key():
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def ensure_item(vault, title, fields):
    matches = [item for item in op("item", "list", "--vault", vault) if item["title"] == title]
    if len(matches) > 1:
        raise ValueError(f"Multiple items in {vault} are named {title}.")
    if matches:
        item = op("item", "get", matches[0]["id"], "--vault", vault)
    else:
        item = op("item", "create", "--vault", vault, "-", payload={
            "title": title,
            "category": "SECURE_NOTE",
            "fields": [
                {"id": label, "label": label, "type": field_type, "value": generate()}
                for label, (field_type, generate) in fields.items()
            ],
        })

    for label in fields:
        values = [f.get("value") for f in item.get("fields", []) if f.get("label") == label]
        if len(values) != 1 or not values[0]:
            raise ValueError(f"{title} needs exactly one populated {label} field.")
        if title == "semaphore-encryption-keys":
            try:
                if len(base64.b64decode(values[0], validate=True)) != 32:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{title}/{label} must contain 32 base64-encoded bytes.") from None
    print(f"{title} {'retained' if matches else 'created'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", default="Lab")
    vault = parser.parse_args().vault
    ensure_item(vault, "semaphore-admin", {
        "username": ("STRING", lambda: "semaphore-admin"),
        "password": ("CONCEALED", lambda: secrets.token_urlsafe(38)),
    })
    ensure_item(vault, "semaphore-runner", {
        "registration-token": ("CONCEALED", lambda: secrets.token_hex(32)),
    })
    ensure_item(vault, "semaphore-task-runner", {
        "password": ("CONCEALED", lambda: secrets.token_urlsafe(38)),
    })
    ensure_item(vault, "semaphore-webhook", {
        "hmac-secret": ("CONCEALED", lambda: secrets.token_hex(32)),
    })
    ensure_item(vault, "semaphore-encryption-keys", {
        label: ("CONCEALED", encryption_key)
        for label in ("cookie-hash", "cookie-encryption", "accesskey-encryption")
    })


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc))
