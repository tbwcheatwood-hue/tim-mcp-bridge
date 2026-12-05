# Live Verification Evidence (Stages 4–7)

- **Date (UTC):** 2026-12-05T23:37:06Z
- **Candidate Commit:** `161ebcc5027b348bc093f694b7fc55c56884fb78`
- **Gemini CLI Version:** `@google/gemini-cli@0.72.0` (`/home/livingroom/.local/opt/node-v24.22.3-linux-x64/bin/gemini`)
- **Project Config:** `.gemini/settings.json` (`trust: false`, `includeTools` allowlist, exact `.venv/bin/python -m bridge.server`)
- **LM Studio Client Wiring:** `NO` (`~/.lmstudio/mcp.json` untouched)

## 1. Gemini CLI Discovery (`gemini mcp list`)
- **Command:** `cd /home/livingroom/JAWBS/tim-mcp-bridge && /home/livingroom/.local/opt/node-v24.22.3-linux-x64/bin/gemini mcp list`
- **Exit Code:** `0`
- **Observed Output:**
  ```text
  Configured MCP servers:

  ✓ tim-lab: /home/livingroom/JAWBS/tim-mcp-bridge/.venv/bin/python -m bridge.server (stdio) - Connected
  ```

## 2. Live Gemini CLI Tool Verification (Stages 4–5)
- **Session ID:** `f107cc71-5376-4542-8de3-652d2e61b67e` (exit `0`, `totalCalls: 3`, `totalSuccess: 3`, `totalFail: 0`)
- **Invocation:** Headless `gemini` with `--allowed-mcp-server-names=tim-lab` and explicit read-only `--allowed-tools` (`mcp_tim-lab_bridge_capabilities`, `mcp_tim-lab_service_status`, `mcp_tim-lab_lm_studio_models`), preserving `.gemini/settings.json` (`trust: false`).
- **Observed JSON Summary:**
  - `version`: `"0.1.0"`, `mode`: `"live"`, `live`: `true`, `simulated`: `false`
  - `service_status`: `"healthy"`, `source`: `"http://127.0.0.1:1234/v1/models"`, `model_count`: `14`
  - `total_count`: `14`, `loaded_count`: `1`, `loaded_models`: `["qwen3.5-9b"]`, `error`: `null`

## 3. Independent Direct Cross-Check
- `GET http://127.0.0.1:1234/v1/models` → count `14`
- `GET http://127.0.0.1:1234/api/v0/models` → total `14`, loaded `['qwen3.5-9b']`
- Live Gemini CLI MCP results match the independent direct endpoint checks.

## 4. Live Gemini CLI Memory Acceptance Across Restarts (Stage 6)
Executed against an isolated test DB (`BRIDGE_MEMORY_DB` in temporary `.pytest_tmp`) using `-m gemini-3.5-flash-lite`:
1. **Session 1 (`659583fd-0804-4882-8084-5b712a6cb8f5`, exit `0`):**
   - `memory_propose(create, namespace="acceptance", key="gemini_live_fact", value="verified-in-gemini-cli")` → `proposal_id: "prop_7e6fec1468a44c59"`, `proposal_status: "pending"`
   - `memory_search(namespace="acceptance", query="gemini_live_fact")` → `search_count: 0` (pending proposal not visible before approval)
2. **Operator Out-of-Band Approval (`bridge.memory_admin`):**
   - `approve prop_7e6fec1468a44c59 --by tim` → `status: "approved"`, `record_id: "mem_991f784095a34ce2"`
3. **Session 2 — Fresh Gemini CLI & MCP Server Restart (`13d54dc1-4fc0-401e-8015-a6aff96e1c53`, exit `0`):**
   - `memory_get(namespace="acceptance", record_id="mem_991f784095a34ce2")` → `found: true`, `value: "verified-in-gemini-cli"`, `untrusted_data: true`
   - `memory_propose(delete, namespace="acceptance", key="gemini_live_fact", record_id="mem_991f784095a34ce2")` → `delete_proposal_id: "prop_a3a422e94ae04051"`, `delete_status: "pending"`
4. **Operator Out-of-Band Delete Approval (`bridge.memory_admin`):**
   - `approve prop_a3a422e94ae04051 --by tim` → `status: "approved"`
5. **Session 3 — Fresh Gemini CLI & MCP Server Restart (`3701d902-b166-4e75-878a-00760acb08b6`, exit `0`):**
   - `memory_get(namespace="acceptance", record_id="mem_991f784095a34ce2")` → `found: false`, `record: null`

## 5. Real Headless Firefox E2E Dashboard Verification (Stage 7)
Executed with `/usr/bin/firefox` (`Mozilla Firefox 161.0.1`) driven by `/snap/bin/geckodriver` over W3C WebDriver against live `bridge.dashboard` on `127.0.0.1` (isolated `.pytest_tmp/e2e_ff` state with seeded cross-process `audit.jsonl`):
- **Live Render:** Title `Tim AI Lab — MCP Bridge Dashboard (Read-Only)`; banner displayed `Version: 0.1.0`, `Mode: live`, `Read-Only: true`, `Actions Enabled: false`, `Kill Switch: false`, and `Observed` timestamp; Adapters table displayed `lm-studio`, badge `live` (`class="badge live"`), `healthy`, `Observed At`, latency, and loaded model `qwen3.5-9b`; Tool Permissions table showed all 6 enabled MCP tools (`true`) and `controlled_actions` (`false`); Audit Events table displayed the seeded cross-process `mcp.service_status` (`healthy`, `gemini-cli`) event.
- **Disconnect / Reconnect State:** After shutting down the dashboard server, the open Firefox tab transitioned cleanly on its 5s poll to `disconnected Reconnecting... (NetworkError when attempting to fetch resource.)`.
- **Console / Page Errors:** `0`.
