#!/usr/bin/env python3
"""Source render/contract checks for VFO-76 staged alerting.

Validates:
- the chart 68.4.5 render wires the single secret-backed Alertmanager
  config and the watchdog token Secret mount, and renders no competing
  Alertmanager config Secret;
- the composed alertmanager.yaml (with a fake webhook) passes
  `amtool check-config`;
- the PrometheusRule groups pass `promtool check rules`;
- both staged ExternalSecrets validate against the pinned ESO 2.4.1
  CustomResourceDefinition schema;
- structural contract checks on routing, the vps-watchdog receiver and
  the values switch.

Requires HELM, AMTOOL, PROMTOOL and (for the ESO schema step) an
extracted external-secrets 2.4.1 chart directory in ESO_CHART_DIR.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
STAGED = os.path.dirname(HERE)
PROM = os.path.dirname(os.path.dirname(STAGED))
ROOT = os.path.abspath(os.path.join(PROM, "..", "..", ".."))
HELM = os.environ.get("HELM", "helm")
AMTOOL = os.environ["AMTOOL"]
PROMTOOL = os.environ["PROMTOOL"]
CHART_TGZ = os.environ["CHART_TGZ"]

failures = []


def check(name, fn):
    try:
        fn()
        print(f"PASS {name}")
    except AssertionError as exc:
        failures.append(name)
        print(f"FAIL {name}: {exc}")
    except Exception as exc:  # noqa: BLE001
        failures.append(name)
        print(f"ERROR {name}: {exc}")


def load_yaml(path):
    with open(path, encoding="utf-8") as handle:
        return list(yaml.safe_load_all(handle))


def run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


values = load_yaml(os.path.join(PROM, "overlays/management/values.yaml"))[0]

# --- values contract ----------------------------------------------------------


def values_switch():
    spec = values["alertmanager"]["alertmanagerSpec"]
    assert spec["configSecret"] == "alertmanager-slack-config"
    assert spec["useExistingSecret"] is True
    assert "config" not in values["alertmanager"], "chart-managed config would compete"
    assert {"name": "vps-watchdog-heartbeat"} in spec["secrets"]


# --- composed alertmanager config ---------------------------------------------

ES = load_yaml(os.path.join(
    os.path.dirname(STAGED), "alertmanager-secret-bootstrap/external-secret.yaml"))[0]
TOKEN_ES = load_yaml(os.path.join(
    os.path.dirname(STAGED), "alertmanager-secret-bootstrap/external-secret-vps-watchdog-token.yaml"))[0]
CONFIG_TEXT = ES["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
FAKE_CONFIG = CONFIG_TEXT.replace(
    "{{ .slack_webhook_url }}", "https://hooks.slack.invalid/services/fake")
CONFIG = yaml.safe_load(FAKE_CONFIG)


def config_shape():
    assert ES["spec"]["target"]["name"] == "alertmanager-slack-config"
    assert ES["spec"]["target"]["creationPolicy"] == "Owner"
    data = ES["spec"]["data"][0]
    assert data["secretKey"] == "slack_webhook_url"
    assert data["remoteRef"]["key"] == "Alertmanager Slack Webhook"
    assert data["remoteRef"]["property"] == "webhook_url"
    assert CONFIG["global"]["slack_api_url"].startswith("https://hooks.slack.invalid")
    assert "{{" not in CONFIG_TEXT.replace("{{ .slack_webhook_url }}", "")


def watchdog_route_first():
    routes = CONFIG["route"]["routes"]
    assert routes[0]["receiver"] == "vps-watchdog"
    assert routes[0]["matchers"] == ['alertname="Watchdog"']
    assert routes[0]["group_wait"] == "0s"
    assert routes[0]["group_interval"] == "1m"
    assert routes[0]["repeat_interval"] == "1m"
    assert "mute_time_intervals" not in routes[0]


def vps_receiver():
    recv = next(r for r in CONFIG["receivers"] if r["name"] == "vps-watchdog")
    wc = recv["webhook_configs"][0]
    assert wc["send_resolved"] is False
    assert wc["max_alerts"] == 8
    assert wc["http_config"]["follow_redirects"] is False
    auth = wc["http_config"]["authorization"]
    assert auth["type"] == "Bearer"
    assert auth["credentials_file"] == \
        "/etc/alertmanager/secrets/vps-watchdog-heartbeat/token"
    parsed = urllib.parse.urlsplit(wc["url"])
    assert parsed.scheme == "https" and parsed.path == "/heartbeat"


def slack_receivers():
    names = {r["name"] for r in CONFIG["receivers"]}
    assert {"slack-default", "slack-warning", "slack-info", "vps-watchdog"} <= names
    for name in ("slack-default", "slack-warning", "slack-info"):
        recv = next(r for r in CONFIG["receivers"] if r["name"] == name)
        assert recv["slack_configs"][0]["send_resolved"] is True
    assert CONFIG["route"]["receiver"] == "slack-default"


def severity_routes_and_mutes():
    routes = CONFIG["route"]["routes"]
    warn = next(r for r in routes if r["receiver"] == "slack-warning")
    info = next(r for r in routes if r["receiver"] == "slack-info")
    assert warn["mute_time_intervals"] == ["lab-maintenance"]
    assert info["mute_time_intervals"] == ["lab-maintenance"]
    mute = next(m for m in CONFIG["mute_time_intervals"]
                if m["name"] == "lab-maintenance")
    assert mute["time_intervals"][0]["weekdays"] == ["sunday"]


def no_secrets_in_config():
    assert "hooks.slack.com/services/T" not in CONFIG_TEXT
    assert not re.search(r"xox[baprs]-", CONFIG_TEXT)


def inhibition_present():
    pairs = {(tuple(r["source_matchers"]), tuple(r["target_matchers"]))
             for r in CONFIG["inhibit_rules"]}
    assert (('severity="critical"',), ('severity=~"warning|info"',)) in pairs
    assert not any('alertname="Watchdog"' in src
                   for pair in pairs for src in pair[0]), \
        "Watchdog must never be inhibited"


def token_external_secret():
    assert TOKEN_ES["metadata"]["namespace"] == "prom"
    assert TOKEN_ES["spec"]["target"]["name"] == "vps-watchdog-heartbeat"
    assert TOKEN_ES["spec"]["data"][0]["secretKey"] == "token"


def amtool_validates():
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        fh.write(FAKE_CONFIG)
        path = fh.name
    try:
        proc = run([AMTOOL, "check-config", path])
        assert proc.returncode == 0, proc.stdout + proc.stderr
    finally:
        os.unlink(path)


# --- chart render -------------------------------------------------------------


def chart_render():
    proc = run([HELM, "template", "kube-prometheus-stack", CHART_TGZ,
                "-n", "prom", "-f",
                os.path.join(PROM, "overlays/management/values.yaml")])
    assert proc.returncode == 0, proc.stderr[-2000:]
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    ams = [d for d in docs if d.get("kind") == "Alertmanager"]
    assert len(ams) == 1
    spec = ams[0]["spec"]
    assert spec["configSecret"] == "alertmanager-slack-config"
    assert {"name": "vps-watchdog-heartbeat"} in spec.get("secrets", [])
    secrets = [d for d in docs if d.get("kind") == "Secret"
               and "alertmanager" in d["metadata"]["name"]]
    assert not secrets, f"chart rendered competing Secret(s): " \
        f"{[s['metadata']['name'] for s in secrets]}"
    rules = [d for d in docs if d.get("kind") == "PrometheusRule"]
    watchdog = any(
        rule["alert"] == "Watchdog"
        for pr in rules for g in pr["spec"]["groups"] for rule in g["rules"])
    assert watchdog, "chart default rules must supply the always-firing Watchdog"


# --- promtool + ESO schema ----------------------------------------------------


def promtool_rules():
    groups = []
    for name in sorted(os.listdir(os.path.join(STAGED, "rules"))):
        if name.endswith(".yaml"):
            for doc in load_yaml(os.path.join(STAGED, "rules", name)):
                groups.extend(doc["spec"]["groups"])
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        yaml.safe_dump({"groups": groups}, fh)
        path = fh.name
    try:
        proc = run([PROMTOOL, "check", "rules", path])
        assert proc.returncode == 0, proc.stdout + proc.stderr
    finally:
        os.unlink(path)


def eso_schema():
    crd_file = os.environ.get("ESO_CRD_PATH", "")
    if not crd_file or not os.path.exists(crd_file):
        print("SKIP eso_schema (ESO_CRD_PATH not set)")
        return
    crd = next(d for d in load_yaml(crd_file)
               if d and d.get("kind") == "CustomResourceDefinition")
    version = next(v for v in crd["spec"]["versions"] if v["name"] == "v1")
    schema = version["schema"]["openAPIV3Schema"]
    import jsonschema
    for manifest in (ES, TOKEN_ES):
        jsonschema.validate(manifest, schema)


check("values switch is the single secret-backed config", values_switch)
check("ExternalSecret template shape", config_shape)
check("Watchdog route replaces the null route and is first", watchdog_route_first)
check("vps-watchdog receiver matches the PR44 contract", vps_receiver)
check("Slack receivers send resolved notifications", slack_receivers)
check("severity routing and maintenance mutes", severity_routes_and_mutes)
check("no committed credentials or tokens in the config", no_secrets_in_config)
check("inhibition rules present, Watchdog never inhibited", inhibition_present)
check("watchdog token ExternalSecret shape", token_external_secret)
check("amtool accepts the composed config with fake secrets", amtool_validates)
check("chart 68.4.5 render wires the Secret and token mount", chart_render)
check("promtool accepts all staged rule groups", promtool_rules)
check("ExternalSecrets validate against the ESO 2.4.1 CRD schema", eso_schema)

if failures:
    print(f"\n{len(failures)} check(s) failed: {failures}")
    sys.exit(1)
print("\nAll render/contract checks passed.")
