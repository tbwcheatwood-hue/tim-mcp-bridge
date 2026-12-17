# Build Runner and Agent Workflow

The build runner turns adapter-discovered project tasks into typed MCP tools so
any compatible coding client can plan a change, run checks, read structured
diagnostics, revise a patch, rerun checks and verify a real artifact without a
specific IDE, model provider or orchestration app.

It uses only adapter-discovered `argv` commands. There is no arbitrary shell
tool and no client-supplied command string.

## Tool surface

| MCP tool | Runner method | Permission | Purpose |
| --- | --- | --- | --- |
| `build_plan` | `plan(project, operation, variant=None)` | read | Show discovered commands, setup command, working directory, adapter status, approval/sandbox status. Executes nothing. |
| `build_run` | `run(project, operation, approve=false, timeout_seconds=None, workflow_id=None, budget_seconds=None, max_runs=None, variant=None)` | write + execute | Run one validated typed task and return exit code, bounded output, structured diagnostics, artifacts and budget usage. |
| `build_cancel` | `cancel(run_id, approve=false)` | write + execute | Terminate an in-flight build process group, reap it, and mark the run cancelled. |
| `build_preview_start` | `preview_start(project, port=0, approve=false)` | write + execute | Serve a built `dist/` directory or project root on `127.0.0.1` only. |
| `build_preview_stop` | `preview_stop(preview_id, approve=false)` | write + execute | Stop a bridge-started preview server. |
| `build_adapters` | `adapters_catalog(project=None)` | read | Show adapter/toolchain verification status, detected projects and typed tasks. |

Typed operation names are `lint`, `format_check`, `type_check`, `test`,
`build`, `package` and `preview` (`bridge.contracts.Operation`).

## Policy and approvals

Coding mode is off unless the bridge is started with `BRIDGE_READ_ONLY=false`.
`build_run`, `build_cancel` and preview tools require:

1. a non-empty explicit `BRIDGE_WRITE_ALLOW` containing the project top-level
   directory (or `.` for the workspace root);
2. the operation name listed in `BRIDGE_ALLOWED_OPERATIONS` (comma-separated,
   for example `BRIDGE_ALLOWED_OPERATIONS=test,lint,build,package,preview`);
3. `approve=true` for the call;
4. a validated adapter task captured inside the requested project directory.

Task plans mark untrusted project scripts and dependency download tasks with
`trusted: false`, `downloads: true` and `requires_approval: true`. The bridge
still requires `approve=true` for every build execution, including trusted
compiler invocations.

Execution uses the sandbox module (`bridge.sandbox.prepare_command`) when
available. The sandbox restricts filesystem access to read-only system/toolchain
paths plus the approved workspace/project write path, uses a private scratch
home/temp directory, and disables network access by default (`--unshare-net`
with bubblewrap on Linux). If the sandbox module is unavailable (for example in
an isolated unit-test worktree), the runner reports `sandbox.isolated: false`
instead of claiming isolation. The final integrated tree ships the real
sandbox.

Failures are structured `BridgeError` results:

- `READ_ONLY` — read-only mode;
- `OPERATION_NOT_ALLOWED` — operation missing from `BRIDGE_ALLOWED_OPERATIONS`;
- `WRITE_SCOPE` — project outside `BRIDGE_WRITE_ALLOW`;
- `APPROVAL_REQUIRED` — `approve=false`;
- `INVALID_OPERATION` / `NOT_A_DIRECTORY` / `PATH_DENIED` — bad input or escaping cwd;
- `TOOLCHAIN_MISSING` / `TASK_UNAVAILABLE` — no runnable task, no spawn;
- `BUDGET_EXCEEDED` — workflow run/time budget exhausted;
- `SANDBOX_UNAVAILABLE` — isolation unavailable and unisolated execution refused.

## Planning and discovery

`build_plan` calls the adapter registry without executing project code:

```json
{
  "project": "cli_app",
  "operation": "test",
  "available": true,
  "selected_task": "python:pytest",
  "command": "/path/to/python -m pytest -q",
  "setup_command": null,
  "cwd": "cli_app",
  "requires_approval": false,
  "approval_required": true,
  "tasks": [
    {
      "task_id": "python:pytest",
      "adapter": "python",
      "operation": "test",
      "argv": ["/path/to/python", "-m", "pytest", "-q"],
      "cwd": "cli_app",
      "trusted": true,
      "downloads": false,
      "artifacts": [],
      "available": true,
      "validation_errors": []
    }
  ],
  "adapter_statuses": {"python": {"status": "verified"}},
  "sandbox": {"backend": "bwrap", "available": true, "isolated": true, "network": "disabled"},
  "warnings": []
}
```

