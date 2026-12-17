# Install Compatibility, Migration and Rollback

`tim-mcp-bridge` installs as a **per-user local stdio launcher** and keeps
runtime state outside the source checkout. Nothing here opens a network
listener, changes permissions, or touches an existing install unless you point
the commands at that directory explicitly.

## Layout and defaults

| Item | Default |
| --- | --- |
| Stable launcher | `~/.local/bin/tim-mcp-bridge` (`--bin-dir` or `BRIDGE_INSTALL_BIN`) |
| Per-user data dir | `${XDG_DATA_HOME:-~/.local/share}/tim-mcp-bridge` (`--data-dir` or `BRIDGE_DATA_DIR`) |
| Install metadata | `<data-dir>/.install_state.json` |
| Desktop shortcut (with `--desktop`) | `~/Desktop/TIM-MCP-Bridge.desktop` (`BRIDGE_DESKTOP_DIR`) |
| Application entry (with `--desktop`) | `~/.local/share/applications/tim-mcp-bridge.desktop` (`BRIDGE_APPLICATIONS_DIR`) |
| Migration backups | `<data-dir>/.backups/migrate-*` |
| Rollback archives | `<data-dir>/.backups/rollback-*` |

The generated launcher defaults `BRIDGE_DATA_DIR` to the per-user data dir,
never to the source checkout, preserves an explicit `BRIDGE_DATA_DIR`, and
executes the checkout's `scripts/run_bridge.sh "$@"`. It works from any working
directory and from absolute paths that contain spaces.

Example:

```bash
cd /path/to/tim-mcp-bridge
./scripts/install_bridge.sh install
# or pin paths explicitly:
./scripts/install_bridge.sh install \
  --bin-dir "$HOME/.local/bin" \
  --data-dir "$HOME/.local/share/tim-mcp-bridge" \
  --workspace /path/to/workspace \
  --desktop
```

Use `--workspace DIR` to embed a default `BRIDGE_WORKSPACE` in the launcher
(explicit `BRIDGE_WORKSPACE` at runtime still wins). The installer uses only
the Python standard library; the bridge itself needs Python 3.10+ and the
dependencies in `tim-mcp-bridge/requirements.txt` (`mcp>=2.3,<3`; tested with
Python 3.14.4 and MCP SDK 2.3.0). Recreate the bridge venv with:

```bash
python3 -m venv tim-mcp-bridge/.venv
tim-mcp-bridge/.venv/bin/python -m pip install -r tim-mcp-bridge/requirements.txt
```

## Update an existing per-user install

Use `update` to refresh the launcher script and install metadata after moving
the checkout or pulling new code. It keeps the existing data directory,
`memory.db`, audit logs, migrations and install timestamp. It does not touch
legacy state.

```bash
./scripts/install_bridge.sh update
# or pin paths explicitly:
./scripts/install_bridge.sh update \
  --bin-dir "$HOME/.local/bin" \
  --data-dir "$HOME/.local/share/tim-mcp-bridge" \
  --workspace /path/to/workspace
```

If `--bin-dir` or `--workspace` is omitted, `update` keeps the existing values
from `.install_state.json`. If desktop entries were installed, `update`
refreshes them too; pass `--desktop` on an existing install to add them, or
override their paths with `--desktop-dir` and `--applications-dir`. `update`
refuses to run when no install metadata exists; run `install` first. The update
is atomic for the launcher, desktop entries and metadata files.

## Desktop shortcut and uninstall

`--desktop` writes a desktop shortcut and an application-menu entry. Both open
an `xterm` window and run the installed launcher with `--doctor`. The paths are
recorded in `.install_state.json`, so `status` reports their existence and
`update` keeps them current.

```bash
./scripts/install_bridge.sh uninstall
./scripts/install_bridge.sh uninstall --purge-data
```

`uninstall` removes the launcher and any recorded desktop entries. It keeps
state files by default and clears the install metadata. `--purge-data` also
deletes the per-user data directory.

## v0.1.0 state compatibility

The v0.1.0 archive stores shared memory in `data/memory.db` (SQLite tables
`schema_migrations`, `memory_records`, `memory_proposals`) and redacted events
in `data/audit.jsonl`. Migration copies that state into the per-user data dir:

```bash
# SAFE: work on a COPY of the old data directory, never the live install.
./scripts/install_bridge.sh migrate \
  --legacy-data /path/to/copy-of-v0.1.0-data \
  --data-dir "$HOME/.local/share/tim-mcp-bridge"

# Or combine install + migration:
./scripts/install_bridge.sh install --legacy-data /path/to/copy-of-v0.1.0-data
```

What migration guarantees:

- The legacy directory is only copied to a private temporary staging area;
  SQLite never opens the original path. Its `memory.db` and `audit.jsonl`
  remain byte-for-byte unchanged.
- The database passes `PRAGMA integrity_check` and contains the required v0.1.0
  tables. All rows are verified to match after the copy, including every
  pending, approved and rejected proposal.
- `audit.jsonl` is copied with identical bytes.
- Any pre-existing files in the target data dir (`memory.db`, WAL/SHM sidecars,
  `audit.jsonl`) are copied into `.backups/migrate-*/` before the swap.

### Rollback

```bash
./scripts/install_bridge.sh rollback --data-dir "$HOME/.local/share/tim-mcp-bridge"
```

Rollback first archives the currently active migrated files under
`.backups/rollback-*/` (nothing is destroyed), then restores the pre-migration
target files. If the target was empty before migration, the active migrated
files are removed after archiving. The legacy source copy is never touched.

Use `status` to inspect launcher metadata, active files, backups and migration
history without changing anything:

```bash
./scripts/install_bridge.sh status --data-dir "$HOME/.local/share/tim-mcp-bridge"
```

## Safety rules

- **Do not run a migration against the live v0.1.0 install** (`~/apps/...` or
  any running production data directory). Copy its `memory.db` and `audit.jsonl`
  to a temporary directory first, then migrate the copy.
- Keep the original archive install intact as a compatibility reference.
- Do not overwrite the development checkout; this installer writes only the
  launcher path, the per-user data dir, its own backup directories and, with
  `--desktop`, the desktop and application-menu entries.

## Verification (no model or agent loop needed)

```bash
# 1. Installed launcher checks (read-only; --doctor verifies the installed launcher too)
"$HOME/.local/bin/tim-mcp-bridge" --doctor
"$HOME/.local/bin/tim-mcp-bridge" --selftest

# 2. Real MCP handshake + read-only tool calls, with disposable state
tmp_data=$(mktemp -d)
tmp_ws=$(mktemp -d)
BRIDGE_DATA_DIR="$tmp_data" BRIDGE_WORKSPACE="$tmp_ws" \
  /path/to/tim-mcp-bridge/scripts/mcp_probe.py
rm -rf "$tmp_data" "$tmp_ws"

# 3. Full regression suites
.venv/bin/python -m pytest tests/ide_server -q
(cd tim-mcp-bridge && ../.venv/bin/python -m pytest tests -q)
```

The doctor (`--doctor`) verifies the per-user launcher from install metadata or
`--installed-launcher` / `BRIDGE_INSTALLED_LAUNCHER` when present. It checks the
file exists, is executable and passes a no-write `--doctor` check. It never
creates state files.

The installer tests in `tim-mcp-bridge/tests/test_install_compatibility.py`
construct representative v0.1.0 databases and audit logs in temp directories and
verify migration, rollback, source preservation, spaces in paths, launch from
another working directory, read-only defaults, updates, desktop entries,
uninstall and per-user state routing.
