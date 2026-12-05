# Stage 9–10 Audit & Finding Ledger

- **Candidate Audited Commit:** `7631cbde6437fd3e6ecf08df2a6accf6a6ae277e`
- **Rescan / Repair Commit:** `fe412748b1a017fdd5cac74083106249607569e2`
- **Tools Executed:**
  - `.venv/bin/ruff check src tests scripts` (exit `0`, 0 errors)
  - `.venv/bin/python scripts/security_audit.py` (31 tracked files scanned, 0 findings on rescan)
- **Unavailable External Scanners (Explicitly Recorded):** `bandit` (not installed), `pip-audit` (not installed)
- **External Config Integrity Check:** `~/.lmstudio/mcp.json` untouched (`server_count: 0`), `~/.gemini/` untouched.

## Finding Ledger

| ID | Severity | Affected Commit | Reproduction | Fix Commit | Regression Test | Evidence Path | State |
|---|---|---|---|---|---|---|---|
| F-001 | Low | `7631cbd` | `MemoryService.search("ns", "%")` matched non-percent values via unescaped SQLite `LIKE` wildcards (`count=1`) | `fe41274` | `tests/unit/test_memory.py::test_search_escapes_like_wildcards` | `evidence/audit_ledger.md` | verified |
| F-002 | Medium | `7631cbd` | `BRIDGE_MODE=bogus` caused `bridge_capabilities()` to raise unhandled `PolicyViolationError` | `fe41274` | `tests/unit/test_policy.py::test_server_handles_invalid_env_config_without_unhandled_crash` | `evidence/audit_ledger.md` | verified |
| F-003 | Low | `7631cbd` | `SECRET_VALUE_PATTERNS` `\s*` matched across newlines in prose; dashboard `/api/status` lacked explicit JSON 500 guard | `fe41274` | `tests/unit/test_policy.py`, `tests/unit/test_dashboard.py` | `evidence/audit_ledger.md` | verified |

## Coverage Classification
- **Reviewed & Tested:** `src/bridge/{version,policy_patterns,audit,policy,memory,memory_admin,actions,dashboard,server}.py`, `src/bridge/adapters/lm_studio.py`, `.gemini/settings.json`, `scripts/security_audit.py`.
- **Untested / Out of Scope:** Stage 8 remote Streamable HTTP profile (disabled by default; specification-only in `docs/operations.md`); `bandit` and `pip-audit` static scanners (not installed on host).
