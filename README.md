<p align="center">
  <img src="docs/images/hero_banner.png" alt="Tim AI Lab — MCP Bridge Architecture" width="100%">
</p>

<h1 align="center">tim-mcp-bridge</h1>

<p align="center">
  <strong>Hardened local Gemini CLI + LM Studio MCP bridge with read-only adapters, approval-gated SQLite shared memory, and a loopback observability dashboard.</strong>
</p>

<p align="center">
  <code>Version: 0.1.0</code> &bull;
  <code>Python &gt;= 3.12</code> &bull;
  <code>Transport: Local stdio</code> &bull;
  <code>Tests: 52/52 Passing (3 Orders)</code> &bull;
  <code>Stage 11: PASS</code> &bull;
  <code>Stage 12: Deployed</code>
</p>

---

## Overview & Design Principles

`tim-mcp-bridge` gives **Gemini CLI** a safe, verifiable, server-enforced way to inspect approved local services, store human-approved project facts across sessions, and monitor health & redacted audit events—without exposing arbitrary command execution, unrestricted filesystem access, or silent mock fallbacks.

- **Read-Only First:** Local inspection tools (`bridge_capabilities`, `service_status`, `lm_studio_models`, `memory_search`, `memory_get`) never mutate state; `memory_propose` writes only to a pending queue awaiting human operator approval.
- **Strict Service Independence:** Local inference (**LM Studio** on `http://127.0.0.1:1234`) remains completely independent of Gemini—no chat/completion proxying, no model load/unload mutations, and `~/.lmstudio/mcp.json` is never auto-wired.
- **Server-Side Enforcement:** Gemini CLI project config uses `"trust": false` and an explicit `"includeTools"` allowlist as defense-in-depth, while every allowlist, loopback check, secret filter, byte cap, timeout, and write gate is enforced in Python inside `src/bridge/`.
- **Zero Silent Fallbacks:** `BRIDGE_MODE=live` (default) never falls back to simulated fixtures when a local service is stopped or unreachable—it returns honest `unreachable`, `unauthorized`, or `malformed` states.

---

## Architecture & Security Boundaries

<p align="center">
  <img src="docs/images/security_architecture.png" alt="Server-Side Security Boundaries & Trust Zones" width="100%">
</p>

```mermaid
flowchart LR
    CLI["Gemini CLI Operator<br/>(project trust: false)"] -->|"stdio JSON-RPC<br/>(stdout protocol only)"| SRV["bridge.server<br/>MCP Tool Registry &amp; Policy"]
    SRV --> POL["bridge.policy<br/>Service Allowlist &amp; Loopback HTTP"]
    SRV --> REG["bridge.adapters.registry<br/>Pluggable Adapter Registry"]
    REG --> LMS["LMStudioAdapter<br/>/v1/models &amp; /api/v0/models"]
    SRV --> MEM["bridge.memory<br/>SQLite WAL + Proposal Queue"]
    OP["Human Operator<br/>(tim-mcp-memory-admin CLI)"] -->|"Approve / Reject / Backup"| MEM
    ACT["bridge.actions<br/>(Disabled by Default)"] -.->|"preview &rarr; approve &rarr; execute"| MEM
    SRV -->|"Redacted JSONL (0600)"| AUD["bridge.audit<br/>stderr + shared audit.jsonl"]
    AUD --> DASH["bridge.dashboard<br/>127.0.0.1 Read-Only UI"]
    LMS -->|"HTTP GET (trust_env=False)"| LOCAL["LM Studio<br/>http://127.0.0.1:1234"]
```

### Enforced Controls

