# Stage 12 Production Deployment Plan (Qualification PASS — Awaiting Tim Sign-Off)

**Status:** **Qualification `PASS`** (`evidence/qualification_report.md`) — awaiting Tim's explicit Stage 12 deployment approval. Do NOT modify host services or global configs until approved.

## 1. Qualified Release Artifact
- **Package / Version:** `tim-mcp-bridge` `0.1.0`
- **Qualified Candidate Commit:** `161ebcc5027b348bc093f694b7fc55c56884fb78`
- **Archive Path:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz`
- **Archive SHA-256:** `fb2115bfcd89129f7d026e7b16f7f1b3696f95a6cf32e3c9b424df2d43064fb5`
- **Target Host & OS:** `livingroom-MS-7E51` (`Ubuntu 26.04.1 LTS x86_64`)

## 2. Least-Privilege & Configuration Preservation Plan
- **Service Account:** Unprivileged user `livingroom` (no `sudo` / `root` required, no systemd unit installed unless separately approved, loopback `127.0.0.1` only).
- **Install Layout (Atomic Versioned Releases):**
  - Persistent runtime state: `$HOME/apps/tim-mcp-bridge/data/` (`memory.db`, `audit.jsonl`)
  - Versioned release root: `$HOME/apps/tim-mcp-bridge/releases/0.1.0/` (`.venv` built in-place at its final path — never `mv`'d after `uv sync`)
  - Active release symlink: `$HOME/apps/tim-mcp-bridge/current -> $HOME/apps/tim-mcp-bridge/releases/0.1.0`
- **Config Preservation:**
  - Preserve existing LM Studio desktop config, models, and `~/.lmstudio/mcp.json` (`WIRE_LM_STUDIO_AS_MCP_CLIENT=NO`).
  - Preserve global `~/.gemini/` settings; update project-scoped `.gemini/settings.json` only for the target deployed workspace with `"trust": false`, explicit `"includeTools"`, `"command": "$HOME/apps/tim-mcp-bridge/current/.venv/bin/python"`, `"cwd": "$HOME/apps/tim-mcp-bridge/current"`, and `"env": {"BRIDGE_MEMORY_DB": "$HOME/apps/tim-mcp-bridge/data/memory.db"}`.

## 3. Pre-Install Checksum & Backup Commands
```bash
cd /home/livingroom/JAWBS/tim-mcp-bridge
sha256sum -c dist/SHA256SUMS

# Back up previous current release symlink target & persistent SQLite DB if present
TS=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$HOME/backups/tim-mcp-bridge-$TS"
if [ -L "$HOME/apps/tim-mcp-bridge/current" ]; then
  readlink -f "$HOME/apps/tim-mcp-bridge/current" > "$HOME/backups/tim-mcp-bridge-$TS/prev_release_path.txt"
fi
if [ -f "$HOME/apps/tim-mcp-bridge/data/memory.db" ]; then
  "$HOME/apps/tim-mcp-bridge/current/.venv/bin/python" -m bridge.memory_admin \
    --db "$HOME/apps/tim-mcp-bridge/data/memory.db" \
    backup "$HOME/backups/tim-mcp-bridge-$TS/memory.db.bak"
fi
```

## 4. Post-Approval Install Commands
```bash
APP_ROOT="$HOME/apps/tim-mcp-bridge"
REL_DIR="$APP_ROOT/releases/0.1.0"
mkdir -p "$APP_ROOT/data" "$APP_ROOT/releases"

# Extract directly into final versioned directory BEFORE creating .venv
tar -xzf /home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz \
  -C "$APP_ROOT/releases"
mv "$APP_ROOT/releases/tim-mcp-bridge-0.1.0" "$REL_DIR"

# Build isolated production .venv in-place at its final path (no dev deps)
cd "$REL_DIR"
uv sync --frozen --offline --no-dev --python /usr/bin/python3

# Atomically switch current release symlink
ln -sfn "$REL_DIR" "$APP_ROOT/current"
```

## 5. Mandatory Post-Install Health Checks (Auto-Rollback on Any Failure)
1. Verify `gemini mcp list` discovers `tim-lab` (`trust: false`) in the deployed project workspace and executes `bridge_capabilities` + `service_status("lm-studio")`.
2. Verify live `bridge_capabilities`, `service_status("lm-studio")`, and `lm_studio_models` via MCP `stdio` against `curl -sS http://127.0.0.1:1234/v1/models`.
3. Verify memory persistence across restart (`BRIDGE_MEMORY_DB="$HOME/apps/tim-mcp-bridge/data/memory.db"`) and dashboard `GET http://127.0.0.1:8765/api/status` version `0.1.0`.

## 6. Rollback Commands (Execute Immediately if Any Mandatory Check Fails)
```bash
if [ -f "$HOME/backups/tim-mcp-bridge-$TS/prev_release_path.txt" ]; then
  PREV_REL=$(cat "$HOME/backups/tim-mcp-bridge-$TS/prev_release_path.txt")
  ln -sfn "$PREV_REL" "$HOME/apps/tim-mcp-bridge/current"
fi
if [ -f "$HOME/backups/tim-mcp-bridge-$TS/memory.db.bak" ]; then
  "$HOME/apps/tim-mcp-bridge/current/.venv/bin/python" -m bridge.memory_admin \
    --db "$HOME/apps/tim-mcp-bridge/data/memory.db" \
    restore "$HOME/backups/tim-mcp-bridge-$TS/memory.db.bak"
fi
```
