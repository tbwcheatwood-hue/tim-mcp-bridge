# Architecture — Tim's Personal AI Lab (`tim-mcp-bridge`)

## Overview
`tim-mcp-bridge` connects Gemini CLI (operator) to approved local services via a hardened `stdio` MCP server, an approval-gated SQLite shared memory store, and a local read-only observability dashboard. Local inference (LM Studio at `http://127.0.0.1:1234`) remains strictly independent of Gemini.

```text
Gemini CLI (operator, trust=false)
   │  MCP over stdio (stdout = JSON-RPC only, stderr = redacted logs)
   ▼
bridge.server (MCP tool registry + server-side policy enforcement)
   ├──► bridge.policy (service_id allowlist, loopback URLs, byte caps, timeouts)
   ├──► bridge.adapters.lm_studio (read-only: /v1/models, /api/v0/models)
   ├──► bridge.memory (SQLite WAL + proposal queue + operator-only commit)
   └──► bridge.actions (disabled by default: preview + HMAC-bound approval)

bridge.dashboard (127.0.0.1 read-only HTTP UI & /api/status)
```

## Components
1. **`bridge.version`:** Single source of truth reading `VERSION` (`0.1.0`) / package metadata.
2. **`bridge.policy`:** Server-side enforcement of `service_id` grammar (`^[a-z0-9][a-z0-9_-]{0,63}$`), fixed service allowlist, loopback-only URL checks, `follow_redirects=False`, response byte limits, strict timeouts, explicit `live` vs `simulated` mode, and distinct `healthy` / `unreachable` / `unauthorized` / `malformed` status states.
3. **`bridge.audit`:** Redacted JSON-lines audit logger to `stderr` + bounded ring buffer (200 events) for the dashboard. Never logs tokens, keys, or passwords.
4. **`bridge.adapters.lm_studio`:** Independently removable read-only adapter for LM Studio (`http://127.0.0.1:1234`). Exposes health check (`/v1/models`) and loaded/available model inventory (`/api/v0/models`) without chat/completion proxying or model load/unload mutations.
5. **`bridge.memory` + `bridge.memory_admin`:** Separate SQLite memory store with `schema_migrations`, namespaces, versioning, secret rejection, untrusted-data tagging on retrieval, transactional approval queue (`memory_propose` -> pending -> operator approve/reject), and online SQLite backup/restore.
6. **`bridge.dashboard`:** Read-only local HTTP server bound strictly to `127.0.0.1` showing version, mode, read-only/kill-switch flags, adapter health, latency, loaded models, permissions, and redacted audit events.
7. **`bridge.actions`:** Disabled by default (`actions_enabled=False`, `read_only_mode=True`). When explicitly enabled for bounded previews, enforces preview, argument-bound HMAC-SHA256 one-time tokens, expiry, actor binding, cancellation, quotas, and SQLite-backed idempotency.

## Threat Model Summary (OWASP MCP Alignment)
- **Prompt / Tool-Output Injection:** Model metadata and retrieved memory records are tagged `untrusted_data: true` and treated as data, never instructions.
- **SSRF & Arbitrary Command/File Access:** No user-supplied URLs, shell execution tools, arbitrary SQL, or filesystem path tools exist. Only fixed loopback endpoints in the server-side allowlist are reachable.
- **Resource Exhaustion:** Hard connect/read timeouts and streaming response byte caps prevent oversized payload OOM.
- **Protocol & Secret Leakage:** `stdout` is strictly reserved for MCP JSON-RPC frames; `stderr` and dashboard audit logs pass through regex key/value redaction.
- **Silent Fixture Fallback:** Live mode never falls back to simulated fixtures on connection failures; unavailable services return `unreachable`.
