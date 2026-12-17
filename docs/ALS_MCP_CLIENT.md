# ALS MCP Client Setup

ALS (the Antigravity Language Server / `agy` CLI) reads MCP servers from two
JSON files that use the shared `mcpServers` map:

| Scope | Path |
| --- | --- |
| Global | `~/.gemini/config/mcp_config.json` |
| Workspace | `<workspace>/.agents/mcp_config.json` |

This document only describes the setup. It does not modify any ALS or other
client settings. Configure the file yourself, then restart or refresh
the ALS MCP server list. The bridge is local stdio only; do not add HTTP or
network listeners.

## Choose the launcher for the install type

Use the launcher that belongs to the copy you are running. Never point a client
at a temporary worktree or patch the installed v0.1.0 archive in place.

| Install type | `command` to configure |
| --- | --- |
| GitHub / source checkout | `<checkout>/scripts/run_bridge.sh` |
| Canonical checkout | `/home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh` |
| Installed v0.1.0 archive (compatibility reference) | `~/apps/tim-mcp-bridge/current/.venv/bin/tim-mcp-bridge` (or `current/.venv/bin/python -m bridge.server` with `cwd` set to `current`) |
| New per-user install | `~/.local/bin/tim-mcp-bridge` (created by the per-user installer) |

The per-user installer places the stable launcher at
`~/.local/bin/tim-mcp-bridge` and defaults `BRIDGE_DATA_DIR` to
`${XDG_DATA_HOME:-~/.local/share}/tim-mcp-bridge`, so user data does not live
inside the source checkout. Refresh that launcher after pulling changes with
`scripts/install_bridge.sh update`. Add `--desktop` to `install` or `update` to
create or refresh the desktop and application-menu shortcut. The checkout
launchers use the checkout's own `tim-mcp-bridge/.venv` interpreter and
default `BRIDGE_DATA_DIR` to `${XDG_DATA_HOME:-~/.local/share}/tim-mcp-bridge`
unless you set it.

## Example configuration

For the GitHub or development checkout launcher:

```json
{
  "mcpServers": {
    "tim-bridge": {
      "command": "/absolute/path/to/tim-mcp-bridge/scripts/run_bridge.sh",
      "args": [],
      "env": {
        "BRIDGE_WORKSPACE": "/absolute/path/to/workspace",
        "BRIDGE_READ_ONLY": "true",
        "BRIDGE_WRITE_ALLOW": "mcp-integration-test"
      }
    }
  }
}
```

For a new per-user install:

```json
{
  "mcpServers": {
    "tim-bridge": {
      "command": "/home/livingroom/.local/bin/tim-mcp-bridge",
      "args": [],
      "env": {
        "BRIDGE_WORKSPACE": "/home/livingroom/JAWBS",
        "BRIDGE_READ_ONLY": "true",
        "BRIDGE_WRITE_ALLOW": "mcp-integration-test"
      }
    }
  }
}
```

For the installed v0.1.0 archive (compatibility reference only):

```json
{
  "mcpServers": {
    "tim-bridge": {
      "command": "/home/livingroom/apps/tim-mcp-bridge/current/.venv/bin/tim-mcp-bridge",
      "args": [],
      "env": {
        "BRIDGE_MEMORY_DB": "/home/livingroom/apps/tim-mcp-bridge/data/memory.db",
        "BRIDGE_AUDIT_LOG": "/home/livingroom/apps/tim-mcp-bridge/data/audit.jsonl",
        "BRIDGE_READ_ONLY": "1",
        "BRIDGE_ACTIONS_ENABLED": "0",
        "BRIDGE_MODE": "live"
      }
    }
  }
}
```

Keep `BRIDGE_READ_ONLY` at its default (`true` / `1`) unless you explicitly
want writes enabled. Memory proposal creation in the updated code also needs
its separate opt-in; do not enable it for read-only use.

## Check the bridge without an agent loop or model calls

No model calls, chat turns or agent loops are needed to verify the setup.
From the checkout, with disposable state when you do not want to touch local
data:

```bash
# Launcher + Python + MCP SDK + state-path check; starts no server and creates no database or audit file.
./scripts/run_bridge.sh --doctor

# Real stdio initialize -> tools/list -> read-only tool calls, with a deadline per stage.
BRIDGE_WORKSPACE=/tmp/tim-bridge-ws \
BRIDGE_DATA_DIR=/tmp/tim-bridge-state \
  ./scripts/mcp_probe.py
```

For the per-user install use `~/.local/bin/tim-mcp-bridge --doctor` and point
`--server ~/.local/bin/tim-mcp-bridge` at the probe for the same check. The doctor also checks the bubblewrap sandbox probe, validates
`BRIDGE_PROJECT_CONFIG` when set, and verifies the installed launcher when
`--installed-launcher` or install metadata is present. A `RESULT: handshake,
discovery and every call succeeded` line is the proof that the configured
launcher spoke MCP; a client badge alone is not.
