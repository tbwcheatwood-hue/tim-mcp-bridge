# Stage 12 Production Deployment Plan (Awaiting Tim Sign-Off)

**Status:** Pending Tim's explicit deployment approval. Do NOT modify host services or global configs until approved.

## 1. Qualified Release Artifact
- **Package / Version:** `tim-mcp-bridge` `0.1.0`
- **Qualified Candidate Commit:** `1d30f91418ccbeaed1d8dd5ad0fc29d3b50854e8`
- **Archive Path:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz`
- **Archive SHA-256:** `96bcc9209276ea44c87d643c30d84e7429352da740096906831c192e228471c2`
- **Target Host & OS:** `livingroom-MS-7E51` (`Ubuntu 26.04.1 LTS x86_64`)

## 2. Least-Privilege & Configuration Preservation Plan
- **Service Account:** Unprivileged user `livingroom` (no `sudo` / `root` required, no systemd unit installed unless separately approved, loopback `127.0.0.1` only).
- **Install Path:** `/opt/tim-mcp-bridge` or `/home/livingroom/apps/tim-mcp-bridge` (separate from git checkout; isolated `.venv`).
- **Config Preservation:**
  - Preserve existing LM Studio desktop config, models, and `~/.lmstudio/mcp.json` (`WIRE_LM_STUDIO_AS_MCP_CLIENT=NO`).
  - Preserve global `~/.gemini/` settings; register only project-scoped `.gemini/settings.json` with `"trust": false` and explicit `"includeTools"`.
- **SQLite State Path:** `/home/livingroom/apps/tim-mcp-bridge/data/memory.db` (separate from any test DB).

## 3. Pre-Install Checksum & Backup Commands
```bash
cd /home/livingroom/JAWBS/tim-mcp-bridge
sha256sum -c dist/SHA256SUMS

# Back up any existing install & SQLite DB if present
TS=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$HOME/backups/tim-mcp-bridge-$TS"
[ -d "$HOME/apps/tim-mcp-bridge" ] && cp -a "$HOME/apps/tim-mcp-bridge" "$HOME/backups/tim-mcp-bridge-$TS/app"
[ -f "$HOME/apps/tim-mcp-bridge/data/memory.db" ] && \
  /home/livingroom/JAWBS/tim-mcp-bridge/.venv/bin/python -m bridge.memory_admin \
    --db "$HOME/apps/tim-mcp-bridge/data/memory.db" \
    backup "$HOME/backups/tim-mcp-bridge-$TS/memory.db.bak"
```

## 4. Post-Approval Install Commands
```bash
mkdir -p "$HOME/apps/tim-mcp-bridge-stage"
tar -xzf /home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz \
  -C "$HOME/apps/tim-mcp-bridge-stage"
cd "$HOME/apps/tim-mcp-bridge-stage/tim-mcp-bridge-0.1.0"
uv sync --frozen --offline --python /usr/bin/python3
mv "$HOME/apps/tim-mcp-bridge-stage/tim-mcp-bridge-0.1.0" "$HOME/apps/tim-mcp-bridge"
rmdir "$HOME/apps/tim-mcp-bridge-stage"
```

## 5. Mandatory Post-Install Health Checks (Auto-Rollback on Any Failure)
1. Verify `gemini mcp list` discovers `tim-lab` (`trust: false`).
2. Verify live `bridge_capabilities`, `service_status("lm-studio")`, and `lm_studio_models` via MCP `stdio` against `curl -sS http://127.0.0.1:1234/v1/models`.
3. Verify memory persistence across restart and dashboard `GET http://127.0.0.1:8765/api/status` version `0.1.0`.

## 6. Rollback Commands (Execute Immediately if Any Mandatory Check Fails)
```bash
rm -rf "$HOME/apps/tim-mcp-bridge"
[ -d "$HOME/backups/tim-mcp-bridge-$TS/app" ] && \
  cp -a "$HOME/backups/tim-mcp-bridge-$TS/app" "$HOME/apps/tim-mcp-bridge"
```
