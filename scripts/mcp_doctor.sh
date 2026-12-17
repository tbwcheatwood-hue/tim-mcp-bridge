#!/usr/bin/env bash
# One-command health check for the Antigravity + Freebuff + IDE MCP setup.
#   ./scripts/mcp_doctor.sh
# Exit codes: 0 everything healthy, 1 something needs attention.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BRIDGE="$ROOT/tim-mcp-bridge"
fail=0
ok()   { printf '  [ OK ]   %s\n' "$1"; }
bad()  { printf '  [FAIL]   %s\n' "$1"; fail=1; }
info() { printf '  [info]   %s\n' "$1"; }

echo "== Tim MCP setup check =="
echo "bridge repo: $ROOT"
echo "workspace: ${BRIDGE_WORKSPACE:-/home/livingroom/JAWBS}"

echo
echo "-- bridge --"
if [ -x "$BRIDGE/.venv/bin/python" ]; then ok "bridge venv: $BRIDGE/.venv/bin/python"; else bad "bridge venv missing (see tim-mcp-bridge/README.md)"; fi
if [ -x "$ROOT/scripts/run_bridge.sh" ]; then ok "launcher: scripts/run_bridge.sh"; else bad "launcher scripts/run_bridge.sh is not executable"; fi
if selftest=$(cd "$BRIDGE" && "$ROOT/scripts/run_bridge.sh" --selftest 2>/dev/null); then
  tools=$(printf '%s' "$selftest" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["tools"]))' 2>/dev/null || echo "?")
  ok "bridge starts; tools exposed: $tools"
  printf '%s' "$selftest" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("           policy:", json.dumps(d["policy"]))' 2>/dev/null
else
  bad "bridge did not start (run: scripts/run_bridge.sh --selftest)"
fi

echo
echo "-- MCP protocol (real handshake, real calls) --"
if probe=$("$BRIDGE/.venv/bin/python" "$ROOT/scripts/mcp_probe.py" 2>&1); then
  printf '%s\n' "$probe" | grep -E '^\[ OK \] (initialize|tools/list)' | sed 's/^\[ OK \]/  [ OK ]  /'
  info "every probed read-only tool returned live data"
else
  printf '%s\n' "$probe" | grep -E '^\[FAIL\]' | sed 's/^\[FAIL\]/  [FAIL]  /'
  bad "MCP handshake or tool calls failed (run: scripts/mcp_probe.py)"
fi

echo
echo "-- write policy --"
if [ -x "$ROOT/scripts/mcp_write_toggle.sh" ]; then
  "$ROOT/scripts/mcp_write_toggle.sh" status 2>/dev/null | sed 's/^/  /'
else
  info "scripts/mcp_write_toggle.sh missing"
fi

echo
echo "-- IDE backend (127.0.0.1:8787) --"
if health=$(curl -s --max-time 4 http://127.0.0.1:8787/api/health); then
  printf '%s' "$health" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  [ OK ]   IDE up: version", d.get("version"), "mode", d.get("mode"), "bridge_available", d.get("bridge",{}).get("available"))'
else
  bad "IDE backend not answering (start: systemctl --user start tim-mcp-ide)"
fi
if systemctl --user is-enabled tim-mcp-ide.service >/dev/null 2>&1; then
  info "systemd unit enabled: tim-mcp-ide.service ($(systemctl --user is-active tim-mcp-ide.service 2>/dev/null))"
else
  info "systemd unit not enabled (optional; see START_HERE.md)"
fi
if ss -ltn 2>/dev/null | grep -q '127.0.0.1:8787'; then
  ok "IDE bound to loopback only (127.0.0.1:8787)"
else
  info "could not confirm the 8787 bind address"
fi

echo
echo "-- per-user install --"
installed_launcher="${BRIDGE_INSTALLED_LAUNCHER:-$HOME/.local/bin/tim-mcp-bridge}"
if [ -e "$installed_launcher" ]; then
  if [ -x "$installed_launcher" ]; then
    ok "installed launcher: $installed_launcher"
    if BRIDGE_DOCTOR_SKIP_INSTALLED=1 "$installed_launcher" --doctor >/dev/null 2>&1; then
      ok "installed launcher --doctor passed"
    else
      bad "installed launcher --doctor failed ($installed_launcher --doctor)"
    fi
  else
    bad "installed launcher is not executable: $installed_launcher"
  fi
else
  info "no per-user launcher installed (run: scripts/install_bridge.sh install)"
fi

echo
echo "-- Antigravity CLI (agy) --"
AGY_BIN="${AGY_BIN:-$HOME/.gemini/bin/agy}"
if [ -x "$AGY_BIN" ]; then
  ok "agy $("$AGY_BIN" --version 2>/dev/null | head -1)"
  if timeout 60 "$AGY_BIN" mcp list 2>&1 | grep -qE '^tim-bridge[[:space:]]+stdio[[:space:]]+enabled'; then
    ok "Antigravity sees tim-bridge MCP server (enabled)"
  else
    bad "Antigravity has no enabled tim-bridge server (run: $AGY_BIN mcp list)"
  fi
  LAUNCHER="$(cd "$(dirname "$0")" && pwd)/antigravity-bridge"
  if [ -x "$LAUNCHER" ]; then
    ok "launcher: scripts/antigravity-bridge (13 read-only tools pre-approved)"
  else
    bad "scripts/antigravity-bridge is missing or not executable"
  fi
else
  info "Antigravity CLI not installed at $AGY_BIN (optional)"
fi

echo
echo "-- Freebuff --"
if [ -f "$HOME/.agents/mcp.json" ]; then
  if python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$HOME/.agents/mcp.json" 2>/dev/null; then
    ok "Freebuff config parses: ~/.agents/mcp.json"
  else
    bad "~/.agents/mcp.json is not valid JSON"
  fi
else
  bad "~/.agents/mcp.json missing"
fi
if [ -f "$HOME/.freebuff/mcp.json" ]; then
  info "Desktop has approved at least one server (~/.freebuff/mcp.json exists)"
else
  info "Desktop approval not recorded yet: Integrations -> Custom -> Review -> 'Run it and show me its tools'"
fi

echo
echo "-- recent bridge activity --"
DEFAULT_DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/tim-mcp-bridge"
AUDIT_FILE="${BRIDGE_DATA_DIR:-$DEFAULT_DATA_DIR}/bridge_audit.jsonl"
if [ ! -f "$AUDIT_FILE" ] && [ -f "$ROOT/data/bridge_audit.jsonl" ]; then
  AUDIT_FILE="$ROOT/data/bridge_audit.jsonl"
fi
if [ -f "$AUDIT_FILE" ]; then
  tail -3 "$AUDIT_FILE" | sed 's/^/           /'
else
  info "no audit entries yet (nothing has called the bridge)"
fi

echo
if [ "$fail" -eq 0 ]; then
  echo "RESULT: healthy"
else
  echo "RESULT: attention needed (see FAIL lines above)"
fi
exit "$fail"
