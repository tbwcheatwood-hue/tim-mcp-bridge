# Operations, Staged Deployment & Remote Access Policy

## Staged Deployment Sequence
1. **Stage 1–2 (Workbench & Rules):** Repo layout, `GEMINI.md`, lockfile (`uv.lock`), baseline commit.
2. **Stage 3–4 (Minimal Bridge & Gemini CLI):** Local `stdio` server, `.gemini/settings.json`, `gemini mcp list`, live tool check cross-verified with `curl`.
3. **Stage 5 (Adapters):** One independently removable read-only adapter per approval (`lm-studio`).
4. **Stage 6 (Shared Memory):** SQLite WAL database, proposal queue, operator approval CLI, backup/restore.
5. **Stage 7 (Dashboard & Gated Actions):** Loopback-only HTTP dashboard (`127.0.0.1`), read-only mode + kill switch, disabled-by-default action controller.
6. **Stage 8 (Remote Access — Disabled by Default):** Documented specification only; not active.
7. **Stage 9–11 (Audit, Repair, Qualification):** Independent audit ledger, <=3 repair cycles, normal/reverse/random test runs, archive + SHA-256 + clean-dir lifecycle rehearsal.
8. **Stage 12 (Production Install):** Executed only after PASS report and explicit Tim sign-off.

## Running Locally (Test / Operator Mode)
- **MCP `stdio` server:** `/home/livingroom/JAWBS/tim-mcp-bridge/.venv/bin/python -m bridge.server`
- **Read-only dashboard:** `/home/livingroom/JAWBS/tim-mcp-bridge/.venv/bin/python -m bridge.dashboard --host 127.0.0.1 --port 8765`
- **Memory approval CLI:**
  - List pending: `.venv/bin/python -m bridge.memory_admin --db <path> list-pending`
  - Approve: `.venv/bin/python -m bridge.memory_admin --db <path> approve <proposal_id> --by tim`
  - Reject: `.venv/bin/python -m bridge.memory_admin --db <path> reject <proposal_id> --by tim`
  - Backup / Restore: `.venv/bin/python -m bridge.memory_admin --db <path> backup <dest>` / `restore <src>`

## Kill Switch & Read-Only Mode
- `BRIDGE_READ_ONLY=1` (default) blocks all action execution regardless of token state.
- `BRIDGE_KILL_SWITCH=1` immediately halts any controlled action execution and marks actions halted in `/api/status`.
- `BRIDGE_MODE=live` (default) forbids simulated fixture responses for live adapters. Set `BRIDGE_MODE=simulated` only for explicit offline simulation.

## Stage 8 Remote Access Profile (Disabled by Default)
Remote Streamable HTTP transport is **NOT enabled or shipped as an active listener**. If cross-host access (e.g., over Tailscale) is explicitly approved in the future:
- Deploy as a separate profile bound to a private interface with TLS 1.3.
- Require per-client OAuth/JWT bearer tokens with strict `aud` (bridge URI), per-tool `scope`, short TTL, secret storage outside Git, rotation, and revocation list.
- Validate `Origin` headers strictly; reject missing/cross-origin browser requests; prohibit token passthrough to downstream adapters; never use a shared unrestricted admin token.
- Test unauthenticated, unauthorized, invalid-origin, malformed-payload, and log-redaction cases in an isolated environment before enabling.
