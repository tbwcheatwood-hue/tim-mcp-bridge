# tim-mcp-bridge

A stdio [MCP](https://modelcontextprotocol.io) server that gives AI assistants
(Gemini CLI, Freebuff) real access to the JAWBS workspace: project listing, file
reads, git status/diffs, task discovery and execution, and dev-server control.

It does not have a UI, a database or a network listener. Clients spawn it as a
child process and speak JSON-RPC over stdin/stdout.

## Layout

| Path | Purpose |
| --- | --- |
| `src/bridge/server.py` | MCP tool surface (17 tools) |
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
`lm_studio_models`

Write/execute (need `approve=true` **and** `BRIDGE_READ_ONLY=false`):

`ide_write_file`, `ide_run_task`, `ide_start_server`, `ide_stop_server`

## Policy

| Variable | Default | Effect |
| --- | --- | --- |
| `BRIDGE_READ_ONLY` | `true` | blocks every write/execute tool |
| `BRIDGE_KILL_SWITCH` | `false` | refuses every tool except `bridge_health` |
| `BRIDGE_WRITE_ALLOW` | `mcp-integration-test` | comma-separated top-level projects writes may touch |
| `BRIDGE_WORKSPACE` | repo root | the only tree the bridge can see |
| `BRIDGE_IDE_URL` | `http://127.0.0.1:8787` | IDE backend probed by `ide_status` |

Every allow and deny is appended to `data/bridge_audit.jsonl`; task results are
kept in `data/bridge_runs.jsonl`. `.env`, `.git`, `.venv`, `node_modules` and key
material are never readable, and `service_status` only probes loopback.

A refusal is a normal result, never an exception the model has to guess at:

```json
{"ok": false, "tool": "ide_write_file", "error": {"code": "APPROVAL_REQUIRED", "message": "..."}}
```
