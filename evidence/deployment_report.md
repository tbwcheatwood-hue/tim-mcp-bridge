# Stage 12 Deployment Verification Report (`tim-mcp-bridge 0.1.0`)

- **Deployment Timestamp (UTC):** `2026-12-05T23:39:21Z` – `2026-12-05T23:39:36Z`
- **Target Host & OS:** `livingroom-MS-7E51` (`Ubuntu 26.04.1 LTS x86_64`)
- **Service Account:** Unprivileged user `livingroom` (loopback `127.0.0.1` only; no `sudo`, no systemd units)
- **Qualified Candidate Commit:** `161ebcc5027b348bc093f694b7fc55c56884fb78`
- **Archive Path:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz`
- **Archive SHA-256:** `fb2115bfcd89129f7d026e7b16f7f1b3696f95a6cf32e3c9b424df2d43064fb5` (`sha256sum -c SHA256SUMS`: `OK`)
- **Pre-Install Backup Snapshot:** `/home/livingroom/backups/tim-mcp-bridge-20261205T233921Z` (`prior_install=none`)
- **Installed Release Path:** `/home/livingroom/apps/tim-mcp-bridge/releases/0.1.0` (`31/31` `MANIFEST.json` SHA-256 digests verified; `uv sync --frozen --offline --no-dev` installed 32 runtime packages in-place)
- **Active Symlink:** `/home/livingroom/apps/tim-mcp-bridge/current -> /home/livingroom/apps/tim-mcp-bridge/releases/0.1.0`
- **Persistent State Directory:** `/home/livingroom/apps/tim-mcp-bridge/data/` (`0700`; `memory.db` and `audit.jsonl`)

## Post-Install Verification Results
1. **Console Script & Production Dependency Isolation:**
   - `/home/livingroom/apps/tim-mcp-bridge/current/.venv/bin/tim-mcp-memory-admin --help` exited `0` (shebangs verified intact).
   - Confirmed dev tools (`pytest`, `ruff`, `bandit`, `mypy`, `pip-audit`) are absent from the production `.venv`.
2. **Live Deployed `stdio` MCP + Direct `curl` Cross-Check:**
   - `bridge_capabilities()`: `version: "0.1.0"`, `mode: "live"`, `live: true`, `simulated: false`, `read_only_mode: true`, `actions_enabled: false`, `kill_switch_active: false`.
   - `service_status("lm-studio")`: `status: "healthy"`, `simulated: false`, `model_count: 14` (matches direct `GET http://127.0.0.1:1234/v1/models`).
   - `lm_studio_models()`: `status: "healthy"`, `simulated: false`, `total_count: 14`, `loaded_models: ["qwen3.5-9b"]` (matches direct `GET http://127.0.0.1:1234/api/v0/models`).
   - `service_status("http://evil.local")`: `status: "rejected"`.
3. **Production Memory Persistence Across Restart & Cleanup:**
   - Deployed `stdio` Session 1 proposed `install_probe` (`prop_b01cd438560a48ba`), confirmed `search` `count: 0` before approval.
   - Operator approved via `tim-mcp-memory-admin` (`mem_daf17e598ad64375`).
   - Deployed `stdio` Session 2 (restart) verified `memory_get` `found: true`, `value: "v0.1.0-ok"`, `untrusted_data: true`, and proposed deletion (`prop_77e6d09403a742d2`).
   - Approved deletion via `tim-mcp-memory-admin`; Session 3 (restart) verified `memory_get` `found: false` (active production records left clean).
4. **Deployed Dashboard & Shared Audit Log:**
   - `GET /` returned HTTP `200` with `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Content-Security-Policy`.
   - `GET /api/status` returned HTTP `200`, `version: "0.1.0"`, `indicator: "live"`, `controlled_actions.enabled: false`, and `12` cross-process redacted audit events from `/home/livingroom/apps/tim-mcp-bridge/data/audit.jsonl`.
5. **Gemini CLI Discovery & Host Config Preservation:**
   - `cd /home/livingroom/apps/tim-mcp-bridge/current && gemini mcp list` discovered `tim-lab: /home/livingroom/apps/tim-mcp-bridge/current/.venv/bin/python -m bridge.server (stdio)` (`trust: false`, currently `Disabled` until Tim trusts `/home/livingroom/apps/tim-mcp-bridge/current`).
   - `~/.lmstudio/mcp.json` preserved untouched (`{'mcpServers': {}}`).

## Stage 12 Handoff Summary
- **Release/version:** `tim-mcp-bridge 0.1.0`
- **Commit:** `161ebcc5027b348bc093f694b7fc55c56884fb78`
- **Archive SHA-256:** `fb2115bfcd89129f7d026e7b16f7f1b3696f95a6cf32e3c9b424df2d43064fb5`
- **Target OS:** `Ubuntu 26.04.1 LTS (x86_64)`
- **Tests:** `52/52` (normal, reverse, seeded random `20261205`) + `ruff` / `bandit` / `pip-audit` / `mypy` / `security_audit.py` exit `0`
- **Live calls:** Gemini CLI `f107cc71`, `659583fd`, `13d54dc1`, `3701d902`; Firefox `161.0.1` E2E; deployed `stdio` + dashboard post-install checks `PASS`
- **Open issues:** `0`
- **Skips:** `0` in Stages 1–7 / 9–12 (Stage 8 remote Streamable HTTP disabled by default)
- **Backup/rollback proof:** Pre-install snapshot `/home/livingroom/backups/tim-mcp-bridge-20261205T233921Z`; lifecycle rollback verified in `rehearse_lifecycle.py`; atomic symlink rollback documented in `evidence/deployment_plan.md`
- **Verdict:** **`PASS`** (Deployed & Verified)
- **Tim approval:** **Approved**
