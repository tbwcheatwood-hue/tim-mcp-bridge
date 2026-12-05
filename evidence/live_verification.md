# Live Verification Evidence (Stages 4–5)

- **Date (UTC):** 2026-12-05T21:24:32Z
- **Gemini CLI Installed:** `@google/gemini-cli@0.72.0` (`/home/livingroom/.local/opt/node-v24.22.3-linux-x64/bin/gemini`)
- **Project Config:** `.gemini/settings.json` (`trust: false`, `includeTools` allowlist, exact `.venv/bin/python -m bridge.server`)
- **LM Studio Client Wiring:** `NO` (`~/.lmstudio/mcp.json` untouched)

## 1. Gemini CLI Discovery (`gemini mcp list`)
- **Command:** `cd /home/livingroom/JAWBS/tim-mcp-bridge && /home/livingroom/.local/opt/node-v24.22.3-linux-x64/bin/gemini mcp list`
- **Exit Code:** `0`
- **Observed Output:**
  ```text
  Warning: MCP servers are configured but disabled because this folder is untrusted.
  User-level servers are also suppressed in untrusted folders to prevent accidental side-effects.

  Configured MCP servers:

  ○ tim-lab: /home/livingroom/JAWBS/tim-mcp-bridge/.venv/bin/python -m bridge.server (stdio) - Disabled
  ```
- **Note:** Global `~/.gemini/` was intentionally left untouched; interactive Gemini CLI sessions prompt the operator to trust the workspace folder before enabling project `.gemini/settings.json` MCP servers.

## 2. Live MCP `stdio` Tool Verification (Official `mcp` SDK `ClientSession`)
- **Server Info:** `tim-mcp-bridge 0.1.0`
- **Discovered Tools:** `['bridge_capabilities', 'service_status', 'lm_studio_models', 'memory_search', 'memory_get', 'memory_propose']`
- **`bridge_capabilities()`:**
  - `version`: `"0.1.0"`
  - `mode`: `"live"`, `live`: `true`, `simulated`: `false`
  - `read_only_mode`: `true`, `actions_enabled`: `false`, `kill_switch_active`: `false`
- **`service_status("lm-studio")`:**
  - `status`: `"healthy"`, `source`: `"http://127.0.0.1:1234/v1/models"`, `simulated`: `false`, `model_count`: `14`, `latency_ms`: `48.98`, `error`: `null`
- **`service_status("http://evil.local")`:**
  - `status`: `"rejected"`, `source`: `"policy"`, `error`: `"service_id contains prohibited characters"`
- **`lm_studio_models()`:**
  - `status`: `"healthy"`, `source`: `"http://127.0.0.1:1234/api/v0/models"`, `simulated`: `false`, `total_count`: `14`, `loaded_count`: `1`, `loaded_ids`: `["qwen3.5-9b"]`, `error`: `null`

## 3. Independent Direct Cross-Check (`curl`)
- `GET http://127.0.0.1:1234/v1/models` → count `14`
- `GET http://127.0.0.1:1234/api/v0/models` → total `14`, loaded `['qwen3.5-9b']`
- All live MCP results match the independent direct endpoint checks.
