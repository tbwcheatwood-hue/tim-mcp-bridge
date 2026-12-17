# Reproducible install and no-write doctor

The bridge is local and stdio-only. Clients spawn `scripts/run_bridge.sh`; there
is no listener, daemon, or database to start.

## Supported dependency versions

Validated on 2026-12-17 on Ubuntu 26.04 (x86_64) with Python 3.14.4:

| Component | Supported range | Tested version |
| --- | --- | --- |
| Python | `>=3.10` | 3.14.4 |
| MCP Python SDK | `mcp>=2.3,<3` | 2.3.0 |
| HTTP client (IDE/tests) | `httpx>=0.27,<1` | 0.29.0 |
| IDE server (optional) | `fastapi>=0.115,<1` | 0.168.1 |
| IDE server (optional) | `uvicorn>=0.30,<1` | 0.58.0 |
| Tests | `pytest>=8,<9` | 8.4.2 |

The bridge server supports both the MCP SDK 1.x `FastMCP` API and the 2.x
`MCPServer` API; `pyproject.toml` and `requirements.txt` keep the range
`mcp>=2.3,<3`.

## Checkout install (reproducible)

After pulling new code, refresh an existing per-user launcher with:

```bash
./scripts/install_bridge.sh update
# also add desktop and application-menu shortcuts if not installed yet:
./scripts/install_bridge.sh update --desktop
```

From a fresh git checkout at the repository root:

```bash
python3 -m venv tim-mcp-bridge/.venv
tim-mcp-bridge/.venv/bin/python -m pip install --upgrade pip
tim-mcp-bridge/.venv/bin/python -m pip install -r tim-mcp-bridge/requirements.txt
```

Optional IDE backend and test dependencies:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-ide.txt
```

With `uv`, the equivalent setup is:

```bash
uv venv tim-mcp-bridge/.venv --python 3.14
uv pip install --python tim-mcp-bridge/.venv/bin/python -r tim-mcp-bridge/requirements.txt
uv venv .venv --python 3.14
uv pip install --python .venv/bin/python -r requirements-ide.txt
```

## No-write doctor

Run the doctor instead of the server when checking an install:

```bash
./scripts/run_bridge.sh --doctor
```

It prints one JSON report to stdout and exits `0` only when all checks pass.
It verifies:

- the launcher exists, is executable, and resolves its repository root;
- Python is `>=3.10`;
- the MCP SDK imports and reports its version and server API;
- the workspace root exists and is a directory;
- a read-only bubblewrap probe can run the bridge interpreter with the same
  toolchain mounts used for project commands;
- when `BRIDGE_PROJECT_CONFIG` is set, the project config is valid and its
  project root and tasks stay inside the workspace;
- state paths (`BRIDGE_DATA_DIR`, defaulting to the per-user data dir, plus
  memory, audit, and run-log paths) are valid and their nearest existing parent
  is writable;
- when install metadata exists in the state directory or `--installed-launcher`
  is passed, the installed per-user launcher exists, is executable and passes
  its own no-write `--doctor` check.

The doctor never starts the MCP server, never imports/instantiates the
workspace tools, and never creates a directory, database, audit log, or other
file. It is safe to run from any working directory, through a symlink, and from
a checkout whose path contains spaces. Optional overrides:
`--launcher PATH`, `--installed-launcher PATH`, `--workspace PATH`,
`--data-dir PATH`, or the environment variables `BRIDGE_LAUNCHER`,
`BRIDGE_WORKSPACE`, `BRIDGE_DATA_DIR`, `BRIDGE_INSTALLED_LAUNCHER`.

The launcher keeps stdout strictly for MCP JSON-RPC frames during normal
operation; diagnostics go to stderr. Only the explicit `--doctor` command
prints its JSON report to stdout.

## Verification checks

```bash
# Tool surface and policy without speaking MCP (may create state only when run)
./scripts/run_bridge.sh --selftest

# Real initialize -> tools/list -> tool calls over stdio
./scripts/mcp_probe.py

# Contract tests
.venv/bin/python -m pytest tim-mcp-bridge/tests -q
.venv/bin/python -m pytest tests/ide_server -q
```

`--doctor` is the only check that is guaranteed not to create state. The probe
spawns the real bridge and therefore writes its normal audit record in the
selected state directory.
