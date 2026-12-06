#!/usr/bin/env bash
# Render every host profile through the role template and validate each
# with the pinned Alloy binary. No host is contacted.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROLE=$(dirname "$HERE")
ALLOY=${ALLOY_BIN:-/tmp/vfo68-tools/alloy/alloy-linux-amd64}
ANSIBLE=${ANSIBLE:-ansible}
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

for profile in llm01 gx10 vps disabled loopback; do
  "$ANSIBLE" localhost -c local \
    -e "@$ROLE/defaults/main.yml" \
    -e "@$HERE/fixtures/$profile.yml" \
    -m ansible.builtin.template \
    -a "src=$ROLE/templates/config.alloy.j2 dest=$OUT/$profile.alloy mode=0644" >/dev/null
  "$ALLOY" fmt "$OUT/$profile.alloy" >/dev/null
  "$ALLOY" validate "$OUT/$profile.alloy"
  # Secret hygiene: the credential value must never appear in the config.
  if grep -q 'ZmFrZTpmYWtl\|Zm9vOmJhcg' "$OUT/$profile.alloy"; then
    echo "FAIL: credential material present in rendered config for $profile" >&2
    exit 1
  fi
  echo "OK: $profile"
done
echo "All profiles rendered and validated with Alloy $("$ALLOY" --version | head -1 | awk '{print $3}')."
