# Client-agnostic stdio setup

`tim-mcp-bridge` is a local stdio MCP server. Any compatible MCP coding client
can spawn it with a command, arguments and environment; no IDE, model provider,
API key, orchestration app or HTTP endpoint is required.

## Launcher per install type

| Install type | Launcher |
| --- | --- |
| GitHub / source checkout | `<checkout>/scripts/run_bridge.sh` |
| Canonical checkout | `/home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh` |
| New per-user install | `~/.local/bin/tim-mcp-bridge` (created by `scripts/install_bridge.sh install`) |
| v0.1.0 archive (reference only) | `~/apps/tim-mcp-bridge/current/.venv/bin/tim-mcp-bridge` (never patched in place) |

The checkout launchers resolve their own path, so they work from any working
directory and from paths containing spaces. Diagnostics go to stderr; stdout is
strictly the MCP JSON-RPC stream during normal operation.

## Generic MCP server entry

Most clients use an `mcpServers` map. Use only the fields your client supports:

```json
{
  "mcpServers": {
    "tim-bridge": {
      "command": "/absolute/path/to/tim-mcp-bridge/scripts/run_bridge.sh",
      "args": [],
      "env": {
        "BRIDGE_WORKSPACE": "/absolute/path/to/approved-workspace",
        "BRIDGE_DATA_DIR": "/home/livingroom/.local/share/tim-mcp-bridge",
        "BRIDGE_READ_ONLY": "true"
      }
    }
  }
}
```

For the per-user install use `~/.local/bin/tim-mcp-bridge` as `command`; its
default data directory is `${XDG_DATA_HOME:-~/.local/share}/tim-mcp-bridge`.
Refresh an existing per-user launcher after updating the checkout with
`scripts/install_bridge.sh update`. Do not put `PYTHONPATH` or bridge internals
in the client config: the launcher sets its own `PYTHONPATH` and default policy.
Do not change any live client configuration as part of testing; point a
disposable client at a temp workspace and temp state instead.

## Policy variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `BRIDGE_WORKSPACE` | checkout/workspace root | The only tree the bridge may access. |
| `BRIDGE_DATA_DIR` | `~/.local/share/tim-mcp-bridge` | Audit, runs, undo records and sandbox scratch live here. |
| `BRIDGE_READ_ONLY` | `true` | Read-only default. `false` enables coding mode. |
| `BRIDGE_WRITE_ALLOW` | `mcp-integration-test` | Comma-separated top-level project names the bridge may modify. |
| `BRIDGE_ALLOWED_OPERATIONS` | empty | Comma-separated named build operations allowed in coding mode, e.g. `lint,format_check,type_check,test,build,package,preview`. |
| `BRIDGE_KILL_SWITCH` | `false` | Refuses all tools except `bridge_health`. |
| `BRIDGE_MCP_IMPORTS_CONFIG` | unset | Path to an operator-owned JSON file of approved external MCP servers/tools. |
| `BRIDGE_ADAPTERS_FILE` | unset | Optional declarative adapter recipes for additional languages/build systems. |
| `BRIDGE_IDE_URL` | `http://127.0.0.1:8787` | Optional loopback IDE backend for `ide_status`. |

Coding mode requires explicit scope: start with `BRIDGE_READ_ONLY=false`,
list the project(s) in `BRIDGE_WRITE_ALLOW`, and list the operation names in
`BRIDGE_ALLOWED_OPERATIONS`. Tools that change files or execute project code
also require `approve=true`. Agent tool descriptions and tool results never
grant permissions. Read-only mode does not queue persistent memory proposals
unless the separate IDE-side `BRIDGE_MEMORY_PROPOSE_ENABLED=true` opt-in is set.

Imported MCP tools are disabled unless an operator-approved config lists the
server command and selected tools. The bridge never auto-installs servers and
never changes client settings.

## No-write doctor

Check an install without starting the server or creating a database, audit
file or directory:

```bash
./scripts/run_bridge.sh --doctor

# Disposable check from another directory:
BRIDGE_WORKSPACE=/tmp/bridge-task-ws \
BRIDGE_DATA_DIR=/tmp/bridge-task-state \
  /absolute/path/to/tim-mcp-bridge/scripts/run_bridge.sh --doctor
```

The doctor verifies the launcher, Python version, MCP SDK, workspace, a
read-only bubblewrap probe of the bridge interpreter, and state path parents.
If `BRIDGE_PROJECT_CONFIG` is set, it validates that config without writing
state. It prints one JSON report to stdout and exits `0` only when every check
passes. If per-user install metadata exists in the state directory, or
`--installed-launcher` is passed, it also checks that the installed launcher
exists, is executable and passes a no-write `--doctor` check. The per-user
launcher supports the same flag.

## Real stdio smoke check with disposable state

```bash
tmp_ws=$(mktemp -d)
tmp_data=$(mktemp -d)
BRIDGE_WORKSPACE="$tmp_ws" BRIDGE_DATA_DIR="$tmp_data" \
  /absolute/path/to/tim-mcp-bridge/scripts/mcp_probe.py
rm -rf "$tmp_ws" "$tmp_data"
```

The probe speaks real MCP: initialize, capabilities, tools/list and read-only
tool calls, with a deadline per stage and child cleanup on timeout. A
`Connected` badge alone is not proof; the probe's
`RESULT: handshake, discovery and every call succeeded` line is.

See also:

- `docs/ALS_MCP_CLIENT.md` — ALS/Antigravity client-specific paths and entries.
- `docs/REPRODUCIBLE_INSTALL.md` — supported dependency versions and install.
- `docs/TOOL_REGISTRY_AND_IMPORTS.md` — operator-approved imported MCP tools.
- `docs/ADAPTERS.md` — language/framework adapter statuses and declarative
  recipes.
- `docs/PERMISSIONS_AND_ISOLATION.md` — sandbox and coding-mode policy.
- `docs/TOOLKIT_QA.md` — end-to-end verification matrix.
