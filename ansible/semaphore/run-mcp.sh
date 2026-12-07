#!/usr/bin/env bash
# Launch the pinned cloin/semaphore-mcp adapter (v1.0.6) over local stdio with
# the task-runner project identity.
#
# The task-runner API token is fetched from 1Password at launch and exported
# only into this process tree: it never lives in the MCP client configuration,
# in Git, or in shell history. Point an MCP client at this script, e.g.:
#
#   {"mcpServers": {"semaphore": {"command": "/abs/path/ansible/semaphore/run-mcp.sh"}}}
#
# Prerequisites: `op` signed in to the vault, and the adapter installed with
# pip install semaphore-mcp==1.0.6 (version pinned by catalog.yml).
set -euo pipefail

VAULT="${SEMAPHORE_OP_VAULT:-Lab}"
ITEM="${SEMAPHORE_OP_ITEM:-Semaphore UI}"
TOKEN_FIELD="${SEMAPHORE_OP_TOKEN_FIELD:-mcp api token}"
URL="${SEMAPHORE_URL:-https://semaphore.apps.fondevilla.io}"
ADAPTER="${SEMAPHORE_MCP_COMMAND:-semaphore-mcp}"

if ! command -v op >/dev/null 2>&1; then
    echo "run-mcp.sh: the 1Password CLI (op) is required" >&2
    exit 1
fi
if ! command -v "$ADAPTER" >/dev/null 2>&1; then
    echo "run-mcp.sh: $ADAPTER not found; install it with: pip install semaphore-mcp==1.0.6" >&2
    exit 1
fi

token="$(op item get "$ITEM" --vault "$VAULT" --format json | python3 -c '
import json, sys
item = json.load(sys.stdin)
field = next((f for f in item.get("fields", []) if f.get("label") == sys.argv[1]), None)
print(field["value"] if field and field.get("value") else "", end="")
' "$TOKEN_FIELD")"

if [ -z "$token" ]; then
    echo "run-mcp.sh: 1Password field '$TOKEN_FIELD' is empty in item '$ITEM' (vault '$VAULT');" >&2
    echo "run-mcp.sh: run ansible/semaphore/provision.py first to mint the task-runner token." >&2
    exit 1
fi

export SEMAPHORE_URL="$URL"
export SEMAPHORE_API_TOKEN="$token"
export MCP_TRANSPORT=stdio

exec "$ADAPTER" --transport stdio
