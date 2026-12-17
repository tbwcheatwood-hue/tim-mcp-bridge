# Tool Registry and Operator-Approved MCP Imports

`tim-mcp-bridge` exposes one typed registry for its native tools and for tools
imported from other MCP servers. The registry is the single source of truth for
each tool's name, JSON input schema, source, capabilities, permissions and
health. Native tools are always available; imported tools are opt-in and
operator-controlled.

## Native tools

Native tools are registered with `ToolSpec` from
`tim-mcp-bridge/src/bridge/contracts.py`:

- `name`, `description`, `input_schema` and `handler`
- `permissions`: one or more of `read`, `write`, `execute`
- `capabilities`: free-form capability labels
- `source = "native"`, `source_id = "native"`
- `health = {"status": "ok" | "degraded" | "unavailable" | "schema_changed" | ...}`

Native names are reserved. `ToolRegistry.register()` refuses to overwrite an
existing tool name; native tools can never be replaced by an import.

## Imported MCP tools

Imports are enabled by one operator-owned JSON file pointed to by
`BRIDGE_MCP_IMPORTS_CONFIG`. The bridge never installs a server, never accepts a
command or configuration edit from a tool call, and never executes an
unapproved server. Tool descriptions, schemas and results cannot grant
permissions; permissions come only from this operator file.

### Configuration schema

```json
{
  "servers": {
    "docs": {
      "command": ["/usr/bin/python3", "/opt/mcp/docs_server.py"],
      "cwd": "optional-workspace-relative-directory",
      "approved": true,
      "approved_tools": ["search_docs", "read_doc"],
      "permissions": {
        "search_docs": ["read"],
        "read_doc": ["read"]
      },
      "approved_schema_hashes": {
        "search_docs": "optional-sha256-hex"
      },
      "timeout_seconds": 10,
      "network": false,
      "env": {
        "DOCS_ROOT": "docs"
      }
    }
  }
}
```

Rules:

- `command` must be a non-empty argv array of strings. No shell string is run.
- `approved` must be exactly `true`; otherwise the server is disabled and is
  never spawned.
- `cwd` (optional) must resolve inside the bridge workspace root and exist.
- `approved_tools` selects the imported tools. `"*"` selects every discovered
  tool. An unselected tool is visible in discovery but is not registered.
- `permissions` maps selected tools to `read`, `write` and/or `execute`.
  Missing entries default to `read` only. Invalid permission values make the
  server configuration invalid.
- `approved_schema_hashes` (optional) pins the reviewed input-schema hash for a
  tool. If the server's schema changes, the tool is blocked with
  `IMPORT_SCHEMA_CHANGED` until the operator sets the new hash in the file (or
  restarts the bridge after review).
- `timeout_seconds` applies to each JSON-RPC step and tool call (0.2 to 120
  seconds; default 10).
- `network` (or `allow_network`) is an optional boolean, default `false`.
  Imported server processes run under bubblewrap. With `network: false` they
  have no host network namespace. With `network: true` they may use the host
  network; this is explicit because some operator-approved servers need it.
  Other filesystem and environment isolation stays in place.
- `env` adds explicit non-secret variables. Host secrets are never inherited.
  Variables matching `KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASS`, `AUTH`,
  `COOKIE` or `CREDENTIAL`, `HOME`, and reserved `BRIDGE_*` names are dropped
  and reported by name only. The safe environment consists of `PATH`, `LANG`,
  `LC_ALL`, `LC_CTYPE`, `TZ`, `TMPDIR`, plus `BRIDGE_WORKSPACE`,
  `BRIDGE_READ_ONLY` and `BRIDGE_MODE=import`. The sandbox supplies a private
  `HOME` and `TMPDIR` under `/bridge-scratch`.
- Imported server commands run inside bubblewrap with the workspace mounted
  read-only for discovery and `read` tool calls. `write`/`execute` calls mount
  only the allowed `BRIDGE_WRITE_ALLOW` project paths read-write. The server
  script directory outside the workspace is mounted read-only so the approved
  command can start; host `HOME` secrets stay hidden. The sandbox fails closed
  when bubblewrap is unavailable.

If the file is missing, malformed, or lacks a `servers` object, no imports are
loaded and native tools keep working. A missing file reports as unconfigured.

### Name collisions

Imported tools are exposed under deterministic names:

```
mcp_<sanitized_server_id>__<sanitized_tool_name>
```

If that name is already reserved by a native tool or another import, the
registry appends `__2`, `__3`, ... without modifying the existing tool. The
resolved name, requested name and `conflict_resolved` flag are available in
registry metadata. Refreshing the same server/tool updates the existing
registry entry in place.

### Schema changes and unavailable servers

