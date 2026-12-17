#!/usr/bin/env bash
# Controlled write access for the MCP bridge, scoped to the disposable project.
#
#   scripts/mcp_write_toggle.sh status    # what is in effect right now
#   scripts/mcp_write_toggle.sh prepare   # write the ready-to-use config, still OFF
#   scripts/mcp_write_toggle.sh enable    # turn writes ON  (needs --i-authorize)
#   scripts/mcp_write_toggle.sh disable   # turn writes OFF (always safe)
#
# Writes stay limited to BRIDGE_WRITE_ALLOW (mcp-integration-test) and every
# write still needs approve=true on the individual tool call. Turning this on
# does not widen the path scope and does not touch any other project.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKSPACE="${BRIDGE_WORKSPACE:-/home/livingroom/JAWBS}"
AGENTS="$HOME/.agents/mcp.json"
ANTIGRAVITY="$HOME/.gemini/config/mcp_config.json"
SCOPE="${BRIDGE_WRITE_ALLOW:-mcp-integration-test}"
ACTION="${1:-status}"

stamp() { date +%Y%m%d-%H%M%S; }

show() {
  python3 - "$AGENTS" "$ANTIGRAVITY" "$SCOPE" <<'PY'
import json, sys
agents, antigravity, scope = sys.argv[1:4]
for label, path in (
    ("Freebuff (~/.agents/mcp.json)", agents),
    ("Antigravity (~/.gemini/config/mcp_config.json)", antigravity),
):
    try:
        cfg = json.load(open(path))
    except Exception as exc:
        print(f"{label}: unreadable ({exc.__class__.__name__})")
        continue
    srv = (cfg.get("mcpServers") or {}).get("tim-bridge")
    if not srv:
        print(f"{label}: no tim-bridge entry")
        continue
    env = srv.get("env") or {}
    ro = env.get("BRIDGE_READ_ONLY", "(unset -> bridge default true)")
    allow = env.get("BRIDGE_WRITE_ALLOW", "(unset)")
    state = "READ-ONLY (writes refused)" if str(ro).lower() != "false" else "WRITE ENABLED"
    print(f"{label}: {state}")
    print(f"    BRIDGE_READ_ONLY={ro}  BRIDGE_WRITE_ALLOW={allow}")
PY
  echo
  echo "Effective bridge policy (spawned with the configured environment):"
  BRIDGE_READ_ONLY="${BRIDGE_READ_ONLY:-true}" "$ROOT/scripts/run_bridge.sh" --selftest 2>/dev/null \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); p=d["policy"]; print("    read_only=%s write_allow=%s workspace=%s" % (p["read_only"], p["write_allow"], p["workspace_root"]))'
}

set_read_only() {
  local value="$1"
  python3 - "$AGENTS" "$ANTIGRAVITY" "$SCOPE" "$value" <<'PY'
import json, os, shutil, sys, time
agents, antigravity, scope, value = sys.argv[1:5]
stamp = time.strftime("%Y%m%d-%H%M%S")
for path in (agents, antigravity):
    try:
        cfg = json.load(open(path))
    except Exception as exc:
        print(f"skip {path}: {exc}")
        continue
    srv = (cfg.get("mcpServers") or {}).get("tim-bridge")
    if not srv:
        print(f"skip {path}: no tim-bridge entry")
        continue
    shutil.copyfile(path, f"{path}.bak-{stamp}")
    env = srv.setdefault("env", {})
    env["BRIDGE_READ_ONLY"] = value
    env["BRIDGE_WRITE_ALLOW"] = scope
    with open(path, "w") as handle:
        json.dump(cfg, handle, indent=2)
        handle.write("\n")
    print(f"updated {path} (backup {path}.bak-{stamp})")
PY
}

case "$ACTION" in
  status)
    show
    ;;
  prepare)
    # Guarantee the scope variable is present and correct, writes still OFF.
    set_read_only true
    echo
    echo "Prepared for controlled writes. Writes remain OFF."
    echo "Disposable target: $WORKSPACE/$SCOPE"
    echo "To activate later (explicit authorization required):"
    echo "  ./scripts/mcp_write_toggle.sh enable --i-authorize"
    ;;
  enable)
    if [ "${2:-}" != "--i-authorize" ]; then
      cat >&2 <<EOF
Refusing to enable writes without explicit authorization.

This lets Antigravity and Freebuff create and modify files inside:
  $WORKSPACE/$SCOPE

Re-run with the authorization flag if that is what you want:
  ./scripts/mcp_write_toggle.sh enable --i-authorize
EOF
      exit 3
    fi
    set_read_only false
    echo
    echo "Writes ENABLED, still limited to project: $SCOPE"
    echo "Every write/execute call also needs approve=true."
    echo "Restart Antigravity and Freebuff (quit and reopen) so they re-spawn the bridge."
    echo "Undo with: ./scripts/mcp_write_toggle.sh disable"
    ;;
  disable)
    set_read_only true
    echo
    echo "Writes DISABLED. The bridge is read-only again."
    echo "Restart Antigravity and Freebuff so they re-spawn the bridge."
    ;;
  *)
    echo "usage: $0 {status|prepare|enable --i-authorize|disable}" >&2
    exit 2
    ;;
esac
