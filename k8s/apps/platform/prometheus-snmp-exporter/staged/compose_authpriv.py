#!/usr/bin/env python3
"""Add the optional authPriv credential contract to a rendered SNMP overlay.

Usage: compose_authpriv.py INPUT.yaml OUTPUT.yaml
No ServiceMonitor is switched to v3; per-device verification is a separate gate.
The regular overlay requires only the v2c item, so absence of v3 credentials
cannot prevent the approved fallback from starting.
"""
from pathlib import Path
import sys

import yaml


def compose(documents):
    secret = next(d for d in documents if d.get("kind") == "ExternalSecret"
                  and d["metadata"]["name"] == "snmp-exporter-config")
    template = secret["spec"]["target"]["template"]["data"]["snmp.yml"]
    if "lab-v3-authpriv:" in template:
        raise ValueError("authPriv is already composed")
    profile = """  lab-v3-authpriv:
    version: 3
    username: {{ .v3_username | toJson }}
    security_level: authPriv
    password: {{ .v3_auth_password | toJson }}
    auth_protocol: SHA
    priv_protocol: AES
    priv_password: {{ .v3_priv_password | toJson }}
"""
    if template.count("\nmodules:\n") != 1:
        raise ValueError("expected one modules section")
    secret["spec"]["target"]["template"]["data"]["snmp.yml"] = template.replace(
        "\nmodules:\n", "\n" + profile + "modules:\n")
    for key, prop in (("v3_username", "username"), ("v3_auth_password", "auth_password"),
                      ("v3_priv_password", "privacy_password")):
        secret["spec"]["data"].append({"secretKey": key, "remoteRef": {
            "key": "Network SNMP v3 authPriv", "property": prop}})
    return documents


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    docs = [d for d in yaml.safe_load_all(Path(sys.argv[1]).read_text()) if d]
    Path(sys.argv[2]).write_text(yaml.safe_dump_all(compose(docs), sort_keys=False))