| Layer | Security & Reliability Guarantees | Implementation |
|---|---|---|
| **Transport & Protocol** | Local `stdio` only; `stdout` strictly reserved for MCP JSON-RPC frames; `stderr` + shared `audit.jsonl` (`0600`) redacted; survives `stderr` `OSError`. | [`server.py`](src/bridge/server.py), [`audit.py`](src/bridge/audit.py) |
| **Network & Input Policy** | Regex `service_id` allowlist; loopback-only URLs (`127.0.0.1`, `::1`, `localhost`) with `allow_path=False` on base endpoints; `follow_redirects=False`; `trust_env=False` (blocks `HTTP_PROXY` hijacking); strict timeouts & streaming `max_bytes` caps; redacted tool errors. | [`policy.py`](src/bridge/policy.py), [`policy_patterns.py`](src/bridge/policy_patterns.py) |
| **Pluggable Adapters** | Independently removable via `AdapterRegistry` (`BRIDGE_DISABLED_ADAPTERS` or removing adapter module); read-only `LMStudioAdapter` enforces `int` coercion, `truncated` indicator (`>100` models), field redaction, and `untrusted_data: true`. | [`adapters/registry.py`](src/bridge/adapters/registry.py), [`adapters/lm_studio.py`](src/bridge/adapters/lm_studio.py) |
| **Shared SQLite Memory** | Namespace isolation; `schema_migrations`; secret rejection in `key`, `value`, `source`, and `reason`; key-match verification on `update`/`delete` approvals (blocks key-spoofing); schema-validated online `backup`/`restore`; percent-encoded read-only URIs; skips repeated `_migrate()` write locks. | [`memory.py`](src/bridge/memory.py), [`memory_admin.py`](src/bridge/memory_admin.py) |
| **Controlled Actions** | Disabled by default (`BRIDGE_READ_ONLY=1`, `BRIDGE_ACTIONS_ENABLED=0`, `BRIDGE_KILL_SWITCH=0`). Enforces separate `preview()` → `approve()` → `execute()` workflow, argument-bound HMAC-SHA256 one-time tokens, expiry, hourly quotas, cancellation, and authenticated idempotency replay. | [`actions.py`](src/bridge/actions.py) |
| **Observability Dashboard** | Loopback-only (`127.0.0.1` / `::1` `AF_INET6`); `Host` header validation (`403` DNS-rebinding block); `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, `CSP`; dynamic tool permissions; shared cross-process audit feed; `inFlight` JS poll guard. | [`dashboard.py`](src/bridge/dashboard.py) |
| **Remote Access (Stage 8)** | **Disabled by default** — no remote Streamable HTTP listener is enabled or exposed. | [`docs/operations.md`](docs/operations.md) |

---

## Live Observability Dashboard

The read-only web UI separates `live`, `simulated`, `stale` (`>30s`), `unavailable`, and `disconnected` states, renders live adapter latency and loaded models, displays effective tool permissions, and streams recent redacted audit events without ever exposing raw tokens or sensitive memory values.

### Live Healthy State
<p align="center">
  <img src="docs/images/dashboard_live.png" alt="Live Observability Dashboard rendered in Firefox" width="100%">
</p>

### Disconnected & Auto-Reconnecting State
<p align="center">
  <img src="docs/images/dashboard_disconnected.png" alt="Dashboard Disconnected and Reconnecting State rendered in Firefox" width="100%">
</p>

---

## MCP Tools & Operator CLIs

### Exposed MCP Tools (`bridge.server`)

| Tool | Scope | Mutating? | Description |
|---|---|---|---|
| `bridge_capabilities` | Metadata & policy flags | No | Reports version (`0.1.0`), `live`/`simulated` mode, `read_only_mode`, `actions_enabled`, `kill_switch_active`, active adapters, and supported tools. |
| `service_status` | Allowlisted health check | No | Queries allowlisted service health (e.g. `lm-studio`); rejects unknown IDs, URLs, paths, and shell metacharacters. |
| `lm_studio_models` | Local model inventory | No | Read-only `GET /api/v0/models` reporting loaded/available models tagged `untrusted_data: true`, with `truncated` and `raw_total_count`. |
| `memory_search` | Namespace-scoped read | No | Escaped `LIKE` search across active records in a single project namespace (`untrusted_data: true`). |
| `memory_get` | Namespace-scoped read | No | Fetches one active record by `(namespace, record_id)` (`untrusted_data: true`). |
| `memory_propose` | Proposal queue only | Queue-only | Queues a `create`, `update`, or `delete` proposal with `status="pending"`; never mutates `memory_records`. |

### Operator-Only CLIs (Never Exposed as MCP Tools)

- **`tim-mcp-memory-admin`** (`python -m bridge.memory_admin`): `list-pending`, `approve`, `reject`, `backup`, `restore`.
- **`tim-mcp-dashboard`** (`python -m bridge.dashboard --host 127.0.0.1 --port 8765`): Starts the loopback-only read-only dashboard.

---

## Quick Start & Usage

### 1. Run Locally from Repository Checkout

```bash
cd /home/livingroom/JAWBS/tim-mcp-bridge

