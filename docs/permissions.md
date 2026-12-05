# Permissions & Security Boundaries

## Server-Side Enforcement Principle
CLI prompts and Gemini CLI `"trust": false` confirmations are defense-in-depth only. Every authorization check, allowlist, byte limit, and write gate is enforced server-side in Python (`src/bridge/`).

## MCP Tool Permissions (`bridge.server`)
| Tool | Scope | Mutating? | Notes |
|---|---|---|---|
| `bridge_capabilities` | Bridge metadata & flags | No | Reports version, live/simulated flag, enabled adapters, read-only state |
| `service_status` | Allowlisted health check | No | Only `lm-studio` (or configured allowlist); rejects unknown IDs & URLs |
| `lm_studio_models` | LM Studio model inventory | No | Read-only `GET /api/v0/models`; no load/unload or completion proxy |
| `memory_search` | Namespace-scoped search | No | Returns active non-deleted records tagged `untrusted_data: true` |
| `memory_get` | Namespace-scoped record read | No | Prevents cross-namespace leakage; tagged `untrusted_data: true` |
| `memory_propose` | Proposal queue insert only | Queue-only | Writes `status='pending'` into `memory_proposals`; never mutates `memory_records`; rejects secret patterns |

## Operator-Only Capabilities (NOT Exposed via MCP)
- **Memory Approval/Rejection/Backup/Restore:** Available only via `bridge.memory_admin` CLI (`tim-mcp-memory-admin`) or local operator Python API.
- **Controlled Actions (`bridge.actions`):** Disabled by default (`actions_enabled=False`, `read_only_mode=True`, `kill_switch=False`). Requires explicit operator enablement, preview, argument-bound HMAC token, expiry, actor match, one-time nonce, quota, and idempotency key.

## Client Configuration Rules
- **Gemini CLI:** Registered only at project scope (`.gemini/settings.json`), never globally. Uses `"trust": false` and explicit `"includeTools"`.
- **LM Studio (`~/.lmstudio/mcp.json`):** Left untouched (`WIRE_LM_STUDIO_AS_MCP_CLIENT=NO`).
- **Remote Access (Stage 8):** Disabled by default. No public ports, no dev-server exposure, no token passthrough.