On discovery/refresh the bridge computes a SHA-256 hash of each tool's canonical
`inputSchema`. If a tool was previously imported with a different hash (or the
hash differs from `approved_schema_hashes`):

- the tool is registered or updated with health `schema_changed`;
- calls fail with `IMPORT_SCHEMA_CHANGED`, so changed descriptions cannot
  silently change behavior;
- native tools and unaffected imported tools continue to work.

If a server cannot start, exits early, or times out, its report status is
`unavailable`, previously imported tools from that source are marked
`unavailable`, and calls fail with `IMPORT_UNAVAILABLE`. Accepted schema/old
permissions are never taken from an unavailable or changed server.

### Permissions and workspace policy

Imported tools pass through the same rules as native tools:

- `read` tools work in read-only mode and must keep path arguments inside the
  workspace root, away from protected files such as `.env`, `.git` and keys.
  Their server subprocess sees a read-only workspace and a private scratch
  `HOME`/`TMPDIR`.
- `write` / `execute` tools require `BRIDGE_READ_ONLY=false`, `approve=true`,
  and (when they carry path arguments) the same `BRIDGE_WRITE_ALLOW` project
  scope as native writes. Their sandbox mounts only those approved project
  paths read-write. In read-only mode they fail with `READ_ONLY` even if
  `approve=true` or the remote description claims no approval is needed.
- The bridge-level `approve` flag is stripped before arguments are forwarded
  to the imported server.
- Common and named path keys (`path`, `paths`, `file`, `files`, `file_path`,
  `directory`, `directories`, `project`, `root`, `target`, `destination`,
  `dest`, `output`, `target_path`, `output_path`, `cwd`, and `_path`/`_file`/
  `_dir`/`_target`/`_dest`/`_output` suffixes) are resolved with the workspace
  path policy and refused with `PATH_DENIED` if they escape or target protected
  paths. Nested objects are scanned for path-like keys; content fields are not
  mistaken for paths.
- The `bridge_registry_list`, `bridge_registry_inspect`,
  `bridge_import_discover` and `bridge_registry_refresh` tools also obey
  `BRIDGE_KILL_SWITCH`. After `bridge_registry_refresh`, the MCP tool surface
  is rebuilt so changed schemas, descriptions and annotations take effect
  without restarting the bridge.

Argument schemas are validated before dispatch (required fields, primitive and
array/object types, enums, `additionalProperties: false`, and nested items).
Invalid calls fail with `INVALID_ARGUMENT`.

## Tool-surface helpers

The server wires these read-only native tools to the registry/import manager:

| Tool | Helper | Result |
| --- | --- | --- |
| `bridge_registry_list` | `registry_list(registry)` | count, native/imported counts, health counts, full tool records with schema, source, capabilities, permissions and health |
| `bridge_registry_inspect` | `registry_inspect(registry, name)` | one full tool record; `TOOL_NOT_FOUND` if absent |
| `bridge_import_discover` | `import_discover(manager, server_id=None)` | operator config status, server statuses, discovered schemas, selected flags, schema hashes; does not register or call tools |
| `bridge_registry_refresh` | `registry_refresh(manager)` | reloads the operator config, discovers approved servers and updates imported tools; reports status, conflicts, schema changes, imported and removed names |

Example server integration:

```python
from .mcp_imports import (
    McpImportManager,
    import_discover,
    registry_inspect,
    registry_list,
    registry_refresh,
)
from .registry import ToolRegistry

registry = ToolRegistry(ws)
manager = McpImportManager(ws, registry)
manager.refresh()
```

All four helpers return JSON-serializable dictionaries and raise
`bridge.workspace.BridgeError` with a stable code for refusals.

## Stdio client behavior

The import client speaks newline-delimited JSON-RPC over stdio using a spawned
argv list (no shell), `start_new_session=True`, bounded stderr capture and hard
deadlines for initialize, `tools/list` and `tools/call`. On a timeout or error
it sends `SIGTERM` to the process group, escalates to `SIGKILL` after a short
grace period, reaps the child and closes streams so no orphan remains.
Server notifications and unrelated responses are ignored; JSON-RPC errors are
reported as `IMPORT_RPC_ERROR`.

## Recovery and testing

If an import breaks, remove it or set `"approved": false` in the operator file
and call `bridge_registry_refresh` (or restart the bridge). Native tools do not
depend on imported servers. To re-enable a changed schema, review the new schema
in `bridge_import_discover` and add its `schema_hash` to
`approved_schema_hashes`, then refresh.

Tests live in `tim-mcp-bridge/tests/test_registry_imports.py` and use temporary
fake stdio servers and temporary operator config files. They cover native
registration/schema validation, collision handling, unapproved and broken
servers, schema drift and re-approval, selected tools, read-only/approval/scope
denials, secret-free environments, timeout cleanup and config removal.