# Verify project-scoped Gemini CLI MCP discovery (trust: false)
gemini mcp list

# Start the local read-only observability dashboard (http://127.0.0.1:8765/)
.venv/bin/tim-mcp-dashboard --host 127.0.0.1 --port 8765

# Inspect and approve pending shared memory proposals
.venv/bin/tim-mcp-memory-admin list-pending
.venv/bin/tim-mcp-memory-admin approve <proposal_id> --by tim
```

### 2. Run from Stage 12 Production Install (`~/apps/tim-mcp-bridge/current`)

```bash
# Start deployed read-only dashboard bound to persistent production data
BRIDGE_MEMORY_DB="$HOME/apps/tim-mcp-bridge/data/memory.db" \
BRIDGE_AUDIT_LOG="$HOME/apps/tim-mcp-bridge/data/audit.jsonl" \
  "$HOME/apps/tim-mcp-bridge/current/.venv/bin/tim-mcp-dashboard" --host 127.0.0.1 --port 8765

# Online SQLite backup & restore
"$HOME/apps/tim-mcp-bridge/current/.venv/bin/tim-mcp-memory-admin" \
  --db "$HOME/apps/tim-mcp-bridge/data/memory.db" backup "$HOME/backups/memory.db.bak"
```

### 3. Desktop Shortcut

A desktop launcher is installed for one-click access to the deployed dashboard:
- **Desktop Entry:** `~/Desktop/Tim-MCP-Bridge.desktop` & `~/.local/share/applications/tim-mcp-bridge.desktop`
- **Launcher Script:** `~/.local/bin/tim-mcp-bridge-launch` (starts `tim-mcp-dashboard` on `127.0.0.1:8765` if not already listening and opens the browser)
- **Icon:** [`docs/images/tim-mcp-bridge.svg`](docs/images/tim-mcp-bridge.svg) → `~/.local/share/icons/hicolor/scalable/apps/tim-mcp-bridge.svg`

### 4. Environment Flags & Kill Switch

| Variable | Default | Purpose |
|---|---|---|
| `BRIDGE_MODE` | `live` | `live` (never falls back to mocks) or `simulated` (explicit offline simulation) |
| `BRIDGE_READ_ONLY` | `1` | Enforces read-only mode across controlled actions |
| `BRIDGE_ACTIONS_ENABLED` | `0` | Must be explicitly enabled alongside `BRIDGE_READ_ONLY=0` for action execution |
| `BRIDGE_KILL_SWITCH` | `0` | Immediately halts all controlled action execution (`1`) |
| `LM_STUDIO_ENDPOINT` | `http://127.0.0.1:1234` | Loopback-only base URL (no path prefix, query, or credentials) |
| `BRIDGE_DISABLED_ADAPTERS` | `""` | Comma-separated adapter IDs to disable cleanly at startup |
| `BRIDGE_MEMORY_DB` | `./data/memory.db` (or XDG data) | SQLite shared memory database path |
| `BRIDGE_AUDIT_LOG` | `<db_dir>/audit.jsonl` | Shared redacted JSONL audit log path (`0600`) |

---

## Verification, Audit & Qualification Evidence

All checks were executed against the frozen release candidate (`161ebcc5027b348bc093f694b7fc55c56884fb78`, archive SHA-256 `fb2115bfcd89129f7d026e7b16f7f1b3696f95a6cf32e3c9b424df2d43064fb5`):

