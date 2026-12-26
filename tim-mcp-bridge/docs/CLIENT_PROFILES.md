# Verified Client Profiles

Profiles are available from the bridge module and the wizard CLI:

```bash
tim-mcp-bridge/scripts/bridge_setup_wizard.py --list-profiles
tim-mcp-bridge/scripts/bridge_setup_wizard.py --print-profile source-forge
```

Each profile states its verification level honestly:

- `verified`: confirmed by local code or a real stdio handshake.
- `conditional`: supported when a documented version or operator setting is met.
- `unverified`: not confirmed on this machine; do not assume compatibility.

## Source Forge

Verification: **verified** (local source). Source Forge spawns the bridge
launcher over stdio and speaks newline-delimited JSON-RPC. It sets
`BRIDGE_WORKSPACE` to the selected workspace and enables writes only when the
operator enables them. It supports MCP elicitation for confirmation.

Configuration is in Source Forge settings; the wizard snippet is:

```json
{
  "mcpServers": {
    "tim-bridge": {
      "command": "~/.local/bin/tim-mcp-bridge",
      "args": [],
      "env": {
        "BRIDGE_READ_ONLY": "true",
        "BRIDGE_WRITE_ALLOW": "mcp-integration-test"
      }
    }
  }
}
```

## Freebuff Desktop and CLI

Verification: **verified** (documented and tested in this repository). Freebuff
reads `~/.agents/mcp.json` (project `.agents/mcp.json` overrides it). Desktop
keeps its own approval state in `~/.freebuff/mcp.json`, created only after the
operator approves the server in the UI. The wizard never writes that approval
file.

## Generic stdio MCP client

Verification: **verified** by the real handshake in `scripts/mcp_probe.py` and
the wizard. Any client that supports newline-delimited JSON-RPC over stdio can
spawn `~/.local/bin/tim-mcp-bridge`.

## LM Studio

Verification: **conditional**.

- The LM Studio app (>= 0.3.17) is an MCP host and reads a Cursor-style
  `mcpServers` `mcp.json`. On this machine `~/.lmstudio/mcp.json` was empty, so
  no server was configured when checked.
- The model-serving API is **not** an MCP client. OpenAI-compatible
  `/v1/chat/completions` supports custom tool calling, not MCP transport.
  LM Studio's native `/api/v1/chat` can attach configured MCP plugins when the
  operator enables the required server settings and authentication.
- Keep model serving, agent reasoning and tool execution separate. The
  reference harness uses LM Studio for reasoning and executes tool calls over
  a real MCP stdio session to the bridge.

## Temu Borg

Verification: **unverified**. No verified operator-configurable stdio MCP
client interface was confirmed for the current Temu Borg tool-client interface
on this machine. Use the profile only after confirming that the installed
version supports stdio MCP servers. An inference endpoint or internal RPC is
not MCP compatibility.

## Validating a configuration without writing

```python
from bridge.profiles import validate_profile_config
report = validate_profile_config("generic-stdio", "/path/to/mcp.json")
```

The validator checks structure, default read-only policy and rejects
secret-looking env keys or credential-like values. It never prints secret
values.

## Writing a configuration explicitly

```bash
tim-mcp-bridge/scripts/bridge_setup_wizard.py \
  --write-config /tmp/example-mcp.json \
  --profile generic-stdio
```

The wizard backs up an existing file, validates the merged result and refuses
to replace an existing `tim-bridge` entry unless `--force` is given.
