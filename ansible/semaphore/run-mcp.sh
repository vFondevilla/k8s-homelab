#!/usr/bin/env bash
# Local MCP client entry point. The adapter is installed as semaphore-mcp==1.0.6.
set -euo pipefail

export SEMAPHORE_URL="${SEMAPHORE_URL:-https://semaphore.apps.fondevilla.io}"
export MCP_TRANSPORT=stdio
token_ref="${SEMAPHORE_MCP_TOKEN_REF:-op://Lab/semaphore-mcp/token}"
SEMAPHORE_API_TOKEN="$(op read "$token_ref")"
export SEMAPHORE_API_TOKEN
unset "${!OP_@}" SEMAPHORE_ADMIN_TOKEN
exec "${SEMAPHORE_MCP_COMMAND:-semaphore-mcp}" --transport stdio
