# tim-mcp-bridge

A standalone, client-agnostic stdio [MCP](https://modelcontextprotocol.io) server
that gives coding clients real access to an approved local workspace: project
inspection, bounded search and diagnostics, multi-file patch preview/apply/undo,
typed language adapters, build/check/preview workflow, operator-approved MCP
imports, and the legacy task/dev-server tools.

It does not have a UI, a database or a network listener. Clients spawn it as a
child process and speak JSON-RPC over stdin/stdout.

## Layout

| Path | Purpose |
| --- | --- |
| `src/bridge/server.py` | MCP tool surface (33 native tools plus selected imports) |
| `src/bridge/editing.py` | Bounded search, symbols, diagnostics and safe patches |
| `src/bridge/registry.py`, `src/bridge/mcp_imports.py` | Typed tool registry and approved MCP imports |
| `src/bridge/build_runner.py`, `src/bridge/adapters/` | Typed build workflow and language adapters |
| `src/bridge/permissions.py`, `src/bridge/sandbox.py` | Coding-mode policy and bubblewrap isolation |
| `src/bridge/workspace.py` | Path scoping, policy, audit, task execution |
| `scripts/run_bridge.sh` (repo root) | Launcher every client is configured to spawn |
| `tests/` | Contract tests: real files, real subprocesses |

## Setup

```bash
cd tim-mcp-bridge
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

## Test

```bash
cd tim-mcp-bridge
./.venv/bin/python -m pytest tests -q
```

## Run

Normally a client spawns it. To inspect the tool surface by hand:

```bash
../scripts/run_bridge.sh --selftest   # prints tools and policy as JSON
../scripts/run_bridge.sh              # speaks MCP on stdin/stdout
```

## Tools

Read-only (always available):

`bridge_health`, `bridge_capabilities`, `system_status`, `ide_status`,
`ide_list_projects`, `ide_list_files`, `ide_read_file`, `ide_list_tasks`,
`ide_git_status`, `ide_git_diff`, `ide_read_output`, `service_status`,
`lm_studio_models`, `ide_search_text`, `ide_symbols`, `ide_diagnostics`,
`ide_patch_preview`, `bridge_registry_list`, `bridge_registry_inspect`,
`bridge_import_discover`, `bridge_registry_refresh`, `build_plan`,
`build_adapters`

Write/execute (need `approve=true`, `BRIDGE_READ_ONLY=false`, explicit
`BRIDGE_WRITE_ALLOW` scope and named `BRIDGE_ALLOWED_OPERATIONS` where relevant):

`ide_write_file`, `ide_run_task`, `ide_start_server`, `ide_stop_server`,
`ide_patch_apply`, `ide_patch_undo`, `build_run`, `build_cancel`,
`build_preview_start`, `build_preview_stop`

See `docs/CLIENT_SETUP.md` for generic stdio setup, `docs/TOOLKIT_QA.md` for
end-to-end checks, and the focused docs under `docs/` for editing, imports,
build workflow, adapters and permissions.

## Policy

| Variable | Default | Effect |
| --- | --- | --- |
| `BRIDGE_READ_ONLY` | `true` | blocks every write/execute tool |
| `BRIDGE_KILL_SWITCH` | `false` | refuses every tool except `bridge_health` |
| `BRIDGE_WRITE_ALLOW` | `mcp-integration-test` | comma-separated top-level projects writes may touch |
| `BRIDGE_ALLOWED_OPERATIONS` | empty | comma-separated named build operations allowed in coding mode |
| `BRIDGE_MCP_IMPORTS_CONFIG` | unset | operator-approved imported MCP server/tool config |
| `BRIDGE_ADAPTERS_FILE` | unset | optional declarative language/build adapter recipes |
| `BRIDGE_WORKSPACE` | repo root | the only tree the bridge can see |
| `BRIDGE_IDE_URL` | `http://127.0.0.1:8787` | IDE backend probed by `ide_status` |

Every allow and deny is appended to `data/bridge_audit.jsonl`; task results are
kept in `data/bridge_runs.jsonl`. `.env`, `.git`, `.venv`, `node_modules` and key
material are never readable, and `service_status` only probes loopback.

A refusal is a normal result, never an exception the model has to guess at:

```json
{"ok": false, "tool": "ide_write_file", "error": {"code": "APPROVAL_REQUIRED", "message": "..."}}
```
