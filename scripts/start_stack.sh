#!/usr/bin/env bash
# One-command start / stop / status for the local MCP stack.
#
#   scripts/start_stack.sh          # start what needs starting, then health-check
#   scripts/start_stack.sh status   # health-check only (same as mcp_doctor.sh)
#   scripts/start_stack.sh stop     # stop the IDE backend (the only daemon)
#
# The bridge is an MCP stdio server: Antigravity and Freebuff spawn it per session and
# it exits with the client. There is no bridge daemon to start or stop here, and
# starting one would only confuse the clients.
#
# Exit codes: 0 healthy, 1 something is not healthy, 3 could not start.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT="tim-mcp-ide.service"
HEALTH="http://127.0.0.1:8787/api/health"
ACTION="${1:-up}"

say()  { printf '%s\n' "$*"; }
fail() { printf '[FAIL] %s\n' "$*" >&2; }

ide_healthy() {
  curl -sf --max-time 4 "$HEALTH" >/dev/null 2>&1
}

wait_for_ide() {
  for _ in $(seq 1 30); do
    if ide_healthy; then
      return 0
    fi
    sleep 0.5
  done
  return 1
}

start_ide() {
  if ide_healthy; then
    say "IDE backend already running on 127.0.0.1:8787 (reusing it, no second copy)"
    return 0
  fi

  # Something else holding the port would make systemd fail confusingly.
  if ss -ltn 2>/dev/null | grep -q '127\.0\.0\.1:8787 '; then
    fail "port 8787 is in use, but /api/health does not answer."
    say "Find the holder: ss -ltnp | grep 8787" >&2
    return 3
  fi

  say "Starting $UNIT ..."
  if ! systemctl --user start "$UNIT"; then
    fail "systemctl --user start $UNIT failed"
    say "Log: journalctl --user -u tim-mcp-ide -n 40" >&2
    say "Also: tail -40 $ROOT/data/ide_service.log" >&2
    return 3
  fi
  if ! wait_for_ide; then
    fail "IDE backend did not answer $HEALTH within 15s"
    say "Log: tail -40 $ROOT/data/ide_service.log" >&2
    return 3
  fi
  say "IDE backend is up on 127.0.0.1:8787"
}

case "$ACTION" in
  up)
    start_ide || exit 3
    say ""
    say "Bridge: no daemon to start. Clients spawn $ROOT/scripts/run_bridge.sh"
    if selftest=$("$ROOT/scripts/run_bridge.sh" --selftest 2>/dev/null); then
      say "Bridge selftest: $(printf '%s' "$selftest" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(str(len(d["tools"])) + " tools, policy " + json.dumps(d["policy"]))' 2>/dev/null || echo "ran, output unreadable")"
    else
      fail "bridge selftest failed (run: $ROOT/scripts/run_bridge.sh --selftest)"
      exit 3
    fi
    say ""
    exec "$ROOT/scripts/mcp_doctor.sh"
    ;;
  status)
    exec "$ROOT/scripts/mcp_doctor.sh"
    ;;
  stop)
    if systemctl --user is-active --quiet "$UNIT"; then
      systemctl --user stop "$UNIT" && say "Stopped $UNIT"
    else
      say "$UNIT is not running"
    fi
    if ide_healthy; then
      fail "something still answers on 127.0.0.1:8787 (not started by us?)"
      exit 1
    fi
    say "IDE backend is down. Antigravity and Freebuff sessions are unaffected;"
    say "they will report ide_status reachable=false until you run this script again."
    ;;
  *)
    say "usage: $0 {up|status|stop}" >&2
    exit 2
    ;;
esac
