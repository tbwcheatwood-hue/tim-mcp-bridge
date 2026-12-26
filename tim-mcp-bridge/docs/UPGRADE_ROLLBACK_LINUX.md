# Upgrade and Rollback Procedure for the Local Linux Installation

This procedure is safe for an existing per-user installation. It preserves
`~/.local/share/tim-mcp-bridge`, client configs in `~/.agents/mcp.json`,
`~/.freebuff/mcp.json` and `~/.lmstudio/mcp.json`, and the current checkout
until the new revision passes checks. Do not run the upgrade steps until the
operator approves the switch.

Recorded layout on this machine (verify before use):

| Item | Value |
| --- | --- |
| Source checkout | `/home/monolith/JAWBS/tim-mcp-bridge` |
| Launcher | `/home/monolith/.local/bin/tim-mcp-bridge` |
| Launcher target | `/home/monolith/JAWBS/tim-mcp-bridge/scripts/run_bridge.sh` |
| Per-user data | `/home/monolith/.local/share/tim-mcp-bridge` |
| Install metadata | `/home/monolith/.local/share/tim-mcp-bridge/.install_state.json` |
| Bridge virtualenv | `/home/monolith/JAWBS/tim-mcp-bridge/tim-mcp-bridge/.venv` |

## 1. Record and back up the current state

```bash
cd /home/monolith/JAWBS/tim-mcp-bridge
git rev-parse HEAD > /tmp/tim-bridge-revision-before.txt
git status --porcelain > /tmp/tim-bridge-status-before.txt
mkdir -p /tmp/tim-bridge-upgrade-backup
cp -a ~/.local/bin/tim-mcp-bridge /tmp/tim-bridge-upgrade-backup/launcher
cp -a ~/.local/share/tim-mcp-bridge/.install_state.json /tmp/tim-bridge-upgrade-backup/
cp -a ~/.local/share/tim-mcp-bridge /tmp/tim-bridge-upgrade-backup/data
for f in ~/.agents/mcp.json ~/.freebuff/mcp.json ~/.lmstudio/mcp.json; do
  [ -f "$f" ] && cp -a "$f" /tmp/tim-bridge-upgrade-backup/
done
```

The backup copy of the data directory is read-only reference material. Keep it
outside the checkout.

## 2. Stage the new revision separately

Do not overwrite the live checkout while clients may spawn it. Use a separate
worktree or clone:

```bash
git -C /home/monolith/JAWBS/tim-mcp-bridge worktree add \
  /home/monolith/JAWBS/tim-mcp-bridge-next <new-revision-or-branch>
cd /home/monolith/JAWBS/tim-mcp-bridge-next
export BRIDGE_STAGE="$PWD"
```

Create an isolated bridge virtualenv for the staged checkout:

```bash
python3 -m venv tim-mcp-bridge/.venv || uv venv tim-mcp-bridge/.venv --python 3.14
tim-mcp-bridge/.venv/bin/python -m pip install -r tim-mcp-bridge/requirements.txt
```

## 3. Verify the staged revision without touching live state

```bash
cd "$BRIDGE_STAGE"
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q
tim-mcp-bridge/scripts/bridge_setup_wizard.py --json \
  --workspace "$BRIDGE_STAGE" \
  --launcher "$BRIDGE_STAGE/scripts/run_bridge.sh" \
  --data-dir "$(mktemp -d)"
```

The wizard uses a temporary workspace and data directory for the MCP handshake
and read checks. Add `--test-mutation` only if you want to test approval in a
second disposable workspace. It does not touch the live data directory or
client configs.

Run the probe with a disposable data dir so live audit logs stay unchanged:

```bash
BRIDGE_DATA_DIR="$(mktemp -d)" \
BRIDGE_WORKSPACE="$BRIDGE_STAGE" \
tim-mcp-bridge/scripts/mcp_probe.py
```

## 4. Switch the launcher only after verification

The installer writes the stable launcher and install metadata atomically, and
`update` keeps existing data, audit logs and install timestamps. Because the
generated launcher points at the checkout's `scripts/run_bridge.sh`, point the
launcher at the staged checkout:

```bash
cd "$BRIDGE_STAGE"
./scripts/install_bridge.sh update \
  --bin-dir "$HOME/.local/bin" \
  --data-dir "$HOME/.local/share/tim-mcp-bridge" \
  --workspace /home/monolith/JAWBS/tim-mcp-bridge
```

Inspect the generated launcher and confirm it executes the staged checkout's
`scripts/run_bridge.sh`. Then check:

```bash
~/.local/bin/tim-mcp-bridge --doctor
~/.local/bin/tim-mcp-bridge --version
tim-mcp-bridge/scripts/bridge_setup_wizard.py --json \
  --workspace /home/monolith/JAWBS/tim-mcp-bridge
```

Clients spawn the launcher on demand. Restart Freebuff, Source Forge or LM
Studio if they cache a running child process. Do not change client config
unless the migration guide requires it; existing configs remain compatible.

## 5. Rollback

Rollback restores the launcher and metadata. It does not delete live data or
client configs.

```bash
# Stop clients that hold a bridge child process, or let them exit.
cp -a /tmp/tim-bridge-upgrade-backup/launcher ~/.local/bin/tim-mcp-bridge
chmod +x ~/.local/bin/tim-mcp-bridge
cp -a /tmp/tim-bridge-upgrade-backup/.install_state.json \
  ~/.local/share/tim-mcp-bridge/.install_state.json
```

If the previous revision is still in the original checkout, point the launcher
back with the original installer:

```bash
cd /home/monolith/JAWBS/tim-mcp-bridge
./scripts/install_bridge.sh update \
  --bin-dir "$HOME/.local/bin" \
  --data-dir "$HOME/.local/share/tim-mcp-bridge" \
  --workspace /home/monolith/JAWBS/tim-mcp-bridge
```

Verify rollback:

```bash
~/.local/bin/tim-mcp-bridge --doctor
~/.local/bin/tim-mcp-bridge --version
tim-mcp-bridge/scripts/mcp_probe.py
```

Remove the staged worktree after rollback or after a successful upgrade:

```bash
git -C /home/monolith/JAWBS/tim-mcp-bridge worktree remove \
  /home/monolith/JAWBS/tim-mcp-bridge-next
```

Do not delete `/tmp/tim-bridge-upgrade-backup` until the operator confirms the
upgrade is stable.

## 6. Preserved data checklist

- `~/.local/share/tim-mcp-bridge/bridge_audit.jsonl`
- `~/.local/share/tim-mcp-bridge/bridge_runs.jsonl`
- `~/.local/share/tim-mcp-bridge/edits/` (undo records)
- `~/.local/share/tim-mcp-bridge/.install_state.json`
- Client configs and Desktop approval files

If the live data directory contains `memory.db`, keep it in place. Neither
`update` nor the wizard replaces it. The `rollback` subcommand of
`install_bridge.sh` restores state saved before a legacy migration; use it only
for migration rollback, not as a substitute for the launcher backup above.
