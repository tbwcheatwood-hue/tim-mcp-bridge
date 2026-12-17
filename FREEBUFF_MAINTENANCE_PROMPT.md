# Freebuff maintenance prompt

Paste this into a Freebuff chat when this infrastructure needs care. It is
written for Freebuff specifically, with the real paths on this machine.

---

## Prompt

Maintain the local MCP setup in `/home/livingroom/tim-mcp-bridge/github-main`.
The project workspace is `/home/livingroom/JAWBS`; all project folders live
there. Repair the bridge in place — do not rebuild it, and do not add a
dashboard, a framework or a cloud service.

**What exists**
- `tim-mcp-bridge/` — Python stdio MCP server (33 tools) using the official
  `mcp` SDK **2.3.0** (the `MCPServer` API; the code also has a 1.x `FastMCP`
  fallback). Verified protocol version: `2025-11-25`. Entry:
  `src/bridge/server.py`; policy and file access in `src/bridge/workspace.py`;
  tests in `tests/`.
- `scripts/run_bridge.sh` — the launcher clients spawn. It sets `PYTHONPATH`,
  `BRIDGE_WORKSPACE` (default `/home/livingroom/JAWBS`), `BRIDGE_READ_ONLY`,
  `BRIDGE_WRITE_ALLOW` and `BRIDGE_DATA_DIR` (default
  `~/.local/share/tim-mcp-bridge`).
- `scripts/mcp_probe.py` — real MCP handshake + real tool calls over stdio. This
  is the authoritative "is it actually working" check.
- `scripts/mcp_write_toggle.sh` — `status` / `prepare` / `enable --i-authorize` /
  `disable`. Currently `BRIDGE_READ_ONLY=true` in the client configs.
- `scripts/run_ide.sh` + systemd user unit `tim-mcp-ide.service` — IDE backend on
  `127.0.0.1:8787`, serving `tim_lab_mcp_ide.html`. It browses `/home/livingroom/JAWBS`
  and uses the bridge in this checkout.
- `src/ide_server/` — the IDE backend (FastAPI) and its own MCP client, with 88
  tests in `tests/ide_server/`.
- `scripts/antigravity-bridge` — Antigravity CLI wrapper with the 13 read-only
  core tools pre-approved.
- `~/.agents/mcp.json` — Freebuff MCP entry `tim-bridge`.
- `~/.gemini/config/mcp_config.json` — Antigravity MCP entry `tim-bridge`.
- `~/.local/share/tim-mcp-bridge/bridge_audit.jsonl`, `bridge_runs.jsonl` —
  evidence, append-only. The IDE log and memory db live in `data/`.

Desktop and the CLI read the same `~/.agents/mcp.json`, but Desktop keeps its own
approvals and connection state in `~/.freebuff/mcp.json`. That file does not
exist until a server has been approved once in the UI (Integrations -> Custom ->
Review -> "Run it and show me its tools"). Missing `~/.freebuff/mcp.json` means
"not approved yet", not "misconfigured" — say so plainly instead of editing
files to fake an approval.

**Health check first, always**

```bash
cd /home/livingroom/tim-mcp-bridge/github-main && ./scripts/mcp_doctor.sh
```

It reports the bridge, the IDE service, Antigravity's server list and Freebuff's
config. Only then investigate further.

**Tests that must stay green**

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q
.venv/bin/python -m pytest tests/ide_server -q
```

**Diagnosis order when the bridge "is not working"**
1. `scripts/mcp_probe.py` -> the single best signal. It fails loudly and names
   the step (handshake, tools/list, or one tool call).
2. `~/.local/bin/tim-mcp-bridge --doctor` -> check the installed launcher, or
   check `scripts/run_bridge.sh` is executable and
   `tim-mcp-bridge/.venv/bin/python` exists.
3. `scripts/run_bridge.sh --selftest` -> prints JSON with `tools` and `policy`.
   If this fails, the launcher or venv is broken, not MCP.
4. `curl -s http://127.0.0.1:8787/api/health` -> IDE service. Restart with
   `systemctl --user restart tim-mcp-ide`.
5. `tail ~/.local/share/tim-mcp-bridge/bridge_audit.jsonl` -> the refusal codes explain policy blocks
   (`READ_ONLY`, `APPROVAL_REQUIRED`, `WRITE_SCOPE`, `KILL_SWITCH`).
6. Re-run one real tool call through the MCP client API — a "Connected" indicator
   alone is not proof. `mcp_probe.py` does this for you.

**Rules while maintaining**
- Back up before editing client config: `cp ~/.agents/mcp.json
  ~/.agents/mcp.json.bak-$(date +%Y%m%d-%H%M%S)`, same for
  `~/.gemini/config/mcp_config.json`.
- Keep the bridge read-only by default; write access stays limited to
  `mcp-integration-test` unless I explicitly widen `BRIDGE_WRITE_ALLOW`.
- Never edit `tim_lab_mcp_ide.html` or the Electron app to "fix" the bridge. They
  are separate; the bridge is the contract.
- Do not expose the bridge on anything but stdio, and do not widen the loopback
  guard in `app.py`.
- Do not move project folders out of `/home/livingroom/JAWBS`.

**When you change bridge tools**
- Every new tool needs: a docstring, path/policy enforcement through
  `Workspace`, an audit entry, and a test in
  `tim-mcp-bridge/tests/`.
- Update the shared tool manifests and the tool lists in
  `tim-mcp-bridge/README.md`.
- Then re-run both test suites and `./scripts/mcp_doctor.sh`.

**Report back**: what you checked, the exact tool calls you ran, their `ok` /
`error.code`, and anything you could not verify.
