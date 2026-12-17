#!/usr/bin/env bash
# MCP stdio launcher for Tim's bridge. MCP clients spawn this process directly.
#   scripts/run_bridge.sh            # speak MCP on stdin/stdout
#   scripts/run_bridge.sh --selftest # print the tool surface and policy, no MCP
#   scripts/run_bridge.sh --doctor   # no-write launcher/Python/SDK/state check
#
# Optional project-scoped setup (operator-owned):
#   BRIDGE_PROJECT_CONFIG=/path/to/project.json BRIDGE_READ_ONLY=false \
#     scripts/run_bridge.sh
#
# Keep stdout clean: it carries JSON-RPC frames. Diagnostics go to stderr.
set -euo pipefail

# Resolve the script's real location so launching through a symlink or from
# another working directory still finds the checkout. All paths are quoted so
# checkouts under directories containing spaces work.
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  SOURCE_DIR="$(cd -P -- "$(dirname -- "$SOURCE")" >/dev/null 2>&1 && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in
    /*) ;;
    *) SOURCE="$SOURCE_DIR/$SOURCE" ;;
  esac
done
SCRIPT_DIR="$(cd -P -- "$(dirname -- "$SOURCE")" >/dev/null 2>&1 && pwd)"
ROOT="$(cd -P -- "$SCRIPT_DIR/.." >/dev/null 2>&1 && pwd)"
BRIDGE="$ROOT/tim-mcp-bridge"
PY="$BRIDGE/.venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "tim-bridge: missing $PY" >&2
  echo "  python3 -m venv \"$BRIDGE/.venv\"" >&2
  echo "  \"$BRIDGE/.venv/bin/python\" -m pip install -r \"$BRIDGE/requirements.txt\"" >&2
  exit 1
fi

export PYTHONPATH="$BRIDGE/src${PYTHONPATH:+:$PYTHONPATH}"
if [ -z "${BRIDGE_WORKSPACE:-}" ]; then
  if [ -d /home/livingroom/JAWBS ]; then
    BRIDGE_WORKSPACE=/home/livingroom/JAWBS
  else
    BRIDGE_WORKSPACE="$ROOT"
  fi
fi
export BRIDGE_WORKSPACE
export BRIDGE_DATA_DIR="${BRIDGE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/tim-mcp-bridge}"
export BRIDGE_READ_ONLY="${BRIDGE_READ_ONLY:-true}"
export BRIDGE_KILL_SWITCH="${BRIDGE_KILL_SWITCH:-false}"
export BRIDGE_WRITE_ALLOW="${BRIDGE_WRITE_ALLOW:-mcp-integration-test}"
export PYTHONUNBUFFERED=1

exec "$PY" -m bridge.server "$@"
