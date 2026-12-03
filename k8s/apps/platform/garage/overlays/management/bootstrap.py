"""Idempotent Garage bootstrap for VFO-64.

Ensures the planned buckets, bucket-scoped access keys and the LLM payload
lifecycle rule exist on a running single-node Garage, using only the Python
standard library.

Inputs (mounted files / env):
  /config/bootstrap-config.json   bucket, key and lifecycle plan
  /secrets/garage-admin-token/adminToken   scoped admin API bearer token
  /secrets/garage-key-*/{accessKeyId,secretAccessKey}   pre-generated S3 keys
  ADMIN_API_URL   e.g. http://garage-admin.garage.svc:3903
  S3_ENDPOINT     e.g. http://garage.garage.svc:3900
  S3_REGION       must match garage.s3.api.region

Idempotency: every step reads current state first and only applies the delta.
Re-running against an already-bootstrapped cluster is a no-op.

Never log secret access keys or admin tokens.
"""

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CONFIG_PATH = os.environ.get("BOOTSTRAP_CONFIG", "/config/bootstrap-config.json")
ADMIN_TOKEN_PATH = os.environ.get("ADMIN_TOKEN_PATH", "/secrets/garage-admin-token/adminToken")
ADMIN_API_URL = os.environ.get("ADMIN_API_URL", "").rstrip("/")
S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "").rstrip("/")
S3_REGION = os.environ.get("S3_REGION", "us-east-1")
HEALTH_TIMEOUT_SECONDS = int(os.environ.get("HEALTH_TIMEOUT_SECONDS", "600"))
ADMIN_TOKEN = None


def log(message):
    print(f"[garage-bootstrap] {message}", flush=True)


def read_file(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def http_call(url, method="GET", headers=None, body=None, timeout=30):
    request = urllib.request.Request(url, data=body, method=method)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def admin_call(op, body=None, params=None):
    """Call the Garage admin API v2 with the bearer token."""
    url = f"{ADMIN_API_URL}/v2/{op}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, raw = http_call(url, "POST" if body is not None else "GET", headers, payload)
    if status == 404:
        return None
    if status < 200 or status >= 300:
        # Admin API error bodies do not contain secrets, but keep them short.
        raise RuntimeError(f"admin call {op} failed: HTTP {status}: {raw[:300]!r}")
    if not raw:
        return {}
    return json.loads(raw)


def wait_for_health():
    deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        status, _ = http_call(f"{ADMIN_API_URL}/health")
        if status == 200:
            log("garage admin API is healthy")
            return
        log(f"waiting for garage health (HTTP {status})")
        time.sleep(5)
    raise RuntimeError("garage did not become healthy in time")


def ensure_buckets(config):
    for alias in config["buckets"]:
        info = admin_call("GetBucketInfo", params={"globalAlias": alias})
        if info is None:
            admin_call("CreateBucket", {"globalAlias": alias})
            log(f"created bucket {alias}")
        else:
            log(f"bucket {alias} already exists ({info.get('id')})")


def ensure_keys(config):
    existing = admin_call("ListKeys") or []
    known_ids = {item.get("id") for item in existing}
    for key_spec in config["keys"]:
        access_key_id = read_file(os.path.join(key_spec["secretDir"], "accessKeyId"))
        if access_key_id in known_ids:
            log(f"key {key_spec['name']} ({access_key_id}) already exists")
            continue
        secret_access_key = read_file(os.path.join(key_spec["secretDir"], "secretAccessKey"))
        admin_call(
            "ImportKey",
            {
                "accessKeyId": access_key_id,
                "secretAccessKey": secret_access_key,
                "name": key_spec["name"],
            },
        )
        # Never echo the response: it may contain the imported secret.
        log(f"imported key {key_spec['name']} ({access_key_id})")


def ensure_permissions(config):
    for key_spec in config["keys"]:
        access_key_id = read_file(os.path.join(key_spec["secretDir"], "accessKeyId"))
        for alias, perms in key_spec["buckets"].items():
            info = admin_call("GetBucketInfo", params={"globalAlias": alias})
            if info is None:
                raise RuntimeError(f"bucket {alias} missing during permission pass")
            granted = {
                entry.get("accessKeyId"): entry.get("permissions", {})
                for entry in info.get("keys", [])
            }
            current = granted.get(access_key_id, {})
            wanted = {perm: True for perm in perms}
            if all(bool(current.get(perm)) for perm in wanted):
                log(f"key {key_spec['name']} already has {sorted(wanted)} on {alias}")
                continue
            admin_call(
                "AllowBucketKey",
                {
                    "bucketId": info["id"],
                    "accessKeyId": access_key_id,
                    "permissions": {
                        "read": bool(wanted.get("read")),
                        "write": bool(wanted.get("write")),
                        "owner": False,
                    },
                },
            )
            log(f"granted {sorted(wanted)} to {key_spec['name']} on {alias}")


# --- SigV4 (path-style) for the S3 lifecycle call ---------------------------

def _sign(key, message):
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method, url, region, access_key, secret_key, payload=b"", query_params=(), amz_date=None):
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    canonical_uri = urllib.parse.quote(parsed.path or "/", safe="/")
    canonical_querystring = "&".join(
        f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
        for k, v in sorted(query_params)
    )
    if amz_date is None:
        amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    datestamp = amz_date[:8]
    payload_hash = hashlib.sha256(payload).hexdigest()
    canonical_headers = (
        f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join(
        [method, canonical_uri, canonical_querystring, canonical_headers, signed_headers, payload_hash]
    )
    credential_scope = f"{datestamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = _sign(
        _sign(_sign(_sign(("AWS4" + secret_key).encode("utf-8"), datestamp), region), "s3"),
        "aws4_request",
    )
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }


