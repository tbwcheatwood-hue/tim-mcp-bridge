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
| `src/bridge/server.py` | MCP tool surface (64 native tools plus selected imports) |
| `src/bridge/editing.py` | Bounded search, symbols, diagnostics and safe patches |
| `src/bridge/workspace.py` | Path scoping, policy, audit, paginated reads, task execution |
| `src/bridge/intelligence.py`, `src/bridge/jobs.py` | Incremental code intelligence and durable async job runtime |
| `src/bridge/lifecycle.py`, `src/bridge/artifacts.py` | Toolchains/scaffolds/dependencies and artifacts/previews/native launches |
| `src/bridge/grants.py`, `src/bridge/profiles.py`, `src/bridge/wizard.py` | Scoped operator grants, client profiles and setup/doctor wizard |
| `src/bridge/registry.py`, `src/bridge/mcp_imports.py` | Typed tool registry and approved MCP imports |
| `src/bridge/build_runner.py`, `src/bridge/adapters/` | Typed build workflow and language adapters |
| `src/bridge/permissions.py`, `src/bridge/sandbox.py` | Coding-mode policy and bubblewrap isolation |
| `src/bridge/sdk_compat.py` | Capability checks around the MCP SDK surface |
| `../scripts/install_bridge.sh` | Per-user install, update, status, migration and rollback |
| `scripts/run_bridge.sh` (repo root) | Launcher every client is configured to spawn |
| `tests/` | Contract tests: real files, real subprocesses |

## Setup

```bash
cd tim-mcp-bridge
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

Requirements pin the tested MCP SDK range (`mcp>=2.3,<3`). To install or
update the per-user launcher, use `../scripts/install_bridge.sh install` or
`../scripts/install_bridge.sh update`. See `../docs/INSTALL_COMPATIBILITY.md`.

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
`build_adapters`, `ide_index`, `ide_retrieve`, `ide_definitions`,
`ide_references`, `ide_implementations`, `ide_dependencies`, `ide_toolchains`,
`ide_list_scaffolds`, `ide_scaffold_plan`, `ide_dependency_plan`, `job_status`,
`job_list`, `job_output`, `job_reconcile`, `artifact_index`, `artifact_list`,
`artifact_inspect`, `artifact_retrieve`, `artifact_preview_list`,
`native_inspect`, `native_list`, `bridge_profiles`, `bridge_tool_groups`

Write/execute (need `approve=true`, `BRIDGE_READ_ONLY=false`, explicit
`BRIDGE_WRITE_ALLOW` scope and named `BRIDGE_ALLOWED_OPERATIONS` where relevant):

`ide_write_file`, `ide_run_task`, `ide_start_server`, `ide_stop_server`,
`ide_patch_apply`, `ide_patch_undo`, `ide_scaffold_apply`,
`ide_prepare_dependencies`, `build_run`, `build_cancel`,
`build_preview_start`, `build_preview_stop`, `job_start`, `job_cancel`,
`artifact_preview_start`, `artifact_preview_stop`, `native_launch`,
`native_stop`

## Workflow guide

The server exposes an MCP prompt named `workflow_guide`. Clients can request it
to get a compact inspect -> search -> plan -> preview/apply -> run -> verify
workflow without adding another native tool. The same steps are in
[`docs/WORKFLOW_GUIDE.md`](../docs/WORKFLOW_GUIDE.md).

The MCP SDK adapter lives in `src/bridge/sdk_compat.py`. It checks the installed
SDK shape and reports `sdk` details in `bridge_health` and
`bridge_capabilities`. Native tools keep working when optional SDK pieces are
missing; dynamic imported tools report a clear compatibility error.

See `docs/CLIENT_SETUP.md` for generic stdio setup, `docs/TOOLKIT_QA.md` for
end-to-end checks, and the focused docs under `docs/` for editing, imports,
build workflow, adapters and permissions. Upgrade and client integration
guides are in `docs/UPGRADE_1_1.md`, `docs/MIGRATION_GUIDE.md`,
`docs/CLIENT_PROFILES.md`, `docs/REFERENCE_AGENT.md` and
`docs/UPGRADE_ROLLBACK_LINUX.md`, with the setup/doctor wizard at
`scripts/bridge_setup_wizard.py` and the LM Studio harness at
`scripts/lmstudio_reference_agent.py`.

## Policy

| Variable | Default | Effect |
| --- | --- | --- |
| `BRIDGE_READ_ONLY` | `true` | blocks every write/execute tool |
| `BRIDGE_KILL_SWITCH` | `false` | refuses every tool except `bridge_health` |
| `BRIDGE_WRITE_ALLOW` | `mcp-integration-test` | comma-separated top-level projects writes may touch; ignored when `BRIDGE_PROJECT_CONFIG` is set |
| `BRIDGE_ALLOWED_OPERATIONS` | empty | comma-separated named build operations allowed in coding mode |
| `BRIDGE_MCP_IMPORTS_CONFIG` | unset | operator-approved imported MCP server/tool config |
| `BRIDGE_ADAPTERS_FILE` | unset | optional declarative language/build adapter recipes |
| `BRIDGE_WORKSPACE` | `/home/livingroom/JAWBS` (checkout root if absent) | the only tree the bridge can see; in project-config mode it must contain `project_root` |
| `BRIDGE_PROJECT_CONFIG` | unset | operator JSON selecting one project root and approved named tasks |
| `BRIDGE_IDE_URL` | `http://127.0.0.1:8787` | IDE backend probed by `ide_status` |

