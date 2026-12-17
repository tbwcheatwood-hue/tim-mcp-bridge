#!/usr/bin/env bash
# Launch the local MCP IDE backend on 127.0.0.1 (default port 8787).
#   ./scripts/run_ide.sh
# Optional env: IDE_PORT, IDE_WORK_DIR, IDE_READ_ONLY, IDE_KILL_SWITCH,
#               IDE_ACTION_TTL_SECONDS, GEMINI_API_KEY
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "error: $PY not found." >&2
  echo "  uv venv \"$ROOT/.venv\" --python 3.14" >&2
  echo "  uv pip install --python \"$PY\" -r \"$ROOT/requirements-ide.txt\"" >&2
  exit 1
fi

cd "$ROOT"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export IDE_REPO_ROOT="${IDE_REPO_ROOT:-$ROOT}"
if [ -z "${IDE_BRIDGE_DIR:-}" ]; then
  IDE_BRIDGE_DIR="$ROOT/tim-mcp-bridge"
  export IDE_BRIDGE_DIR
fi
exec "$PY" -m ide_server "$@"
