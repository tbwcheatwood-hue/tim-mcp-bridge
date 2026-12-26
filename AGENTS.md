# AGENTS.md — tim-mcp-bridge

This repository contains Tim's local MCP bridge and IDE backend. Bridge code,
scripts, docs and runtime data live in this checkout. The project workspace
(all project folders) lives at `/home/livingroom/JAWBS`.

## Layout

- `tim-mcp-bridge/` — Python stdio MCP server (64 tools), its virtualenv and
  bridge tests.
- `src/ide_server/` — FastAPI IDE backend and its MCP client.
- `tests/ide_server/` — IDE backend tests.
- `scripts/` — launchers, doctor, probe, write toggle, install helper and the
  Antigravity wrapper.
- `docs/` — setup, compatibility, policy and reproducible-install notes.
- `data/` — IDE log, memory db and archived logs; `.secrets/` — local secrets;
  both are ignored by git. Active audit and run ledgers live in
  `~/.local/share/tim-mcp-bridge/`.

## Commands

Run from `/home/livingroom/tim-mcp-bridge/github-main`:

```bash
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q   # 223 bridge tests
.venv/bin/python -m pytest tests/ide_server -q                       # 83 IDE tests
./scripts/run_bridge.sh --selftest
./scripts/mcp_probe.py
./scripts/mcp_doctor.sh
./scripts/start_stack.sh
./scripts/antigravity-bridge
./scripts/install_bridge.sh status
```

The installed launcher is `~/.local/bin/tim-mcp-bridge`. Clients spawn it or
this checkout's `scripts/run_bridge.sh`; never hard-code `PYTHONPATH` or the
`BRIDGE_*` policy variables in a client config. The default workspace is
`/home/livingroom/JAWBS`, and the default data directory is
`~/.local/share/tim-mcp-bridge` for both the installed launcher and the repo
scripts.
The IDE backend is the user service `tim-mcp-ide.service` on `127.0.0.1:8787`.

## Rules

- Keep the bridge read-only by default. Write access stays limited to
  `mcp-integration-test` unless the user explicitly widens it.
- Every bridge tool needs a docstring, `Workspace` policy checks, an audit entry
  and a test in `tim-mcp-bridge/tests/`.
- Update the shared tool manifest at
  `tim-mcp-bridge/src/bridge/tools/manifest.json` when tool tiers change. The
  IDE backend reads this file directly.
- Do not move or edit project folders under `/home/livingroom/JAWBS` as part of
  bridge maintenance.
