#!/usr/bin/env bash
# MCP stdio launcher for Tim's bridge. MCP clients spawn this process directly.
#   scripts/run_bridge.sh            # speak MCP on stdin/stdout
#   scripts/run_bridge.sh --selftest # print the tool surface and policy, no MCP
#
# Keep stdout clean: it carries JSON-RPC frames. Diagnostics go to stderr.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BRIDGE="$ROOT/tim-mcp-bridge"
PY="$BRIDGE/.venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "tim-bridge: missing $PY" >&2
  echo "  python3 -m venv \"$BRIDGE/.venv\"" >&2
  echo "  \"$BRIDGE/.venv/bin/python\" -m pip install -r \"$BRIDGE/requirements.txt\"" >&2
  exit 1
fi

export PYTHONPATH="$BRIDGE/src${PYTHONPATH:+:$PYTHONPATH}"
export BRIDGE_WORKSPACE="${BRIDGE_WORKSPACE:-$ROOT}"
export BRIDGE_READ_ONLY="${BRIDGE_READ_ONLY:-true}"
export BRIDGE_KILL_SWITCH="${BRIDGE_KILL_SWITCH:-false}"
export BRIDGE_WRITE_ALLOW="${BRIDGE_WRITE_ALLOW:-mcp-integration-test}"
export PYTHONUNBUFFERED=1

exec "$PY" -m bridge.server "$@"
