#!/usr/bin/env python3
"""Render the PR39 proxy ConfigMap with authenticated source admission.

Reads a dependency checkout; writes YAML to stdout only. It never mutates that
checkout or applies resources. Pair with the additive egress policy here.
"""
from pathlib import Path
import argparse
import re
import sys
import yaml

HERE = Path(__file__).resolve().parent


def compose(config):
    replacement = (HERE / 'nginx-source-routing.conf').read_text()
    config, count = re.subn(r"(?m)^[ \t]*log_format source .*?;\n", '', config, flags=re.S)
    if count != 1:
        raise ValueError('Expected exactly one PR39 source log format')
    anchor = '    http {\n'
    # YAML extraction removes the ConfigMap block's outer indentation.
    if anchor not in config:
        anchor = 'http {\n'
    if config.count(anchor) != 1:
        raise ValueError('Expected the PR39 http block')
    config = config.replace(anchor, anchor + '\n' + replacement + '\n', 1)
    old = 'proxy_pass http://alloy-otlp-gateway.alloy.svc.cluster.local:4318;'
    if config.count(old) != 3:
        raise ValueError('Expected exactly three original PR39 OTLP routes')
    # Header setting occurs in the proxy content handler after Basic auth.
    # Defining any proxy_set_header in this location overrides inheritance,
    # so strip Authorization explicitly at both hops.
    config = config.replace(old, '''proxy_set_header Authorization "";
      proxy_set_header X-Verified-Telemetry-Source $remote_user;
      proxy_hide_header X-Telemetry-Rate-Status;
      proxy_pass http://otlp_admission;''')
    return config


def configmap(access_component):
    doc = yaml.safe_load((Path(access_component) / 'base/configmap-proxy.yaml').read_text())
    doc['data']['nginx.conf'] = compose(doc['data']['nginx.conf'])
    return doc


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('access_component', type=Path)
    args = parser.parse_args()
    yaml.safe_dump(configmap(args.access_component), sys.stdout, sort_keys=False)