Tasks with a configure step (for example CMake) include `setup_argv` and
`setup_command`. Setup runs first; if setup fails or times out, the main command
is not run and the result has `stage: "setup"`.

## Execution, bounds and diagnostics

`build_run` streams stdout and stderr concurrently into bounded tail buffers
(`MAX_OUTPUT_CHARS` = 20,000 characters per stream). Memory use stays bounded
even for very large logs; the final lines are preserved and truncation is
reported with `truncated`, `stdout_truncated`, `stderr_truncated`,
`stdout_bytes` and `stderr_bytes`.

The runner returns:

- `run_id`, `status` (`completed`, `timed_out`, `cancelled`, `command_missing`),
  `outcome` (`ok`, `nonzero_exit`, `timed_out`, `cancelled`, `command_missing`);
- real `exit_code`, `nonzero_exit`, `timed_out`, `cancelled`;
- `diagnostics`: normalized `Diagnostic` objects with `severity`, `path`,
  `line`, `column`, `code`, `message`, `source` (up to 200 per run) parsed from
  pytest, Python, GCC/Clang, TypeScript, ESLint, Rust/Cargo, Dart, Go, PHP and
  generic `path:line:col: error:` output;
- `artifacts`: verified files for the task's artifact globs, each with
  workspace-relative `path`, `exists`, `bytes`, `sha256` and `pattern`;
- `plan`, `budget` and `sandbox` summaries.

On timeout or cancellation the runner sends `SIGTERM` to the child process
group, escalates to `SIGKILL` after a short grace period, reaps the process,
joins stream readers and cleans up sandbox scratch directories. `build_cancel`
sets the run's cancel event, signals the active process group, waits for the
run to record `cancelled`, and returns once cleanup completes.

Runs are appended to `bridge_runs.jsonl` and audited in `bridge_audit.jsonl`
using the existing log rotation/health behavior. Audit write failures remain
visible through `bridge_health` health fields.

## Workflow budget

`build_run` accepts `workflow_id`, `budget_seconds` and `max_runs`. Defaults
come from `BRIDGE_TASK_BUDGET_SECONDS` (300 s) and `BRIDGE_TASK_MAX_RUNS` (20)
for workflow id `"default"`. The budget is checked before spawning and the
elapsed duration is added after each run. Results include:

```json
{
  "workflow_id": "fix-tests",
  "runs_used": 2,
  "max_runs": 20,
  "seconds_used": 1.42,
  "budget_seconds": 300
}
```

Exceeding a run or time budget raises `BUDGET_EXCEEDED` before any process
starts.

## Agent workflow loop

A coding client can implement the full inspect → plan → edit → check → fix →
build loop with the native tools:

1. `ide_list_projects`, `ide_list_files`, `ide_read_file` (and navigation tools)
   inspect the project.
2. `build_plan(project, operation)` shows the exact command and working
   directory before anything runs; missing toolchains are reported, not faked.
3. `build_run(project, "test", approve=true, workflow_id="...")` returns a real
   failing exit code and structured diagnostics.
4. The client uses `ide_patch_preview` / `ide_patch_apply` (or `ide_write_file`)
   to make an approved patch.
5. `build_run` reruns the relevant check within the same workflow budget; repeat
   while diagnostics remain.
6. `build_run(project, "build" or "package", approve=true)` returns verified
   artifact paths and hashes.
7. Optionally `build_preview_start(project, approve=true)` serves the built
   `dist/` tree on `127.0.0.1`; verify it over loopback and call
   `build_preview_stop(preview_id, approve=true)`.

## Tests

`tim-mcp-bridge/tests/test_build_runner.py` uses a fake adapter registry and
real temporary projects/subprocesses to cover planning without execution,
read-only/approval/scope/operation gating, output bounds, real exit codes,
diagnostics parsing, setup steps, artifacts, timeout/cancel process-group
cleanup, workflow budgets, loopback-only preview start/stop, and the adapter
catalog.
