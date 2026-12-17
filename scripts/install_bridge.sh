#!/usr/bin/env bash
# Per-user install, v0.1.0 state migration and rollback for tim-mcp-bridge.
#   scripts/install_bridge.sh install [--bin-dir DIR] [--data-dir DIR]
#                                     [--legacy-data DIR] [--workspace DIR]
#   scripts/install_bridge.sh update [--bin-dir DIR] [--data-dir DIR]
#                                    [--workspace DIR]
#   scripts/install_bridge.sh migrate --legacy-data DIR [--data-dir DIR]
#   scripts/install_bridge.sh rollback [--data-dir DIR]
#   scripts/install_bridge.sh status [--data-dir DIR]
#
# Defaults: launcher ~/.local/bin/tim-mcp-bridge
#           data dir ${XDG_DATA_HOME:-$HOME/.local/share}/tim-mcp-bridge
# Never runs against a live install unless you point it there explicitly.
set -euo pipefail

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
PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "install_bridge: python interpreter not found: $PY" >&2
  exit 1
fi

export PYTHONPATH="$ROOT/tim-mcp-bridge/src${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -m bridge.install "$@"
