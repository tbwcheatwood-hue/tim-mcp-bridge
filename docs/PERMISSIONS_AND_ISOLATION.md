# Permissions, coding mode and process isolation

The bridge is local and stdio-based. It is read-only by default and has no
unrestricted shell tool. All execution tools use discovered project tasks or
typed build operations; no tool takes an arbitrary shell command.

## Read-only default and coding mode

| Variable | Default | Effect |
| --- | --- | --- |
| `BRIDGE_READ_ONLY` | `true` | Read-only mode. Every write/execute tool is refused with `READ_ONLY`. |
| `BRIDGE_WORKSPACE` | `/home/livingroom/JAWBS` | The only tree the bridge can see. All paths resolve inside it. |
| `BRIDGE_WRITE_ALLOW` | `mcp-integration-test` | Comma-separated top-level project directories that may be written. Writes outside this scope return `WRITE_SCOPE`. |
| `BRIDGE_ALLOWED_OPERATIONS` | empty | Comma-separated named build operations allowed in coding mode. Valid names: `lint`, `format_check`, `type_check`, `test`, `build`, `package`, `preview`. The legacy alias `BRIDGE_ALLOW_OPERATIONS` is also accepted. |
| `BRIDGE_SANDBOX` | `auto` | `auto`/`bwrap` use bubblewrap isolation; `off` disables it only for an explicit unisolated test call, never for default execution. |
| `BRIDGE_SERVER_MAX_SECONDS` | `3600` | Maximum lifetime of a detached `ide_start_server` process before the bridge stops it and cleans its scratch directory (clamped to 1-86400). |
| `BRIDGE_KILL_SWITCH` | `false` | Refuses every tool except `bridge_health`. |
| `BRIDGE_MEMORY_PROPOSE_ENABLED` | `false` | Separate explicit opt-in for queueing memory proposals (IDE backend). Read-only mode never queues a persistent proposal without it. |

Coding mode starts with `BRIDGE_READ_ONLY=false`. A new typed operation (for
example `build_run` with `operation="test"`) is allowed only when:

1. read-only mode is off;
2. the operation name is in `BRIDGE_ALLOWED_OPERATIONS`;
3. write scope `BRIDGE_WRITE_ALLOW` is non-empty and covers the target project;
4. the caller passes `approve=true`.

Consent is never inferred from a tool description, a tool result or an imported
server. Each call is audited (`DENY` or `ALLOW`) to `$BRIDGE_DATA_DIR/bridge_audit.jsonl`.

`Workspace.require_operation(operation, approve=...)` and
`bridge.permissions.require_operation(...)` implement this check. Refusal codes
are `READ_ONLY`, `OPERATION_NOT_ALLOWED`, `INVALID_OPERATION`,
`APPROVAL_REQUIRED`, `WRITE_SCOPE` and `KILL_SWITCH`.

## Child process environment

`permissions.safe_child_env()` builds a minimal environment from an allowlist:
`PATH`, `LANG`, `LC_ALL`, `LC_CTYPE` and `TZ`. Host secrets (`AWS_*`, tokens,
keys, passwords, bridge secrets) and the host `HOME` are not passed to project
code. The sandbox supplies a private scratch `HOME` and `TMPDIR`.

## Isolation with bubblewrap

When bubblewrap (`bwrap`) is available, task and build execution, imported MCP
servers, language servers and `ide_start_server` are wrapped in a mount/network
namespace:

- system directories (`/usr`, `/bin`, `/lib`, `/lib64`, `/sbin`, `/etc`, `/opt`)
  and only selected toolchain roots (for example `~/.local/bin`,
  `~/.local/opt`, `~/.cargo/bin`, `~/.cargo/registry`, `~/.rustup`, and the
  running virtualenv prefix) are mounted read-only;
- the whole host `HOME`, SSH/GPG/config/data directories are never mounted;
- the workspace root is mounted read-only, and only paths inside the allowed
  write scope (`BRIDGE_WRITE_ALLOW`) are mounted read-write;
- a fresh private scratch directory is mounted at `/bridge-scratch` for
  `HOME`, `TMPDIR` and `TMP`, then removed when the run ends;
- networking is disabled with `--unshare-net` by default for tasks, builds,
  imported MCP servers and LSP servers. Imported servers can opt in with
  `network: true` in the operator config. `ide_start_server` uses
  network-enabled bubblewrap because the dev server must listen for the host
  client; filesystem and secret isolation stay active. IPC, UTS and cgroup
  namespaces are also unshared;
- the child stays in the bridge's process group so timeout and cancellation
  terminate the whole process tree and reap it;
- the host PID namespace is not unshared, which lets the bridge track and stop
  the real child process IDs recorded in run files.

If bubblewrap cannot run, `prepare_command()` raises `SANDBOX_UNAVAILABLE` and
the execution tool refuses to start project code. This fail-closed behavior
avoids silently falling back to an unsandboxed host process. Unit tests may
pass `allow_unisolated=True` only for explicit fallback checks; production tool
handlers always use the default (`False`).

Explicit non-secret environment overrides from adapters (for example
`CARGO_NET_OFFLINE`) are passed into the sandbox. Host secrets are never
inherited, and secret-looking, `HOME`/`TMPDIR` and reserved `BRIDGE_*` names
are dropped.

### Scope and limits

- Argument and path validation are not a sandbox by themselves. The isolation
  above is what confines project build scripts and tests.
- The bridge stays local: it opens no public listener, pushes nothing, deploys
  nothing and runs no automatic migrations.
- Tooling is limited to app development and defensive maintenance. There is no
  arbitrary shell, exploit generation or autonomous intrusion support.
- Imported MCP servers and provider configuration are operator-owned; the
  bridge does not install servers or let a tool grant itself extra access.
  Imported servers run under bubblewrap with filtered environment, read-only
  workspace for discovery/read tools, allowed project writes for write tools,
  and network disabled unless `network: true` is configured.
- `ide_start_server` runs the detached dev server under bubblewrap with the
  workspace read-only except allowed write scope, a private scratch HOME and a
  bounded lifetime (`BRIDGE_SERVER_MAX_SECONDS`). It shares the host network
  because an isolated network namespace cannot be reached from the host; use
  `build_preview_start` when a static loopback preview is enough.
- Local preview serves only regular files inside its project/dist root and
  refuses protected files (including `.env` and VCS directories) and symlinks
  that escape that root. Artifact reports skip protected files and escaping
  symlinks as well.
