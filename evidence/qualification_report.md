# Stage 11 Release Qualification Report

- **Release / Version:** `tim-mcp-bridge 0.1.0`
- **Candidate Commit:** `9f1082d616eed074b9854d7ddb45e4b1551432b5`
- **Target OS:** `Ubuntu 26.04.1 LTS (x86_64)` on `livingroom-MS-7E51`
- **Archive Path:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz`
- **Archive SHA-256:** `222a1e78f46dfeb88b21914fba30e51dc871cf80c9fddfe6141e427ee66c3ee5`
- **Checksums File:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/SHA256SUMS`

## 1. Test Suite Execution (3 Orders + Scope Split)
Note: Host `/tmp` hit per-user tmpfs quota limits (`Errno 122`); `pytest` tempfiles were directed to repo-local `.pytest_tmp` (`TMPDIR`) and cleaned up afterward.

| Scope / Order | Exact Command | Result | Exit Code |
|---|---|---|---|
| Unit + Fault (Mocked/Sandbox) | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -v -p no:cacheprovider -p no:randomly --basetemp="$PWD/.pytest_tmp/unit" tests/unit tests/fault` | `50 passed in 4.39s` | `0` |
| Integration (Live LM Studio + MCP `stdio`) | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -v -p no:cacheprovider -p no:randomly --basetemp="$PWD/.pytest_tmp/int" tests/integration` | `2 passed in 1.59s` | `0` |
| Full Suite — Normal | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -q -p no:cacheprovider -p no:randomly --basetemp="$PWD/.pytest_tmp/norm"` | `52 passed in 5.73s` | `0` |
| Full Suite — Reverse | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -q -p no:cacheprovider -p no:randomly --reverse --basetemp="$PWD/.pytest_tmp/rev"` | `52 passed in 5.76s` | `0` |
| Full Suite — Seeded Random (`20261205`) | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -q -p no:cacheprovider --randomly-seed=20261205 --basetemp="$PWD/.pytest_tmp/rand"` | `52 passed in 5.76s` | `0` |

## 2. Coverage Breakdown (Mocks vs. Live)
- **Simulated / Ephemeral Loopback Sandbox Tests (50 unit/fault cases):** `test_policy.py` (28 cases), `test_memory.py` (8 cases), `test_dashboard.py` (6 cases, including Node VM inline JS DOM/XSS/stale/reconnect/in-flight check), `test_actions.py` (4 cases), `test_lm_studio_adapter.py` (3 cases), `test_faults.py` (1 case covering 10x concurrency + 401/302/bad-JSON/oversized/timeout/stopped-server).
- **Live Service & Restart Integration Tests (2 integration cases, all 6 MCP tools):** `test_mcp_stdio_live.py` spawning `.venv/bin/python -m bridge.server` over `stdio` against live `http://127.0.0.1:1234` cross-checked with direct `httpx.get`, plus SQLite memory proposal -> approval -> process restart retrieval -> deletion verification.

## 3. Clean-Directory Extraction, Parity & Lifecycle Rehearsal
Executed via `.venv/bin/python scripts/rehearse_lifecycle.py` (exit `0`):
- **Archive & Manifest Checksums:** Verified `dist/SHA256SUMS` (`222a1e78f46dfeb88b21914fba30e51dc871cf80c9fddfe6141e427ee66c3ee5`) and all `31` files in `MANIFEST.json`.
- **Isolated Offline Locked Install:** `uv sync --frozen --offline --python /usr/bin/python3` into clean `.rehearsal_tmp/venv`.
- **Shipped Tests Re-run from Extracted Archive:** `50 passed in 4.39s` (`tests/unit`, `tests/fault`) and `2 passed in 1.62s` (`tests/integration` against live LM Studio).
- **Version Parity:** `VERSION` (`0.1.0`) == installed package metadata (`0.1.0`) == `bridge_capabilities()["version"]` (`0.1.0`) == dashboard `GET /api/status` (`0.1.0`).
- **Lifecycle & Functional Rollback Proof:** Install (`0.1.0`) -> seed SQLite rehearsal fact -> Upgrade (`0.1.1rc0`) -> Rollback (`0.1.0`) -> post-rollback functional check (`mcp_version: "0.1.0"`, `db_count: 1`, `dash_status: 200`) -> Uninstall (`import bridge` fails cleanly).

## 4. Static Checks & Documented Open Gates / Coverage Gaps
- `.venv/bin/ruff check --no-cache src tests scripts` -> `All checks passed!` (exit `0`).
- `.venv/bin/python scripts/security_audit.py` -> `0` findings (exit `0`).
- **Open Blocking Gates / Coverage Gaps (`AUD-F06`):**
  1. **Interactive Gemini CLI Verification (Stage 4 / Stage 6 / Stage 11):** `gemini mcp list` showed `tim-lab ... - Disabled` because the workspace folder is untrusted; actual interactive Gemini CLI tool calls (`bridge_capabilities`, `service_status`, `memory_propose`/`memory_get`) have not yet been executed by Tim.
  2. **Headless Browser E2E Test (Stage 7):** `playwright` / `chromium` are unavailable on host (Firefox exists without Playwright); dashboard JS was verified under Node `vm`, which does not satisfy a full browser E2E gate unless accepted as a documented waiver.
  3. **Dependency & Python SAST Scanners (Stage 9):** `bandit`, `pip-audit`, and `mypy` are not installed on host and remain unexecuted coverage gaps.

## Verdict
**`HOLD`** — All 13 code/test/packaging findings (`AUD-F01`–`AUD-F05`, `AUD-F07`–`AUD-F14`) are repaired and independently verified on `9f1082d` with `52/52` tests passing across normal/reverse/random orders and clean-dir lifecycle checks passing. Qualification remains **`HOLD`** solely on **`AUD-F06`** until Tim completes or explicitly waives the three external host gates above (interactive Gemini CLI tool verification, browser E2E, and `bandit`/`pip-audit`).
