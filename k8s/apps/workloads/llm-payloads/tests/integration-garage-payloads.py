"""Disposable Garage v2.6.0 integration checks for the VFO-73 payload path.

Run with GARAGE_BINARY=/absolute/path/to/garage (pinned v2.6.0). Binds only
loopback, uses temporary directories, fake credentials and synthetic content,
and never touches the lab's Garage, NAS or Kubernetes.

Covers: real S3 writer upload with opaque keys and integrity metadata, real
reader round-trip (large content), auth denial, traversal denial, not-found,
expiry enforced while bytes still exist, forged capture time, integrity
failure, and reader-key write denial. Seven-day physical lifecycle cleanup is
NOT exercised here (elapsed-time test); it is a live gate.
"""

import hashlib
import importlib.util
import json
import os
import pathlib
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[5]
COMPONENT = ROOT / "k8s" / "apps" / "workloads" / "llm-payloads"
BINARY = os.environ["GARAGE_BINARY"]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ClientError

    writer = load_module("llm_payload_capture",
                         COMPONENT / "staged" / "litellm-integration" / "llm_payload_capture.py")

    tmp = tempfile.TemporaryDirectory(prefix="garage-vfo73-")
    base = pathlib.Path(tmp.name)
    rpc, s3port, web, admin = (free_port() for _ in range(4))
    rpc_secret = secrets.token_hex(32)
    (base / "garage.toml").write_text(f"""
metadata_dir = "{base}/meta"
data_dir = "{base}/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:{rpc}"
rpc_public_addr = "127.0.0.1:{rpc}"
rpc_secret = "{rpc_secret}"
[s3_api]
api_bind_addr = "127.0.0.1:{s3port}"
s3_region = "us-east-1"
root_domain = ".s3.localhost"
[s3_web]
bind_addr = "127.0.0.1:{web}"
root_domain = ".web.localhost"
[admin]
api_bind_addr = "127.0.0.1:{admin}"
metrics_token = "{secrets.token_hex(32)}"
""")
    proc = subprocess.Popen([BINARY, "-c", str(base / "garage.toml"), "server", "--single-node"],
                            stdout=(base / "garage.log").open("w"), stderr=subprocess.STDOUT)
    failures = []

    def check(label, condition):
        print(("PASS " if condition else "FAIL ") + label)
        if not condition:
            failures.append(label)

    try:
        endpoint = f"http://127.0.0.1:{s3port}"
        deadline = time.time() + 40
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("garage exited: " + (base / "garage.log").read_text()[-2000:])
            try:
                with urllib.request.urlopen(endpoint, timeout=1):
                    break
            except urllib.error.HTTPError:
                break  # any HTTP response means the S3 port is live
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("garage S3 port never answered")

        def garage_cli(*args):
            return subprocess.check_output([BINARY, "-c", str(base / "garage.toml"), *args],
                                           text=True, stderr=subprocess.DEVNULL)

        garage_cli("bucket", "create", "llm-payloads")

        def create_key(name):
            out = garage_cli("key", "create", name)
            pairs = {}
            for line in out.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    pairs[k.strip().lower()] = v.strip()
            ak = pairs.get("key id") or pairs.get("access key id")
            sk = pairs.get("secret key") or pairs.get("secret access key")
            if not ak or not sk:
                raise RuntimeError("unrecognized key-create output; credentials suppressed")
            return ak, sk

        writer_ak, writer_sk = create_key("vfo73-writer")
        reader_ak, reader_sk = create_key("vfo73-reader")
        garage_cli("bucket", "allow", "--read", "--write", "llm-payloads", "--key", "vfo73-writer")
        garage_cli("bucket", "allow", "--read", "llm-payloads", "--key", "vfo73-reader")

        boto_cfg = BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"},
                              retries={"max_attempts": 1, "total_max_attempts": 1})

        # --- writer path against real Garage -------------------------------
        config = writer.CaptureConfig(env={
            "LLM_PAYLOAD_CAPTURE_ENABLED": "true",
            "LLM_PAYLOAD_S3_ENDPOINT": endpoint,
            "LLM_PAYLOAD_S3_ACCESS_KEY_ID": writer_ak,
            "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY": writer_sk,
            "LLM_PAYLOAD_S3_BUCKET": "llm-payloads",
        })
        core = writer.CaptureCore(config, uploader=writer.make_boto3_uploader(config))
        big_prompt = "long-prompt-" + ("a" * 400_000)
        kwargs = {
            "model": "local/test", "stream": True, "litellm_call_id": "call-real-1",
            "messages": [{"role": "user", "content": big_prompt},
                         {"role": "user", "content": "hi", "api_key": "fake-provider-key-999"}],
            "api_key": "fake-provider-key-999",
            "litellm_params": {"metadata": {"request_id": "req-real",
                                            "headers": {"Authorization": "Bearer " + secrets.token_urlsafe(24)}}},
        }
        response = {"id": "resp-1", "choices": [{"message": {"content": "hello",
                      "tool_calls": [{"id": "tc-real", "type": "function"}]}}]}
        status, payload_id = core.submit(writer.build_payload(
            kwargs, response, source={"service.name": "test"}))
        check("writer submit queued", status == "queued")
        deadline = time.time() + 20
        while time.time() < deadline and core.counters.get("uploaded", 0) == 0:
            time.sleep(0.05)
        check("real S3 upload completed", core.counters.get("uploaded", 0) == 1)

        writer_client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                                     aws_access_key_id=writer_ak, aws_secret_access_key=writer_sk,
                                     config=boto_cfg)
        head = writer_client.head_object(Bucket="llm-payloads", Key=f"{payload_id}.json")
        check("opaque immutable key shape", payload_id.isalnum() and len(payload_id) == 32)
        check("integrity metadata present",
              head["Metadata"].get("sha256") and head["Metadata"].get("schema-version") == "1")
        stored = json.loads(writer_client.get_object(Bucket="llm-payloads",
                                                     Key=f"{payload_id}.json")["Body"].read())
        check("full prompt round-trips", stored["request"]["messages"][0]["content"] == big_prompt)
        check("credential header redacted",
              stored["request"]["received_headers"]["Authorization"] == writer.REDACTED)
        check("credential field redacted",
              "fake-provider-key-999" not in json.dumps(stored))
        check("tool call correlated", stored["correlation"]["tool_call_ids"] == ["tc-real"])

        # --- reader against real Garage ------------------------------------
        reader_mod = load_module("payload_reader", COMPONENT / "base" / "payload_reader.py")
        token = secrets.token_hex(24)
        reader_port = free_port()
        reader_proc = subprocess.Popen(
            [sys.executable, "-I", str(COMPONENT / "base" / "payload_reader.py")],
            env={**os.environ,
                 "PAYLOAD_READER_TOKEN": token,
                 "PAYLOAD_READER_PORT": str(reader_port),
                 "GARAGE_S3_ENDPOINT": endpoint,
                 "GARAGE_S3_BUCKET": "llm-payloads",
                 "S3_ACCESS_KEY_ID": reader_ak,
                 "S3_SECRET_ACCESS_KEY": reader_sk,
                 "PAYLOAD_RETENTION_SECONDS": "3"},
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        base_url = f"http://127.0.0.1:{reader_port}"
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base_url + "/healthz", timeout=1):
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("reader never became healthy")

        def reader_get(path, tok=token):
            req = urllib.request.Request(base_url + path)
            if tok:
                req.add_header("Authorization", "Bearer " + tok)
            try:
                with urllib.request.urlopen(req, timeout=10) as response:
                    return response.status, response.read()
                # unreachable
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()

        code, body = reader_get("/payloads/" + payload_id)
        check("reader serves real object (200)", code == 200 and json.loads(body)["payload_id"] == payload_id)
        code, _ = reader_get("/payloads/" + payload_id, tok="wrong")
        check("reader denies wrong token (401)", code == 401)
        code, _ = reader_get("/payloads/..%2f..%2fetc")
        check("reader denies traversal (400)", code == 400)
        code, _ = reader_get("/payloads/" + "9" * 32)
        check("reader unknown id (404)", code == 404)

        # forged capture time: valid sha, future captured_at
        forged = json.dumps({"schema_version": 1, "payload_id": "a1" * 16,
                             "captured_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")}).encode()
        forged_id = "a1" * 16
        writer_client.put_object(Bucket="llm-payloads", Key=f"{forged_id}.json", Body=forged,
                                 Metadata={"schema-version": "1", "payload-id": forged_id,
                                           "sha256": hashlib.sha256(forged).hexdigest()})
        code, _ = reader_get("/payloads/" + forged_id)
        check("forged capture time rejected (400)", code == 400)

        # integrity mismatch
        bad_id = "b2" * 16
        writer_client.put_object(Bucket="llm-payloads", Key=f"{bad_id}.json", Body=b'{"x":1}',
                                 Metadata={"schema-version": "1", "payload-id": bad_id,
                                           "sha256": "0" * 64})
        code, _ = reader_get("/payloads/" + bad_id)
        check("integrity mismatch rejected (400)", code == 400)

        # expiry enforced while bytes still physically exist
        deadline = time.time() + 10
        while time.time() < deadline:
            code, _ = reader_get("/payloads/" + payload_id)
            if code == 410:
                break
            time.sleep(0.5)
        check("expiry enforced after retention window (410)", code == 410)
        try:
            writer_client.head_object(Bucket="llm-payloads", Key=f"{payload_id}.json")
            still_there = True
        except ClientError:
            still_there = False
        check("expired bytes may still exist (access denied anyway)", still_there)

        # reader key cannot write
        reader_client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                                     aws_access_key_id=reader_ak, aws_secret_access_key=reader_sk,
                                     config=boto_cfg)
        try:
            reader_client.put_object(Bucket="llm-payloads", Key="nope.json", Body=b"x")
            denied = False
        except ClientError as exc:
            denied = exc.response["Error"]["Code"] in ("AccessDenied", "Forbidden")
        check("reader key write denied by Garage", denied)
        try:
            reader_client.list_objects_v2(Bucket="loki-chunks")
            cross_denied = False
        except ClientError as exc:
            cross_denied = exc.response["Error"]["Code"] in ("AccessDenied", "NoSuchBucket", "Forbidden")
        check("reader key cross-bucket denied", cross_denied)

        reader_proc.terminate()
        reader_proc.wait(timeout=10)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        tmp.cleanup()

    if failures:
        print(f"{len(failures)} FAILURES: {failures}")
        sys.exit(1)
    print("all disposable Garage v2.6.0 payload checks passed")


if __name__ == "__main__":
    main()