def lifecycle_xml(rule):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<LifecycleConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        "<Rule>"
        f"<ID>{rule['ruleId']}</ID>"
        "<Filter><Prefix></Prefix></Filter>"
        "<Status>Enabled</Status>"
        f"<Expiration><Days>{rule['expirationDays']}</Days></Expiration>"
        "<AbortIncompleteMultipartUpload>"
        f"<DaysAfterInitiation>{rule['abortIncompleteMultipartUploadDays']}</DaysAfterInitiation>"
        "</AbortIncompleteMultipartUpload>"
        "</Rule>"
        "</LifecycleConfiguration>"
    ).encode("utf-8")


def ensure_lifecycle(config):
    rule = config["lifecycle"]
    key_spec = next(k for k in config["keys"] if k["name"] == rule["keyName"])
    access_key = read_file(os.path.join(key_spec["secretDir"], "accessKeyId"))
    secret_key = read_file(os.path.join(key_spec["secretDir"], "secretAccessKey"))
    url = f"{S3_ENDPOINT}/{rule['bucket']}"
    body = lifecycle_xml(rule)
    headers = sigv4_headers(
        "PUT", url, S3_REGION, access_key, secret_key,
        payload=body, query_params=[("lifecycle", "")],
    )
    status, raw = http_call(f"{url}?lifecycle", method="PUT", headers=headers, body=body)
    if status not in (200,):
        raise RuntimeError(f"put-bucket-lifecycle failed: HTTP {status}: {raw[:300]!r}")
    status, raw = http_call(
        f"{url}?lifecycle",
        headers=sigv4_headers("GET", url, S3_REGION, access_key, secret_key, query_params=[("lifecycle", "")]),
    )
    if status != 200 or b"payload-expiry" not in raw:
        raise RuntimeError(f"lifecycle verification failed: HTTP {status}")
    log(f"lifecycle rule {rule['ruleId']} applied and verified on {rule['bucket']}")


def main():
    global ADMIN_TOKEN
    config = json.loads(read_file(CONFIG_PATH))
    ADMIN_TOKEN = read_file(ADMIN_TOKEN_PATH)
    wait_for_health()
    ensure_buckets(config)
    ensure_keys(config)
    ensure_permissions(config)
    ensure_lifecycle(config)
    log("bootstrap complete")


if __name__ == "__main__":
    main()
