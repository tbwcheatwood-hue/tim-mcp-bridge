# Stage 11 Release Qualification Report

- **Release / Version:** `tim-mcp-bridge 0.1.0`
- **Candidate Commit:** `161ebcc5027b348bc093f694b7fc55c56884fb78`
- **Target OS:** `Ubuntu 26.04.1 LTS (x86_64)` on `livingroom-MS-7E51`
- **Archive Path:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz`
- **Archive SHA-256:** `fb2115bfcd89129f7d026e7b16f7f1b3696f95a6cf32e3c9b424df2d43064fb5`
- **Checksums File:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/SHA256SUMS`

## 1. Test Suite Execution (3 Orders + Scope Split)
Note: Pytest tempfiles were directed to repo-local `.pytest_tmp` (`TMPDIR`) due to `/tmp` per-user tmpfs quota limits and cleaned up afterward.

| Scope / Order | Exact Command | Result | Exit Code |
|---|---|---|---|
| Full Suite — Normal | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -q -p no:cacheprovider -p no:randomly --basetemp="$PWD/.pytest_tmp/norm"` | `52 passed in 6.17s` | `0` |
| Full Suite — Reverse | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -q -p no:cacheprovider -p no:randomly --reverse --basetemp="$PWD/.pytest_tmp/rev"` | `52 passed in 5.81s` | `0` |
| Full Suite — Seeded Random (`20261205`) | `TMPDIR="$PWD/.pytest_tmp" .venv/bin/pytest -q -p no:cacheprovider --randomly-seed=20261205 --basetemp="$PWD/.pytest_tmp/rand"` | `52 passed in 5.79s` | `0` |

## 2. Coverage Breakdown (Mocks vs. Live)
- **Simulated / Ephemeral Loopback Sandbox Tests (50 unit/fault cases):** `test_policy.py` (28 cases), `test_memory.py` (8 cases), `test_dashboard.py` (6 cases, including Node VM inline JS DOM/XSS/stale/reconnect/in-flight check), `test_actions.py` (4 cases), `test_lm_studio_adapter.py` (3 cases), `test_faults.py` (1 case covering 10x concurrency + 401/302/bad-JSON/oversized/timeout/stopped-server).
- **Live Service & Restart Integration Tests (2 integration cases + live Gemini CLI):**
  - `tests/integration/test_mcp_stdio_live.py` (`2 passed in 1.61s` in clean-dir rehearsal) verifying all 6 MCP tools over `stdio` against live `http://127.0.0.1:1234` and SQLite restart persistence.
  - Real Gemini CLI (`0.72.0`) verification documented in `evidence/live_verification.md`: `gemini mcp list` (`Connected`), Stages 4–5 live tools (`f107cc71-5376-4542-8de3-652d2e61b67e`) cross-checked with `curl`, and Stage 6 memory proposal/approval/restart/deletion acceptance across 3 fresh CLI sessions (`659583fd`, `13d54dc1`, `3701d902`).
- **Real Browser E2E Verification (Stage 7):** Headless `/usr/bin/firefox` (`161.0.1`) via `/snap/bin/geckodriver` verified live DOM rendering (version, mode, read-only, loaded `qwen3.5-9b`, permissions, seeded cross-process audit event, `0` console/page errors) and transition to `disconnected` / `Reconnecting...` when the dashboard server stopped.

## 3. Clean-Directory Extraction, Parity & Lifecycle Rehearsal
Executed via `.venv/bin/python scripts/rehearse_lifecycle.py` (exit `0`):
- **Archive & Manifest Checksums:** Verified `dist/SHA256SUMS` (`fb2115bfcd89129f7d026e7b16f7f1b3696f95a6cf32e3c9b424df2d43064fb5`) and all `31` files in `MANIFEST.json`.
- **Isolated Offline Locked Install:** `uv sync --frozen --offline --python /usr/bin/python3` into clean `.rehearsal_tmp/venv`.
- **Shipped Tests Re-run from Extracted Archive:** `50 passed in 4.39s` (`tests/unit`, `tests/fault`) and `2 passed in 1.61s` (`tests/integration` against live LM Studio).
- **Version Parity:** `VERSION` (`0.1.0`) == installed package metadata (`0.1.0`) == `bridge_capabilities()["version"]` (`0.1.0`) == dashboard `GET /api/status` (`0.1.0`).
- **Lifecycle & Functional Rollback Proof:** Install (`0.1.0`) -> seed SQLite rehearsal fact -> Upgrade (`0.1.1rc0`) -> Rollback (`0.1.0`) -> post-rollback functional check (`mcp_version: "0.1.0"`, `db_count: 1`, `dash_status: 200`) -> Uninstall (`import bridge` fails cleanly).

## 4. Static, Type & Security Scanners
- `.venv/bin/ruff check --no-cache src tests scripts` → `All checks passed!` (exit `0`).
- `.venv/bin/bandit -r src -q` → `0` issues (exit `0`).
- `.venv/bin/bandit -r src scripts -ll -q` → `0` Medium/High issues (exit `0`).
- `.venv/bin/pip-audit --local` → `No known vulnerabilities found` (exit `0`; local `tim-mcp-bridge 0.1.0` skipped as not on PyPI).
- `.venv/bin/mypy src scripts --ignore-missing-imports` → `Success: no issues found in 16 source files` (exit `0`).
- `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python scripts/security_audit.py` → `0` findings, `unavailable_external_tools: []` (exit `0`).
- **Documented Skips:** None for Stages 1–7 / 9–11 (`Stage 8` remote Streamable HTTP profile is intentionally disabled/unimplemented per roadmap).

## Verdict
**`PASS`** — All tests (`52/52` across 3 orders), static/security/type/dependency scanners (`ruff`, `bandit`, `pip-audit`, `mypy`, `security_audit.py`), clean-dir lifecycle & rollback checks, real headless Firefox dashboard E2E, and live Gemini CLI Stages 4–6 verification succeeded with **zero unresolved Critical/High/Medium/Low findings**. Ready for Tim's explicit Stage 12 deployment sign-off (`evidence/deployment_plan.md`).