Every allow and deny is appended to `$BRIDGE_DATA_DIR/bridge_audit.jsonl`; task results are
kept in `$BRIDGE_DATA_DIR/bridge_runs.jsonl`. `.env`, `.git`, `.venv`, `node_modules` and key
material are never readable, and `service_status` only probes loopback.

## Project-scoped chess workflow

Set `BRIDGE_PROJECT_CONFIG` to an operator-owned JSON file to scope the bridge to
one project root with a fixed list of approved tasks. The client still spawns the installed per-user launcher
`~/.local/bin/tim-mcp-bridge` or the checkout launcher
`/home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh`. The
launcher keeps ownership of `PYTHONPATH` and the bridge policy defaults. The operator supplies the chess root, the approved tasks and the write
switch.

Example config at `/path/to/chess-parent/bridge-config.json`:

```json
{
  "project_root": "chess",
  "tasks": {
    "build": {
      "argv": ["/home/livingroom/tim-mcp-bridge/github-main/tim-mcp-bridge/.venv/bin/python", "-m", "compileall", "-q", "src"],
      "cwd": ".",
      "timeout_seconds": 60
    },
    "typecheck": {
      "argv": ["/home/livingroom/tim-mcp-bridge/github-main/tim-mcp-bridge/.venv/bin/python", "-m", "compileall", "-q", "src", "tests"],
      "cwd": ".",
      "timeout_seconds": 60
    },
    "test": {
      "argv": ["/home/livingroom/tim-mcp-bridge/github-main/tim-mcp-bridge/.venv/bin/python", "-m", "pytest", "-q"],
      "cwd": ".",
      "timeout_seconds": 120
    }
  }
}
```

`project_root` is absolute, or relative to the config file. It must resolve
inside `BRIDGE_WORKSPACE` and becomes the only tree the bridge can touch. The
config file itself is protected from writes. `BRIDGE_WRITE_ALLOW` is not used in
this mode: the selected project root is the write scope. Keep the config file
outside the project root when possible, and use `BRIDGE_DATA_DIR` to put audit
and run records outside the project.

```bash
BRIDGE_WORKSPACE=/path/to/chess-parent \
BRIDGE_PROJECT_CONFIG=/path/to/chess-parent/bridge-config.json \
BRIDGE_READ_ONLY=false \
BRIDGE_DATA_DIR=/path/to/chess-parent/data \
/home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh
```

The task contract is fixed by the operator config: each task has an `argv`
list, a `cwd` inside `project_root`, and a finite timeout. Command strings, shell
fragments, executable overrides and environment maps are rejected. Results
include the task name, exit status, captured stdout/stderr, `timed_out` and
`truncated` fields, and a failed task returns `ok: false` while keeping the
nonzero exit status and output. Approving a task approves running the current
project code that the task executes. Use absolute trusted executables in
`argv`; package installation must be a separate approved task.

First calls from the local MCP client:

1. Read-only: `bridge_health` and `ide_list_tasks` with `{"project": "."}`.
2. Write-enabled: `ide_write_file` with `{"path": "src/chess_engine.py", "content": "...", "approve": true}`.
3. Approved task: `ide_run_task` with `{"project": ".", "task": "test", "approve": true, "timeout_seconds": 120}`.

This project config does not declare a preview server; the chess fixture is
exercised offline by its build and test tasks.

Builds, tasks, LSP servers, imported MCP servers and detached dev servers run
under bubblewrap where available. Imported servers and LSP servers have no
network by default; imported servers get write scope only for approved write
calls. `ide_start_server` keeps host network for loopback dev servers and has a
bounded lifetime.

A refusal is a normal result, never an exception the model has to guess at:

```json
{"ok": false, "tool": "ide_write_file", "error": {"code": "APPROVAL_REQUIRED", "message": "..."}}
```
