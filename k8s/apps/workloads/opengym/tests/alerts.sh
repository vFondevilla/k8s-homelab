#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
python3 -c 'import yaml; print(yaml.safe_dump(yaml.safe_load(open("../recovery/alerts.yaml"))["spec"]))' > "$work/rules.yaml"
cp alerts.test.yaml "$work/"
cd "$work"
promtool check rules rules.yaml
promtool test rules alerts.test.yaml
