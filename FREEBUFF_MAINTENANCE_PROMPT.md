# Freebuff maintenance prompt

Paste this into a Freebuff chat when this infrastructure needs care. It is
written for Freebuff specifically, with the real paths on this machine.

---

## Prompt

Maintain the local MCP setup in `/home/livingroom/JAWBS`. Repair it in place —
do not rebuild it, and do not add a dashboard, a framework or a cloud service.

**What exists**
- `tim-mcp-bridge/` — Python stdio MCP server (17 tools) using the official
  `mcp` SDK **2.3.0** (the `MCPServer` API; the code also has a 1.x `FastMCP`
  fallback). Verified protocol version: `2025-11-25`. Entry:
  `src/bridge/server.py`; policy and file access in `src/bridge/workspace.py`;
  tests in `tests/`.
- `scripts/run_bridge.sh` — the launcher both clients spawn. It sets
  `PYTHONPATH`, `BRIDGE_WORKSPACE`, `BRIDGE_READ_ONLY`, `BRIDGE_WRITE_ALLOW`.
- `scripts/mcp_probe.py` — real MCP handshake + real tool calls over stdio. This
  is the authoritative "is it actually working" check.
- `scripts/mcp_write_toggle.sh` — `status` / `prepare` / `enable --i-authorize` /
  `disable`. Currently `BRIDGE_READ_ONLY=true` in both client configs.
- `scripts/gemini-bridge` — starts Gemini pinned to `gemini-3-flash-preview`,
  the only model on this account with free-tier quota left today.
- `scripts/run_ide.sh` + systemd user unit `tim-mcp-ide.service` — IDE backend on
  `127.0.0.1:8787`, serving `tim_lab_mcp_ide.html`.
- `src/ide_server/` — the IDE backend (FastAPI) and its own MCP client, with 65
  tests in `tests/ide_server/`.
- `~/.gemini/settings.json` — Gemini MCP entry `tim-bridge`.
- `~/.agents/mcp.json` — Freebuff MCP entry `tim-bridge`.
- `data/bridge_audit.jsonl`, `data/bridge_runs.jsonl` — evidence, append-only.

Desktop and the CLI read the same `~/.agents/mcp.json`, but Desktop keeps its own
approvals and connection state in `~/.freebuff/mcp.json`. That file does not
exist until a server has been approved once in the UI (Integrations → Custom →
Review → "Run it and show me its tools"). Missing `~/.freebuff/mcp.json` means
"not approved yet", not "misconfigured" — say so plainly instead of editing
files to fake an approval.

**Health check first, always**

```bash
cd /home/livingroom/JAWBS && ./scripts/mcp_doctor.sh
```
It reports the bridge, the IDE service, Gemini's server list and Freebuff's
config. Only then investigate further.

**Tests that must stay green**

```bash
cd /home/livingroom/JAWBS
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q
.venv/bin/python -m pytest tests/ide_server -q
```

**Diagnosis order when the bridge "is not working"**
1. `scripts/mcp_probe.py` → the single best signal. It fails loudly and names
   the step (handshake, tools/list, or one tool call).
2. `gemini mcp list` → `Disconnected`? Check `scripts/run_bridge.sh` is
   executable and `tim-mcp-bridge/.venv/bin/python` exists.
3. `scripts/run_bridge.sh --selftest` → prints JSON with `tools` and `policy`.
   If this fails, the launcher or venv is broken, not MCP.
4. `curl -s http://127.0.0.1:8787/api/health` → IDE service. Restart with
   `systemctl --user restart tim-mcp-ide`.
5. `tail data/bridge_audit.jsonl` → the refusal codes explain policy blocks
   (`READ_ONLY`, `APPROVAL_REQUIRED`, `WRITE_SCOPE`, `KILL_SWITCH`).
6. Re-run one real tool call through the MCP client API — a "Connected" indicator
   alone is not proof. `mcp_probe.py` does this for you.

**Rules while maintaining**
- Back up before editing client config: `cp ~/.gemini/settings.json
  ~/.gemini/settings.json.bak-$(date +%Y%m%d-%H%M%S)`, same for
  `~/.agents/mcp.json`.
- Keep the bridge read-only by default; write access stays limited to
  `mcp-integration-test` unless I explicitly widen `BRIDGE_WRITE_ALLOW`.
- Gemini's CLI blocks dangerous env overrides such as `PYTHONPATH` in
  `settings.json` — set those inside `run_bridge.sh` instead.
- Never edit `tim_lab_mcp_ide.html` or the Electron app to "fix" the bridge. They
  are separate; the bridge is the contract.
- Do not expose the bridge on anything but stdio, and do not widen the loopback
  guard in `app.py`.
- Keep `AGENTS.md`'s sub-project table accurate when commands change.
- Free-tier Gemini rate limits (429) and retired model names (404) are normal
  operational issues, not bridge bugs — check the error `code` before editing.

**When you change bridge tools**
- Every new tool needs: a docstring, path/policy enforcement through
  `Workspace`, an audit entry, and a test in `tim-mcp-bridge/tests/`.
- Update the tool lists in all three places: `server.py`
  (`READ_ONLY_TOOLS`/`WRITE_TOOLS`), `src/ide_server/bridge.py`
  (`ALLOWED_TOOLS`), and `tim-mcp-bridge/README.md`.
- Then re-run both test suites and `./scripts/mcp_doctor.sh`.

**Report back**: what you checked, the exact tool calls you ran, their `ok` /
`error.code`, and anything you could not verify.
