# Stage 11 Release Qualification Report

- **Release / Version:** `tim-mcp-bridge 0.1.0`
- **Qualified Candidate Commit:** `1d30f91418ccbeaed1d8dd5ad0fc29d3b50854e8`
- **Target OS:** `Ubuntu 26.04.1 LTS (x86_64)` on `livingroom-MS-7E51`
- **Archive Path:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/tim-mcp-bridge-0.1.0.tar.gz`
- **Archive SHA-256:** `96bcc9209276ea44c87d643c30d84e7429352da740096906831c192e228471c2`
- **Checksums File:** `/home/livingroom/JAWBS/tim-mcp-bridge/dist/SHA256SUMS`

## 1. Test Suite Execution (3 Orders)
Note: Pytest tempfiles were directed to repo-local `.pytest_tmp` (`TMPDIR`) due to `/tmp` per-user tmpfs quota limits (`Errno 122`).

| Order | Command | Result | Exit Code |
|---|---|---|---|
| Normal | `.venv/bin/pytest -q -p no:randomly --basetemp=.pytest_tmp/norm` | `38 passed in 3.40s` | `0` |
| Reverse | `.venv/bin/pytest -q -p no:randomly --reverse --basetemp=.pytest_tmp/rev` | `38 passed in 3.40s` | `0` |
| Seeded Random (`20261205`) | `.venv/bin/pytest -q --randomly-seed=20261205 --basetemp=.pytest_tmp/rand` | `38 passed in 3.43s` | `0` |

## 2. Coverage Breakdown (Mocks vs. Live)
- **Simulated / Local Sandbox Tests (27 unit/fault cases):** `test_policy.py`, `test_lm_studio_adapter.py` (explicit `mode="simulated"` + dead-port live non-fallback check), `test_memory.py`, `test_actions.py`, `test_dashboard.py`, `test_faults.py` (ephemeral loopback HTTP fault sandbox: 401, 302 redirect, invalid JSON, oversized payload, timeout, stopped server, 10x concurrency).
- **Live Service & Restart Integration Tests (2 integration cases, 6/6 enabled MCP tools):** `test_mcp_stdio_live.py` spawning `.venv/bin/python -m bridge.server` over `stdio` against live `http://127.0.0.1:1234` (`14` models, `qwen3.5-9b` loaded) cross-checked with direct `httpx.get`, plus SQLite memory proposal -> approval -> process restart retrieval -> deletion verification.

## 3. Clean-Directory Extraction, Parity & Lifecycle Rehearsal
Executed via `.venv/bin/python scripts/rehearse_lifecycle.py`:
- **Archive & Manifest Checksums:** Verified `SHA256SUMS` and all `30` files in `MANIFEST.json`.
- **Isolated Offline Locked Install:** `uv sync --frozen --offline --python /usr/bin/python3` into clean `.rehearsal_tmp/venv`.
- **Shipped Test Re-run (unit + fault):** `36 passed in 2.11s`.
- **Version Parity:** `VERSION` (`0.1.0`) == installed package metadata (`0.1.0`) == `bridge_capabilities()["version"]` (`0.1.0`) == dashboard `GET /api/status` (`0.1.0`).
- **Lifecycle Rehearsal:** Install (`0.1.0`) → Upgrade (`0.1.1rc0`) → Rollback (`0.1.0`) → Uninstall (`import bridge` fails cleanly).

## 4. Static Checks & Documented Skips
- `.venv/bin/ruff check src tests scripts` → `All checks passed!` (exit `0`).
- `.venv/bin/python scripts/security_audit.py` → `34` tracked files scanned, `0` findings.
- **Unavailable / Skipped Checks (Explicit):** `bandit` and `pip-audit` not installed on host; Gemini CLI interactive tool invocation blocked pending interactive folder trust by Tim (`gemini mcp list` verified discovery of `tim-lab` at exit `0`).

## Verdict
**`PASS`** — All mandatory tests, live integration checks for all 6 enabled tools, version parity, checksum/manifest verification, and clean-dir install/upgrade/rollback/uninstall rehearsals succeeded with zero open critical/high findings. Ready for Tim's explicit Stage 12 deployment approval.
