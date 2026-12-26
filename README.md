# tim-mcp-bridge — local install

**A local [MCP](https://modelcontextprotocol.io) server that gives AI assistants the real contents of your workspace — not their memory of it.**

![MCP protocol 2025-11-25](https://img.shields.io/badge/MCP_2025--11--25-2ea043?style=flat-square)
![64 tools](https://img.shields.io/badge/tools-64-2f81f7?style=flat-square)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square)
![stdio transport](https://img.shields.io/badge/transport-stdio-8b949e?style=flat-square)
![read-only by default](https://img.shields.io/badge/read--only-default-d29922?style=flat-square)

<p align="center">
  <img src="docs/images/ide-workbench.png" alt="The MCP IDE workbench: the bridge reports LIVE over stdio, read-only is ON, the real bridge sources are listed, and README.md is open but LOCKED (READ-ONLY)." width="900">
</p>

<p align="center"><em>The bundled IDE showing a live bridge (screenshot from the 1.0 release): <code>tim-mcp-bridge v1.0.0 · LIVE</code>, <code>stdio (local)</code>, <code>READ-ONLY ON</code>, and the real source tree of this repository — with <code>README.md</code> open but <strong>locked</strong>.</em></p>

---

## Table of contents

- [What this is](#what-this-is)
- [Pictures](#pictures)
- [Installed on this computer](#installed-on-this-computer)
- [Architecture](#architecture)
- [See it running](#see-it-running)
- [Quick start on another machine](#quick-start-on-another-machine)
- [Tools](#tools)
- [Configuration](#configuration)
- [Client setup](#client-setup)
- [Write access is off by default](#write-access-is-off-by-default)
- [Security model](#security-model)
- [Testing](#testing)
- [Layout](#layout)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)

---

## What this is

- A **stdio MCP server** (`mcp` Python SDK). No HTTP listener, no database, no daemon — clients spawn it, speak JSON-RPC over stdin/stdout, and it exits.
- **64 native tools** over the workspace: project discovery, bounded paginated reads with full-file SHA-256, atomic targeted/unified-diff patch preview/apply/undo, repository indexing, symbols/references/retrieval, toolchain and scaffold planning, typed language adapters, immutable build plans with exact variants, durable async jobs, artifacts/previews/native launches, loopback previews, operator-approved MCP imports, task discovery and execution, dev-server control, and loopback service probes.
- **Read-only by default.** With all tool groups enabled, 46 read tools are available. The 18 write/execute tools also require coding mode, an allowed target or operation, `approve=true`, and a separate operator confirmation.
- **Structured refusals.** A denied call returns `{"ok": false, "error": {"code": "READ_ONLY", ...}}` — the model reads a reason instead of guessing at an exception.
- **An audit trail.** Every allow and deny is appended to `$BRIDGE_DATA_DIR/bridge_audit.jsonl`; every task run to `$BRIDGE_DATA_DIR/bridge_runs.jsonl`.
- A **bundled read-only IDE** (FastAPI + a single HTML page) so you can watch the same tools being called from a UI, and a set of scripts that verify and operate the whole thing.

It is deliberately not a chat app, not a replacement IDE, and not a second assistant. It is the shared access layer between the assistants you already use.

---

## Pictures

**1. The IDE workbench** — the bridge reports `LIVE`, read-only is ON, and the source tree is browsable. Files open locked until writes are enabled.

<p align="center">
  <img src="docs/images/ide-workbench.png" alt="MCP IDE workbench showing LIVE bridge status, READ-ONLY ON, project file tree, and a locked README.md." width="900">
</p>

**2. Architecture** — independent clients each spawn the same stdio server, and every tool call goes through the policy layer and the audit ledger.

<p align="center">
  <img src="docs/images/architecture.svg" alt="Architecture diagram: Freebuff, other stdio MCP clients, and the IDE backend spawn the same stdio MCP server, which routes every tool through a policy layer and writes an append-only audit ledger." width="1000">
</p>

**3. A real tool call** — `bridge_capabilities()` ran through the IDE's own MCP client: verdict `ALLOW`, real latency, and the live response body.

<p align="center">
  <img src="docs/images/mcp-tool-run.png" alt="IDE MCP sandbox: verdict ALLOW, latency 312.8 ms, and JSON response showing mode LIVE, simulated false, transport stdio, read_only_mode true." width="1000">
</p>

**4. The MCP sandbox** — the interactive tool runner with its enforced allowlist, fault injection modes, and staged read-only adapters.

<p align="center">
  <img src="docs/images/mcp-sandbox.png" alt="IDE MCP sandbox panel: interactive tool runner restricted to an allowlist, mechanical fault injection modes, and staged read-only adapters." width="1000">
</p>

Note the `simulated: false` and `mode: LIVE` fields in every response. The bridge never fabricates a result: a tool either observed the real thing or reported why it could not.

---

## Installed on this computer

This copy is installed and running on this machine:

| Item | Path / value |
| --- | --- |
| Checkout | `/home/monolith/JAWBS/tim-mcp-bridge` |
| Workspace root | `/home/monolith/JAWBS/tim-mcp-bridge` (`BRIDGE_WORKSPACE`) |
| Bridge virtualenv | `/home/monolith/JAWBS/tim-mcp-bridge/tim-mcp-bridge/.venv` |
| IDE backend virtualenv | `/home/monolith/JAWBS/tim-mcp-bridge/.venv` |
| Per-user launcher | `/home/monolith/.local/bin/tim-mcp-bridge` |
| Per-user data dir | `/home/monolith/.local/share/tim-mcp-bridge` |
| IDE backend | `http://127.0.0.1:8787` (loopback only) |
| IDE user service | `tim-mcp-ide.service` (enabled, starts at login) |
| Desktop shortcut — health check | `~/Desktop/TIM-MCP-Bridge.desktop` |
| Desktop shortcut — IDE page | `~/Desktop/TIM-MCP-IDE.desktop` |
| Application menu entries | `tim-mcp-bridge.desktop`, `tim-mcp-ide.desktop` in `~/.local/share/applications` |
| Environment tool | `uv` at `/home/monolith/.local/bin/uv` (used because `python3 -m venv` had no `ensurepip`) |

### Desktop launchers

- **TIM MCP Bridge** opens a terminal and runs `tim-mcp-bridge --doctor`. It prints the JSON health report and ends with `RESULT: healthy` or the failing check. The window stays open until you press Enter.
- **TIM MCP IDE** starts `tim-mcp-ide.service` if needed and opens `http://127.0.0.1:8787` in the default browser.

### Check it

```bash
~/.local/bin/tim-mcp-bridge --doctor                      # ok=true, 7 checks
cd ~/tim-mcp-bridge && ./scripts/mcp_probe.py             # real handshake + tool calls
systemctl --user status tim-mcp-ide                       # IDE backend
curl -s http://127.0.0.1:8787/api/health                  # {"status":"ok","mode":"LIVE",...}
```

The probe on this machine reports `ide_reachable=True`, 64 tools, and `RESULT: handshake, discovery and every call succeeded`.

### Start, stop, and logs

```bash
systemctl --user restart tim-mcp-ide      # restart the IDE backend
systemctl --user stop tim-mcp-ide         # stop it
journalctl --user -u tim-mcp-ide -n 30    # recent log lines
```

The bridge itself has no daemon. MCP clients spawn `~/.local/bin/tim-mcp-bridge` on demand and it exits with the client.

### Connect an MCP client

Point the client at the installed launcher, not at the repository script, and keep policy in the launcher:

```json
{
  "mcpServers": {
    "tim-bridge": {
      "type": "stdio",
      "command": "/home/monolith/.local/bin/tim-mcp-bridge",
      "args": [],
      "env": { "BRIDGE_READ_ONLY": "true", "BRIDGE_WRITE_ALLOW": "mcp-integration-test" }
    }
  }
}
```

---

## Architecture

<p align="center">
  <img src="docs/images/architecture.svg" alt="Independent clients — Freebuff, other stdio MCP clients, and the IDE backend — each spawn the same stdio MCP server, which routes every tool through a policy layer and writes an append-only audit ledger." width="1000">
</p>

Independent clients, one server, and the policy sits in the middle:

| Client | How it reaches the bridge |
| --- | --- |
| **Freebuff** Desktop / CLI | `~/.agents/mcp.json` → spawns the same launcher |
| **Other stdio MCP clients** | any `mcpServers` config → spawns `scripts/run_bridge.sh` |
| **IDE backend** | its own MCP client in `src/ide_server/bridge.py`, via `POST /api/mcp/call` |

Because each client spawns its own short-lived child process, they never contend for a port, a lock or a socket. They share the *machine*, not a server instance. Every client sees the same files and the same Git state, and all of them get the same answer from the policy layer.

---

## See it running

The tool runner executed `bridge_capabilities()` against the live bridge through the IDE's own MCP client — a real verdict of `ALLOW`, a real latency, and the response body straight off the wire. See picture 3 above.

`mcp_probe.py` is the proof: it spawns the bridge exactly as a client does, runs the JSON-RPC handshake, lists all 64 tools and calls the read-only ones. Expected tail:

```
[ OK ] initialize: tim-mcp-bridge 1.1.0, protocol 2025-11-25
[ OK ] capabilities: tools, resources, prompts
[ OK ] tools/list: 64 tools
[ OK ] bridge_health: live=LIVE simulated=False
         ide_reachable=True read_only=True workspace=/home/monolith/JAWBS/tim-mcp-bridge
[ OK ] bridge_capabilities: live=LIVE simulated=False
         tools=64 read_only=True kill_switch=False
[ OK ] ide_status: live=LIVE simulated=False
         url=http://127.0.0.1:8787 reachable=True version=0.1.0 mode=LIVE
RESULT: handshake, discovery and every call succeeded
```

`ide_reachable` is `false` until the IDE backend is running — that is a real observation, not a failure of the bridge.

---

## Quick start on another machine

Requires Python 3.10+ and `git`. No Node, no build step.

```bash
git clone https://github.com/tbwcheatwood-hue/tim-mcp-bridge.git
cd tim-mcp-bridge

# the bridge's own virtualenv
python3 -m venv tim-mcp-bridge/.venv
tim-mcp-bridge/.venv/bin/python -m pip install -r tim-mcp-bridge/requirements.txt

# what tools does it expose, under what policy?
./scripts/run_bridge.sh --selftest

# prove it actually speaks MCP and the tools return live data
./scripts/mcp_probe.py

# optional: stable per-user launcher for MCP clients
./scripts/install_bridge.sh install --workspace /path/to/workspace
./scripts/install_bridge.sh update --desktop
```

The per-user installer writes `~/.local/bin/tim-mcp-bridge` and keeps state in `~/.local/share/tim-mcp-bridge`. Use the installed launcher in client configs; the repo launcher remains available for development and probes. With `--desktop` or `--desktop-dir`, the installer also writes a desktop shortcut and an application-menu entry that open a terminal and run the launcher with `--doctor`. `./scripts/install_bridge.sh uninstall` removes the launcher and shortcuts; add `--purge-data` to remove per-user state too.

> If your desktop has no `xterm`, edit the generated `.desktop` files to use your terminal instead. On this machine they use `ptyxis` and a small helper at `~/.local/bin/tim-mcp-bridge-doctor` that keeps the window open.

### Optional: the IDE backend

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-ide.txt
./scripts/run_ide.sh          # http://127.0.0.1:8787
```

It binds to loopback only and refuses to start on any other host. With it running, `ide_status` reports reachable and the screenshots above are what you see.

---

## Tool groups, schemas, and direct reads

The stdio server and read-only CLI dispatch through the same typed command
registry. The tool catalog uses the MCP SDK schemas generated from annotated
Python handlers; there is no second hand-maintained argument schema.

- `BRIDGE_TOOL_GROUPS` is an optional comma-separated allowlist. Valid groups:
  `core`, `workspace`, `editing`, `build`, `preview`, `imports`.
  Unset keeps all 64 native tools visible for compatibility; an empty value keeps
  only `core`. Core remains available in any configuration. An unknown group
  fails startup. Disabled tools are not callable or advertised; when
  `imports` is disabled the bridge does not discover or expose imported tools.
  Groups select tools, not write authority.
- `./scripts/run_bridge.sh --tool-catalog` prints the active native tools,
  groups, permission tiers, and generated input schemas as JSON.
- `printf '%s' '{"path":"README.md"}' | ./scripts/run_bridge.sh --call-read ide_read_file`
  invokes one enabled native read command with JSON on stdin. This entry point
  cannot call mutation or import commands.

## Operator confirmation

- **Default: terminal.** Write/execute calls require a foreground, line-input
  controlling terminal. Confirm the one-time challenge there, not in chat or
  MCP stdin. A denied, timed-out, or unavailable terminal never runs the call.
- **Opt-in: client.** Set `BRIDGE_OPERATOR_CHANNEL=client` only for an MCP host
  that reliably shows elicitation to a human operator and does not auto-accept.
  Bridge requests a fresh accept/decline per call and fails closed if the host
  cannot deliver it. The protocol cannot independently attest a human decision.
  There is no fallback to model-provided flags, and a host's separate tool approval is
  not a substitute for a Bridge elicitation.
- Read-only tools and existing tool parameter names are unchanged. A GUI or
  unattended host without a trusted elicitation path can still read, but cannot
  write. Existing Agent Desk direct stdio write/undo and Freebuff elicitation
  compatibility are not verified by this repository; do not switch them to an
  auto-accepting host to regain writes.
- Prompts identify the tool, workspace and known target fields, plus an argument
  fingerprint; file content and unrecognized parameters are not printed. Review
  the patch preview or command plan before requesting confirmation. Read-only,
  kill-switch, scope, patch-staleness, and sandbox checks still apply.

## Tools

The workspace root is whatever `BRIDGE_WORKSPACE` points at. Paths are always workspace-relative.

### Read-only — always available

| Tool | Arguments | Returns |
| --- | --- | --- |
| `bridge_health` | — | liveness, policy, workspace root, IDE reachability |
| `bridge_capabilities` | — | version, transport, policy, exact tool list |
| `system_status` | — | OS, kernel, Python, Git, disk, memory, load |
| `ide_status` | — | health of the IDE backend at `BRIDGE_IDE_URL` |
| `ide_list_projects` | — | project directories with kind, markers, Git presence |
| `ide_list_files` | `directory?`, `depth?` | a bounded tree (depth ≤ 4, 300 entries) |
| `ide_read_file` | `path`, `offset?`, `max_bytes?`, `start_line?`, `end_line?`, `max_lines?`, `cursor?` | bounded UTF-8-safe pages, full-file SHA-256 and segment SHA-256, range, cursor |
| `ide_list_tasks` | `project?` | discovered tasks (npm scripts, make targets, pytest) |
| `ide_git_status` | `project?` | branch, changed-file count, porcelain entries |
| `ide_git_diff` | `project?`, `path?` | diffstat plus unified diff |
| `ide_read_output` | `run_id` | a stored run result or a started server's log |
| `service_status` | `service_id` | one loopback HTTP service probe |
| `lm_studio_models` | — | models served on `127.0.0.1:1234`, if any |
| `ide_search_text` | `query`, `path?`, `include?`, `max_results?`, `context?`, `case_sensitive?`, `regex?` | bounded workspace text/regex search with line numbers |
| `ide_symbols` | `query?`, `path?`, `language?`, `max_results?` | symbols from Python AST, regex extraction or optional LSP |
| `ide_diagnostics` | `path`, `language?` | optional LSP diagnostics or static syntax checks |
| `ide_patch_preview` | `changes` | multi-file patch preview for full content, targeted edits, unified diff or rename; hashes and write-scope preview |
| `bridge_registry_list` | — | native and imported tools with schemas, permissions and health |
| `bridge_registry_inspect` | `name` | one tool record |
| `bridge_import_discover` | `server_id?` | discover operator-approved MCP import servers without registering |
| `bridge_registry_refresh` | — | reload import config and refresh imported tools |
| `build_plan` | `project?`, `operation`, `variant?`, `task_id?` | immutable plan with command, cwd, manifest fingerprints, environment needs and expected artifacts |
| `build_adapters` | `project?` | language adapters, toolchain probes and discovered tasks |
| `ide_index` | `rebuild?` | incremental repository index with explicit limits |
| `ide_retrieve` | `query`, `path?`, `max_files?`, `max_chars?`, `cursor?` | targeted bounded source retrieval for a query |
| `ide_definitions` | `name`, `path?`, `language?`, `limit?` | definitions (AST/LSP, labelled fallback) |
| `ide_references` | `name`, `path?`, `language?`, `limit?`, `context_lines?` | references |
| `ide_implementations` | `name`, `path?`, `limit?` | implementations |
| `ide_dependencies` | `path?` | project/module dependency graph |
| `ide_toolchains` | `project?` | installed compilers, SDKs, package managers, missing requirements |
| `ide_list_scaffolds` | — | deterministic supported project templates |
| `ide_scaffold_plan` | `kind`, `destination`, `project_name?`, `approve?` | reviewed scaffold destination, files and conflicts |
| `ide_dependency_plan` | `project?`, `ecosystem?`, `allow_network?` | ecosystem dependency preparation plan |
| `job_status` | `job_id` | durable job state, progress and budgets |
| `job_list` | `project?`, `limit?` | durable jobs |
| `job_output` | `job_id`, `stream?`, `offset?`, `max_chars?`, `cursor?` | paginated live stdout/stderr |
| `job_reconcile` | — | reconcile uncertain outcomes after restart |
| `artifact_index` | — | index existing build outputs and artifacts |
| `artifact_list` | `project?`, `operation?`, `query?`, `limit?`, `cursor?` | searchable artifact records with hashes |
| `artifact_inspect` | `artifact_id?`, `path?` | artifact metadata and build fingerprint |
| `artifact_retrieve` | `path`, `offset?`, `max_bytes?` | bounded safe retrieval of an indexed artifact |
| `artifact_preview_list` | — | controlled artifact preview servers |
| `native_inspect` | `launch_id` | native launch state, output and exit result |
| `native_list` | — | native launches |
| `bridge_profiles` | `profile?` | verified/conditional/unverified client setup profiles |
| `bridge_tool_groups` | — | task-specific compact tool groups for progressive discovery |

`bridge_health` and `bridge_capabilities` also report SDK compatibility details.
The server exposes an MCP prompt named `workflow_guide`; see
[`docs/WORKFLOW_GUIDE.md`](docs/WORKFLOW_GUIDE.md) for the compact
inspect → search → plan → edit → run → verify workflow.

### Approval-gated — writes enabled, `approve=true`, and operator confirmation

| Tool | Arguments | Effect |
| --- | --- | --- |
| `ide_write_file` | `path`, `content`, `approve` | create/overwrite, allowlisted projects only |
| `ide_run_task` | `project?`, `task`, `approve`, `timeout_seconds?` | run a *discovered* task in a sandbox, capture exit code |
| `ide_start_server` | `project?`, `task`, `approve`, `port?` | start a sandboxed task detached, log under `$BRIDGE_DATA_DIR/servers/` |
| `ide_stop_server` | `pid`, `approve` | stop a server this bridge started |
| `ide_patch_apply` | `patch_id`, `approve` | apply a previewed patch atomically after stale checks |
| `ide_patch_undo` | `patch_id`, `approve` | undo a bridge-owned patch if files are unchanged |
| `ide_scaffold_apply` | `plan_id`, `approve` | create a planned scaffold after revalidation, refusing overwrites |
| `build_run` | `project?`, `operation`, `approve`, `timeout_seconds?`, `workflow_id?`, `budget_seconds?`, `max_runs?`, `variant?`, `task_id?`, `plan_id?`, `run_id?` | run a validated plan/variant in a sandbox with bounded output, diagnostics and artifacts |
| `build_cancel` | `run_id`, `approve` | cancel an active build run and clean up its process group |
| `build_preview_start` | `project?`, `port?`, `approve` | serve built output or project root on loopback only |
| `build_preview_stop` | `preview_id`, `approve` | stop a preview server |
| `ide_prepare_dependencies` | `plan_id`, `authorize_network?`, `approve` | approved project-scoped dependency preparation; network needs explicit authorization |
| `job_start` | `project?`, `operation`, `variant?`, `task_id?`, `plan_id?`, `timeout_seconds?`, `workflow_id?`, `budget_seconds?`, `max_runs?`, `run_id?`, `approve` | start a durable asynchronous build/test job |
| `job_cancel` | `job_id`, `approve` | cancel a job and clean up its process group |
| `artifact_preview_start` | `directory`, `port?`, `approve` | serve only an approved artifact directory on loopback |
| `artifact_preview_stop` | `preview_id`, `approve` | stop an artifact preview |
| `native_launch` | `path`, `args?`, `timeout_seconds?`, `approve` | launch a supported native artifact with captured output/process state |
| `native_stop` | `launch_id`, `approve` | stop a launched native artifact |

`ide_run_task` does not take a command line. It takes the name of a task that was *discovered* in the project, so arbitrary shell execution is not an MCP tool. There is no shell: argv is built by the bridge and passed to `subprocess` without `shell=True`. Builds, tasks, LSP servers and approved MCP imports run under bubblewrap where bubblewrap is available; imported MCP servers and LSP servers have no network unless configured.

---

## Configuration

Policy is environment, not a config file the model can edit.

| Variable | Default | Effect |
| --- | --- | --- |
| `BRIDGE_READ_ONLY` | `true` | blocks every write/execute tool |
| `BRIDGE_KILL_SWITCH` | `false` | refuses every tool except `bridge_health` |
| `BRIDGE_WRITE_ALLOW` | `mcp-integration-test` | comma-separated top-level projects writes may touch |
| `BRIDGE_ALLOWED_OPERATIONS` | empty | named build operations allowed in coding mode |
| `BRIDGE_WORKSPACE` | `/home/livingroom/JAWBS` (checkout root if absent) | the only tree the bridge can see |
| `BRIDGE_IDE_URL` | `http://127.0.0.1:8787` | IDE backend probed by `ide_status` |
| `BRIDGE_DATA_DIR` | `~/.local/share/tim-mcp-bridge` | where the audit and run ledgers are written |
| `BRIDGE_MCP_IMPORTS_CONFIG` | unset | operator-approved imported MCP server config |
| `BRIDGE_ADAPTERS_FILE` | unset | optional declarative adapter recipes |
| `BRIDGE_LSP_SERVERS` | unset | optional language-server command map |

Clients should spawn the per-user launcher at `~/.local/bin/tim-mcp-bridge`
(after `scripts/install_bridge.sh install`). It calls the checkout's
`scripts/run_bridge.sh`, which sets `PYTHONPATH` and the policy defaults. Keep
those in the launcher, not in client configs. For development, the repo
`scripts/run_bridge.sh` works the same way.

---

## Client setup

### Freebuff

Freebuff reads `~/.agents/mcp.json` (shared by Desktop and CLI, project `.agents/mcp.json` overrides it):

```json
{
  "mcpServers": {
    "tim-bridge": {
      "type": "stdio",
      "command": "/absolute/path/to/.local/bin/tim-mcp-bridge",
      "args": [],
      "env": { "BRIDGE_READ_ONLY": "true", "BRIDGE_WRITE_ALLOW": "mcp-integration-test" }
    }
  }
}
```

Desktop keeps its own approvals separately in `~/.freebuff/mcp.json`. That file only appears after you approve the server once in **Integrations → Custom → Review → "Run it and show me its tools"**. Its absence means "not approved yet", not "misconfigured" — nothing starts until you approve it.

### Verify everything at once

```bash
./scripts/mcp_doctor.sh
```

Checks the launcher, the installed per-user launcher and its no-write doctor, the real MCP handshake, the write policy in the client config, the IDE service and its bind address, and Freebuff's config. Exit code `0` means healthy.

---

## Write access is off by default

Writes are prepared, not enabled. When you *do* want a controlled target:

```bash
./scripts/mcp_write_toggle.sh status             # what is in effect now
./scripts/mcp_write_toggle.sh enable --i-authorize   # writes ON, one project only
./scripts/mcp_write_toggle.sh disable            # back to read-only
```

The write-mode toggle never widens the workspace scope. Project and operation allowlists still apply. On each side-effecting call, `approve=true` requests operator confirmation; it is not authorization.

---

## Security model

There is no listening socket. The bridge reads stdin and writes stdout; the only network calls it makes are loopback probes it is explicitly asked for. These refusals were taken from live MCP calls (see `bridge_audit.jsonl` in `BRIDGE_DATA_DIR`):

| Attempt | Result |
| --- | --- |
| `ide_write_file` while read-only | `{"ok": false, "error": {"code": "READ_ONLY"}}` |
| `ide_read_file` with `../../../etc/passwd` | `PATH_DENIED` (escapes workspace root) |
| `ide_read_file` on `.env`, `.git`, `.venv`, `*.pem` | `PATH_DENIED` (protected) |
| `service_status` on `169.254.169.254` | `rejected: only loopback hosts are allowed` |
| `ide_run_task` with `task="rm -rf /"` | `TASK_NOT_FOUND` (must be a discovered task) |
| `ide_stop_server` on an untracked pid | `PID_NOT_TRACKED` (never signals foreign processes) |

Defences worth naming explicitly:

- **Symlinks are resolved** before the containment check, so a link inside the workspace pointing outside cannot be used to escape it.
- **Task iteration** comes from parsing `package.json`, `Makefile`, `pyproject.toml` and `scripts/*.sh` — never from model input.
- **Project code runs under bubblewrap** for tasks, builds, LSP servers, imported MCP servers and detached dev servers. Filesystems are read-only except approved write scope, `HOME` and `TMPDIR` use private scratch space, and host secrets are filtered. Imported MCP servers and LSP servers are network-disabled by default; `ide_start_server` keeps host network so a dev server can listen on loopback and is bounded by a lifetime limit.
- **Imported tools obey operator policy** and are refreshed into the MCP surface after `bridge_registry_refresh`. Preview and artifact reports refuse `.env`, VCS files and escaping symlinks.
- **Child processes get a minimal environment**, and server processes are only ever signalled if this bridge started them.
- **Sizes are capped** (256 KiB read, 1 MiB write, 20 000 chars of output, 300 s task timeout) so a single call cannot exhaust the context window.

---

## Testing

```bash
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q   # bridge
.venv/bin/python -m pytest tests/ide_server -q                       # IDE backend
```

- **231 bridge tests** (5 conditional skips when optional toolchains/LSP fixtures are absent) — real files, real subprocesses, real MCP stdio, sandbox checks, imported-tool policy, warm LSP pooling, adapter fixtures, security/concurrency tests, plus code intelligence, durable jobs, lifecycle/scaffolds, grants, artifacts/previews, client profiles/wizard and upgrade acceptance gates.
- **83 IDE backend tests** — path scoping, the action gate, API integration, memory, tool-tier gates, and a live MCP call test.

Both suites run on the standard library plus what the two requirement files declare. No mocks stand in for hardware or for the MCP transport.

---

## Layout

```
.
├── tim-mcp-bridge/            # the MCP server package
│   ├── src/bridge/server.py   #   tool surface (64 native tools)
│   ├── src/bridge/workspace.py#   path scoping, policy, audit, execution
│   └── tests/                 #   contract tests
├── src/ide_server/            # read-only IDE backend (FastAPI) + its MCP client
├── tests/ide_server/          # IDE backend tests
├── tim_lab_mcp_ide.html       # the single-page IDE UI
├── scripts/
│   ├── run_bridge.sh          # repo launcher used by probes and the installer
│   ├── install_bridge.sh      # per-user install/update/uninstall/status/rollback
│   ├── run_ide.sh             # IDE backend launcher
│   ├── start_stack.sh         # start/status/stop helper
│   ├── antigravity-bridge     # Antigravity CLI wrapper with read-only allow-list
│   ├── mcp_probe.py           # real MCP handshake + real tool calls
│   ├── mcp_doctor.sh          # one-command health check
│   └── mcp_write_toggle.sh    # controlled write access (off by default)
├── docs/WORKFLOW_GUIDE.md     # compact inspect → search → plan → run guide
├── docs/images/               # pictures used in this README
├── docs/                      # security, install, adapter, editing and build docs
├── START_HERE.md              # operator guide: open, start, check, reconnect
├── FREEBUFF_MAINTENANCE_PROMPT.md
└── AGENTS.md                  # how this repo is built and tested
```

---

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Doctor says `sandbox` failed | bubblewrap cannot see the interpreter, for example when the checkout is under `~/.config` | keep the checkout in a normal directory such as `/home/monolith/JAWBS/tim-mcp-bridge`; check `bwrap` is installed |
| `python3 -m venv` fails with `ensurepip is not available` | the OS Python has no `python3-venv` package | use `uv` (`~/.local/bin/uv venv ...`) or install `python3-venv` with admin rights |
| Desktop shortcut closes at once | `xterm` is not installed | use a terminal that exists (`ptyxis`, `gnome-terminal`) and keep the window open with `read -p` |
| `ide_status` says `reachable: false` | IDE service stopped | `systemctl --user start tim-mcp-ide` |
| Bridge answers `READ_ONLY` | read-only policy is on | see [Write access is off by default](#write-access-is-off-by-default) |
| Bridge answers `APPROVAL_REQUIRED` | `approve=true` missing | repeat the call with `approve=true` |
| Bridge answers `WRITE_SCOPE` | path outside the allowed project | edit inside `mcp-integration-test`, or widen `BRIDGE_WRITE_ALLOW` |
| Port 8787 already in use | another process took it | `ss -ltnp` to find it, or set `IDE_PORT` in the service unit |
| Freebuff shows no bridge tools | `tim-bridge` was not approved in Desktop | **Integrations → Custom → Review → Run it and show me its tools** |

---

## Limitations

Being precise about what this does **not** do:

- **The IDE page loads Tailwind and Google Fonts from CDNs.** The backend and the MCP path are entirely local, but the UI is not offline-capable.
- **Write access is implemented and tested but deliberately left off.** `enable --i-authorize` is the only thing that changes that.
- **Imported MCP servers are trusted operator code.** The bridge sandboxes them, filters secrets and limits writes to approved scope, but it does not audit their source. Configure only servers you trust; network access is off unless the config sets `network: true`.
- **The legacy dev server shares the host network.** `ide_start_server` isolates files and secrets under bubblewrap, but it keeps host network so a dev server can listen on loopback. Prefer `build_preview_start` for static previews and `build_run` for checks.
- **The MCP SDK range is pinned to tested 2.3.x.** The bridge uses a small compatibility adapter for dynamic imported tools; see `tim-mcp-bridge/src/bridge/sdk_compat.py`.
- **The IDE backend's Gemini chat panel is optional** and separate from the MCP path; this repository's focus is the bridge, not the chat UI.