- **Multi-Order Test Suite (`52/52` Passing):**
  - `50` unit & fault-injection tests (simulated mode, loopback fault sandbox, idempotency/HMAC tamper/expiry, SQLite key-spoof & backup/restore, Node VM DOM/XSS checks) + `2` live `stdio` MCP integration tests against `http://127.0.0.1:1234`.
  - Passed in **Normal** (`6.17s`), **Reverse** (`--reverse`, `5.81s`), and **Seeded Random** (`--randomly-seed=20261205`, `5.79s`) orders.
- **Static, Type & Dependency Security Scanners (Exit `0`):** `ruff`, `bandit` (`0` issues in `src/`, `0` Medium/High in `src/`+`scripts/`), `pip-audit --local` (`0` vulnerabilities), `mypy` (`0` errors across 16 source files), and `scripts/security_audit.py` (`0` findings).
- **Live End-to-End Verification:**
  - **Gemini CLI `0.72.0`:** `gemini mcp list` (`Connected`), Stages 4–5 tool calls (`bridge_capabilities`, `service_status`, `lm_studio_models`) matching direct `curl`, and Stage 6 memory proposal → out-of-band approval → fresh restart retrieval → approved deletion across 3 CLI sessions.
  - **Real Headless Browser E2E:** Mozilla Firefox `161.0.1` via `geckodriver` verified live DOM rendering, loaded models, shared audit events, `0` console/page errors, and transition to `disconnected` on server stop.
- **Clean-Directory Release Rehearsal & Stage 12 Install:** Verified `31/31` `MANIFEST.json` checksums, offline locked `uv sync`, `0.1.0 → 0.1.1rc0 → 0.1.0` rollback with SQLite persistence & dashboard parity, and all 5 post-install production health checks.

### Documentation & Evidence Ledger
- Architecture & Threat Model: [`docs/architecture.md`](docs/architecture.md)
- Operations & Remote Access Policy: [`docs/operations.md`](docs/operations.md)
- Permissions & Security Boundaries: [`docs/permissions.md`](docs/permissions.md)
- Baseline Inventory: [`evidence/baseline_inventory.md`](evidence/baseline_inventory.md)
- Live Gemini CLI & Firefox Verification: [`evidence/live_verification.md`](evidence/live_verification.md)
- Independent Audit Ledger (`F-001`–`F-003`, `AUD-F01`–`AUD-F15`): [`evidence/audit_ledger.md`](evidence/audit_ledger.md)
- Stage 11 Qualification Report (`PASS`): [`evidence/qualification_report.md`](evidence/qualification_report.md)
- Stage 12 Deployment Plan & Report: [`evidence/deployment_plan.md`](evidence/deployment_plan.md) & [`evidence/deployment_report.md`](evidence/deployment_report.md)

---

## Repository Layout

```text
tim-mcp-bridge/
├── .gemini/settings.json          # Project-scoped Gemini CLI config (trust: false, includeTools)
├── GEMINI.md                      # Non-negotiable project operating & security rules
├── VERSION                        # Single-source-of-truth version (0.1.0)
├── pyproject.toml & uv.lock       # Locked Python >=3.12 dependencies
├── src/bridge/
│   ├── server.py                  # Hardened local stdio MCP server
│   ├── policy.py & policy_patterns.py # Allowlists, loopback HTTP, secret patterns
│   ├── audit.py                   # Redacted stderr + shared JSONL audit logger
│   ├── adapters/
│   │   ├── registry.py            # Pluggable AdapterRegistry (independently removable)
│   │   └── lm_studio.py           # Read-only LM Studio health & inventory adapter
│   ├── memory.py & memory_admin.py # SQLite WAL shared memory, proposal queue, backup/restore
│   ├── actions.py                 # Disabled-by-default preview/approve/execute controller
│   └── dashboard.py               # Loopback read-only HTTP observability dashboard
├── tests/{unit,fault,integration}/ # 52 automated unit, fault, and live stdio tests
├── scripts/                       # build_release.py, rehearse_lifecycle.py, security_audit.py
├── docs/                          # Architecture, operations, permissions, & docs/images/*
└── evidence/                      # Baseline, live verification, audit ledger, qualification & deploy reports
```
