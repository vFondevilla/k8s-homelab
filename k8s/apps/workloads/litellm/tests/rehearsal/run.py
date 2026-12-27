"""Local Docker rehearsal. No published ports, external DB or Kubernetes client."""

import argparse
import contextlib
import hashlib
import json
import secrets
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
WORKLOADS = HERE.parents[2]
BASE = WORKLOADS / "litellm/base"
OLD = "ghcr.io/berriai/litellm-non_root:v1.96.2@sha256:f106967e9b4d8f43c97c1cc8b4d5ad31cd95f7d37ab5b20a48ff4a609e82da73"
NEW = "ghcr.io/berriai/litellm:v1.115.1@sha256:77a5829661ef3bcf03ba661ce9e59668ceaab6e1d1dc6dc52b14811209c43110"
POSTGRES = "postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
DOCKER = ["docker", "--host=unix:///var/run/docker.sock"]
USER = ["--user", "1000:1000", "--cap-drop=ALL", "--security-opt=no-new-privileges"]
OAUTH = "/var/lib/litellm/chatgpt"


def image_version(image):
    return image.split(":v")[1].split("@")[0]


def docker(*args, data=None):
    process = subprocess.run([*DOCKER, *args], input=data, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if process.returncode:
        # Never include the gateway's environment, HTTP bodies or generated keys.
        lines = process.stdout.strip().splitlines()
        reason = [line for line in lines if line.startswith(("ERROR:", "FAIL:", "FAILED ("))]
        if "/traffic.py" in args or (args[0] == "run" and not reason):
            reason = lines[-1:]
        raise RuntimeError(f"docker {args[0]} failed ({process.returncode}) {' '.join(reason)}")
    return process.stdout.strip()


@contextlib.contextmanager
def container(*args):
    cid = docker("run", "-d", "--log-driver=local", *args).splitlines()[-1]
    try:
        yield cid
    finally:
        docker("rm", "-fv", cid)


def sql(db, database, query):
    return docker("exec", "-i", db, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                  "-U", "postgres", "-d", database, data=query)


def config(path):
    production = yaml.safe_load((BASE / "configmap.yaml").read_text())
    settings = yaml.safe_load(production["data"]["config.yaml"])
    assert settings["general_settings"]["store_prompts_in_spend_logs"] is True
    assert settings["litellm_settings"]["callbacks"] == ["prometheus"]
    assert settings["litellm_settings"]["service_callback"] == ["prometheus_system"]
    assert settings["litellm_settings"]["require_auth_for_metrics_endpoint"] is True
    assert len(settings["model_list"]) == 2
    for port, route in enumerate(settings["model_list"], 9001):
        route["litellm_params"].update(api_base=f"http://127.0.0.1:{port}/v1", api_key="dummy")
    settings["router_settings"] = {"num_retries": 0, "fallbacks": []}
    path.write_text(yaml.safe_dump(settings))
    path.chmod(0o444)


@contextlib.contextmanager
def lab():
    with tempfile.TemporaryDirectory() as work, contextlib.ExitStack() as stack:
        path = Path(work) / "config.yaml"
        config(path)
        volume = docker("volume", "create")
        stack.callback(docker, "volume", "rm", volume)
        docker("run", "--rm", "--network=none", "-v", f"{volume}:{OAUTH}",
               "--entrypoint=sh", POSTGRES, "-c", f"chown 0:1000 {OAUTH} && chmod 2770 {OAUTH}")
        db = stack.enter_context(container(
            "--network=none", "--tmpfs=/var/lib/postgresql/data", "--tmpfs=/backup",
            "-e", "POSTGRES_PASSWORD=temporary-admin", POSTGRES))
        docker("exec", db, "sh", "-ec",
               "for i in $(seq 1 60); do pg_isready -qh 127.0.0.1 && exit 0; sleep 1; done; exit 1")
        sql(db, "postgres", """CREATE ROLE litellm LOGIN PASSWORD 'temporary';
            CREATE DATABASE litellm OWNER litellm;""")
        args = [*USER, "--network", f"container:{db}", "--cpus=2", "--memory=2g",
                "-v", f"{path}:/app/config.yaml:ro", "-v", f"{volume}:{OAUTH}",
                "-v", f"{HERE / 'traffic.py'}:/traffic.py:ro",
                "-e", f"CHATGPT_TOKEN_DIR={OAUTH}", "-e", "CHATGPT_AUTH_FILE=auth.json",
                "-e", "STORE_MODEL_IN_DB=True", "-e", "LITELLM_LOCAL_MODEL_COST_MAP=true",
                "-e", "LITELLM_MASTER_KEY=sk-" + secrets.token_hex(24),
                "-e", "LITELLM_SALT_KEY=sk-" + secrets.token_hex(24)]
        yield db, args


@contextlib.contextmanager
def gateway(args, image, database="litellm"):
    start = time.monotonic()
    url = f"postgresql://litellm:temporary@127.0.0.1:5432/{database}"
    with container(*args, "-e", f"DATABASE_URL={url}", image,
                   "--config", "/app/config.yaml", "--port", "4000") as cid:
        version = image_version(image)
        paths = docker("exec", cid, "python", "/traffic.py", "ready", version)
        print(f"{database} {version} ready in {time.monotonic() - start:.1f}s. {paths}", flush=True)
        yield cid


def migrations(db, database):
    done = sql(db, database, """SELECT migration_name FROM _prisma_migrations
        WHERE finished_at IS NOT NULL AND rolled_back_at IS NULL ORDER BY migration_name""")
    assert sql(db, database, """SELECT count(*) FROM _prisma_migrations
        WHERE finished_at IS NULL AND rolled_back_at IS NULL""") == "0"
    return done.splitlines()


def rows(db, database):
    data = sql(db, database, """SELECT coalesce(json_agg(s), '[]'::json) FROM "LiteLLM_SpendLogs" s""")
    return {r["request_id"]: r for r in json.loads(data)}


def wait_for_indexes(db, cid):
    # The proxy starts accepting traffic before finishing concurrent index builds.
    expected = docker("exec", cid, "python", "-c", """
from litellm_proxy_extras.request_log_indexes import REQUEST_LOG_INDEXES
print(" ".join(i.name for i in REQUEST_LOG_INDEXES))
""").splitlines()[-1].split()
    assert expected
    for _ in range(60):
        indexes = sql(db, "litellm", """SELECT c.relname FROM pg_index i
            JOIN pg_class c ON i.indexrelid = c.oid WHERE i.indisvalid""")
        missing = set(expected) - set(indexes.splitlines())
        if not missing:
            print(f"Verified {len(expected)} request log indexes", flush=True)
            return
        time.sleep(1)
    raise AssertionError(f"Missing or invalid indexes {missing}")


def verify_call(row, call, keys, phase):
    alias, model, case = call["alias"], call["model"], call["case"]
    prefix = call["prefix"]
    error = case in ("error", "plain")
    assert row["api_key"] == hashlib.sha256(keys[alias].encode()).hexdigest()
    assert row["startTime"] <= row["endTime"] and row["spend"] >= 0
    if case == "denied":
        assert row["status"] == "failure" and row["total_tokens"] == 0
    else:
        assert row["model_group"] == model
        assert row["status"] == ("failure" if error else "success"), (alias, model, case)
        assert row["total_tokens"] == row["prompt_tokens"] + row["completion_tokens"] > 0
        if not error and case != "disconnect":
            assert (row["prompt_tokens"], row["completion_tokens"]) == (17, 6)
    codes = {"error": 400, "plain": 400, "denied": 403, "disconnect": 499}
    if case in codes:
        code = row["metadata"]["error_information"]["error_code"]
        assert int(code) == codes[case], (alias, model, case)

    if alias == "control" or phase in ("before", "rollback"):
        request = json.dumps(row["proxy_server_request"])
        assert prefix + "Prompt" in request
        if case != "ask":
            assert prefix + "Result" in request and prefix + "askAnswer" in request
        if case not in ("ask", "tool"):
            assert prefix + "toolAnswer" in request and prefix + case + "Followup" in request
        if not error:
            assert prefix + case + "Answer" in json.dumps(row["response"])
        if case == "plain":
            assert prefix + "Result" in row["metadata"]["error_information"]["error_message"]
    else:
        for field in ("messages", "proxy_server_request", "response"):
            assert not row[field], (case, field)


@dataclass(repr=False)
class Result:
    keys: dict
    stopped: float
    leaks: list


def phase(db, args, image, name, previous=None, database="litellm"):
    print(f"Starting {name}", flush=True)
    before = rows(db, database) if previous else {}
    with gateway(args, image, database) as cid:
        if previous:
            print(f"Stop to ready {time.monotonic() - previous.stopped:.1f}s", flush=True)
        expected = docker("exec", cid, "python", "-c", """
from importlib.metadata import distribution
path = distribution("litellm-proxy-extras").locate_file("litellm_proxy_extras/migrations")
print("\\n".join(sorted(f.parent.name for f in path.glob("*/migration.sql"))))
""")
        applied = migrations(db, database)
        assert applied and applied == expected.splitlines(), "migration history does not match image"
        print(f"{len(applied)} migrations. Sending synthetic traffic", flush=True)
        result = json.loads(docker("exec", "-i", cid, "python", "/traffic.py", name,
                                   data=json.dumps(previous.keys if previous else None)))
        calls = result["calls"]
        if image == NEW:
            wait_for_indexes(db, cid)
        for _ in range(60):
            if len(rows(db, database)) >= len(before) + len(calls):
                break
            time.sleep(1)
        stopped = time.monotonic()
        docker("stop", "-t", "30", cid)
        logs = docker("logs", cid)
    current = rows(db, database)
    for request_id, old in before.items():
        for field in ("api_key", "status", "total_tokens", "model_group", "response"):
            assert old[field] == current[request_id][field], f"pre-existing {field} changed"
    fresh = [current[k] for k in current.keys() - before.keys()]
    assert len(fresh) == len(calls), (name, len(fresh), len(calls))
    assert len(calls) == (29 if image == NEW else 8)
    matched = {}
    for call in calls:
        if call["case"] == "denied":
            # A pre-routing 403 has no x-litellm-call-id response header.
            row, = [r for r in fresh if r["model"] == call["model"]]
        elif image == NEW:
            assert call["call_id"]
            row, = [r for r in fresh if r["litellm_call_id"] == call["call_id"]]
        else:
            # 1.96 has no litellm_call_id column. Both keys store the answer.
            marker = call["prefix"] + call["case"] + "Answer"
            row, = [r for r in fresh if marker in json.dumps(r["response"])]
        verify_call(row, call, result["keys"], name)
        matched[row["request_id"]] = call
    assert len(matched) == len(calls)
    print(f"{name} verified {len(fresh)} spend rows, both routes and authenticated metrics", flush=True)
    leaks = check_privacy(db, matched, fresh, logs) if image == NEW else []
    return Result(result["keys"], stopped, leaks)


def check_privacy(db, matched, fresh, logs):
    private = {c["prefix"] for c in matched.values() if c["alias"] == "investigation"}
    control = {c["prefix"] for c in matched.values() if c["alias"] == "control"}
    assert len(private) == 3 and len(control) == 2 and private.isdisjoint(control)
    leaks = []
    for row in fresh:
        call = matched[row["request_id"]]
        if call["alias"] == "investigation":
            assert not any(p in json.dumps(row) for p in control)
        for field, value in row.items():
            if not any(p in json.dumps(value) for p in private):
                continue
            if field == "metadata":
                error = value.get("error_information") or {}
                if any(p in str(error.get("error_message")) for p in private):
                    field += ".error_information.error_message"
            leaks.append(f"{call['model']} {call['case']} spend.{field}")
    dump = docker("exec", db, "pg_dump", "--data-only", "-U", "postgres", "litellm")
    assert all(p in dump for p in control), "control absent from database scan"
    for surface, data in [("database", dump), ("gateway", logs), ("postgres", docker("logs", db))]:
        hits = sum(p in data for p in private)
        if hits:
            leaks.append(f"{surface} ({hits} investigation markers)")
    print("Privacy FAIL " + ", ".join(leaks) if leaks else "Privacy PASS", flush=True)
    return leaks


def rehearse():
    with lab() as (db, args):
        previous = phase(db, args, OLD, "before")
        history = migrations(db, "litellm")
        original = rows(db, "litellm")
        docker("exec", db, "pg_dump", "-Fc", "-U", "postgres", "-f", "/backup/before.dump", "litellm")
        try:
            previous = phase(db, args, NEW, "stock", previous)
            stock_leaks = previous.leaks
            sql(db, "litellm", (HERE / "error_metadata.sql").read_text())
            previous = phase(db, [*args, "-e", "LITELLM_LOG=CRITICAL"], NEW, "guarded", previous)
            assert not previous.leaks, "guarded experiment failed"
        finally:
            sql(db, "postgres", "CREATE DATABASE restored OWNER litellm")
            docker("exec", db, "pg_restore", "--exit-on-error", "-U", "postgres",
                   "-d", "restored", "/backup/before.dump")
            assert migrations(db, "restored") == history and rows(db, "restored") == original
            phase(db, args, OLD, "rollback", previous, "restored")
        if stock_leaks:
            print("BLOCKED. The unmodified candidate leaked investigation content. Rollback verified.")
            raise SystemExit(2)


def contracts():
    # Mount only test components. The DB rehearsal never loads either callback.
    callbacks = [("litellm", "canary_otel_callback"), ("llm-payloads", "litellm_runtime")]
    suites = callbacks + [("llm-payloads", "payload_contract"),
                          ("app-instrumentation", "litellm_runtime"),
                          ("app-instrumentation", "app_telemetry"),
                          ("app-instrumentation", "trace_delivery")]
    adapter = "llm-payloads/staged/litellm-integration/llm_payload_capture.py"
    with tempfile.TemporaryDirectory() as work:
        for component in {name for name, _ in suites}:
            shutil.copytree(WORKLOADS / component, Path(work) / component)
        Path(work).chmod(0o755)
        for patch, path in [("canary", "litellm/canary/litellm_canary_otel.py"), ("payload", adapter)]:
            subprocess.run(["patch", "--batch", "--fuzz=0", str(Path(work) / path),
                            "-i", str(HERE / f"{patch}.patch")], check=True)
        for image, tests in [(OLD, callbacks), (NEW, suites)]:
            for component, test in tests:
                print(f"{image_version(image)} {component} {test}", flush=True)
                output = docker("run", "--rm", "--network=none", "--log-driver=none", *USER,
                                "-v", f"{work}:/suite:ro", "-e", "LITELLM_LOCAL_MODEL_COST_MAP=true",
                                "-e", f"LLM_PAYLOAD_ADAPTER_PATH=/suite/{adapter}",
                                "-e", f"LITELLM_REHEARSAL_VERSION={image_version(image)}",
                                "--entrypoint=python", image, "-m", "unittest", "discover",
                                "-s", f"/suite/{component}/tests", "-p", f"test_{test}.py")
                print(output.split("-" * 70)[-1].strip())
                assert "Ran 0 tests" not in output and "skipped=" not in output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sudo", action="store_true", help="use sudo -n for the local Docker socket")
    parser.add_argument("--contracts", action="store_true", help="run only the separate callback suites")
    options = parser.parse_args()
    if options.sudo:
        DOCKER[:0] = ["sudo", "-n"]
    if not __debug__:
        raise SystemExit("Rehearsal requires Python assertions")
    if options.contracts:
        contracts()
    else:
        rehearse()
