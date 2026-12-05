# Stage 9–10 Audit & Finding Ledger

## Cycle 1 — Initial Self-Audit
- **Candidate Audited Commit:** `7631cbde6437fd3e6ecf08df2a6accf6a6ae277e`
- **Rescan / Repair Commit:** `fe412748b1a017fdd5cac74083106249607569e2`
- **Tools Executed:**
  - `.venv/bin/ruff check src tests scripts` (exit `0`, 0 errors)
  - `.venv/bin/python scripts/security_audit.py` (31 tracked files scanned, 0 findings on rescan)
- **Unavailable External Scanners (Explicitly Recorded):** `bandit` (not installed), `pip-audit` (not installed)
- **External Config Integrity Check:** `~/.lmstudio/mcp.json` untouched (`server_count: 0`), `~/.gemini/` untouched.

| ID | Severity | Affected Commit | Reproduction | Fix Commit | Regression Test | Evidence Path | State |
|---|---|---|---|---|---|---|---|
| F-001 | Low | `7631cbd` | `MemoryService.search("ns", "%")` matched non-percent values via unescaped SQLite `LIKE` wildcards (`count=1`) | `fe41274` | `tests/unit/test_memory.py::test_search_escapes_like_wildcards` | `evidence/audit_ledger.md` | verified |
| F-002 | Medium | `7631cbd` | `BRIDGE_MODE=bogus` caused `bridge_capabilities()` to raise unhandled `PolicyViolationError` | `fe41274` | `tests/unit/test_policy.py::test_server_handles_invalid_env_config_without_unhandled_crash` | `evidence/audit_ledger.md` | verified |
| F-003 | Low | `7631cbd` | `SECRET_VALUE_PATTERNS` `\s*` matched across newlines in prose; dashboard `/api/status` lacked explicit JSON 500 guard | `fe41274` | `tests/unit/test_policy.py`, `tests/unit/test_dashboard.py` | `evidence/audit_ledger.md` | verified |

---

## Cycle 2 — Independent PDF-Referenced Audit & Stage 10 Repair/Rescan
- **Candidate Audited Commit:** `c4d1cac190dfd9caec917cc9e103dc5a9b0c52ae`
- **Stage 10 Repair Commits:** `9f1082d616eed074b9854d7ddb45e4b1551432b5` (`AUD-F01`–`AUD-F14`), `161ebcc5027b348bc093f694b7fc55c56884fb78` (`AUD-F15` `bandit`/`mypy` fixes)
- **Rescan Verification on `161ebcc`:**
  - `.venv/bin/ruff check --no-cache src tests scripts` (exit `0`, `All checks passed!`)
  - `.venv/bin/bandit -r src -q` (exit `0`, `0` issues)
  - `.venv/bin/bandit -r src scripts -ll -q` (exit `0`, `0` Medium/High issues)
  - `.venv/bin/pip-audit --local` (exit `0`, `No known vulnerabilities found`; local `tim-mcp-bridge 0.1.0` skipped as expected)
  - `.venv/bin/mypy src scripts --ignore-missing-imports` (exit `0`, `Success: no issues found in 16 source files`)
  - `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python scripts/security_audit.py` (exit `0`, `0` findings, `unavailable_external_tools: []`)
  - Multi-order `pytest` (with repo-local `.pytest_tmp` cleaned up afterward):
    - Full Suite Normal / Reverse / Seeded Random (`20261205`): `52 passed` in all 3 orders (exit `0`: `6.17s` / `5.81s` / `5.79s`)
  - Clean-dir release lifecycle rehearsal (`.venv/bin/python scripts/rehearse_lifecycle.py`): `31` manifest files verified, `50` unit/fault + `2` live integration passed from extracted tarball, SQLite persistence & functional checks verified post-rollback (exit `0`)
  - Real headless Firefox (`161.0.1` + `/snap/bin/geckodriver`) E2E dashboard check: live + disconnect/reconnect verified, `0` console/page errors.
  - Live Gemini CLI (`0.72.0`) verification: `gemini mcp list` (`Connected`), Stages 4–5 (`f107cc71-5376-4542-8de3-652d2e61b67e`), and Stage 6 memory acceptance across 3 restarts (`659583fd`, `13d54dc1`, `3701d902`).
- **Remaining Out-of-Scope / Unimplemented Areas:** Stage 8 remote Streamable HTTP profile (disabled by default; specification-only in `docs/operations.md`).

| ID | Severity | PDF Ref | Affected Commit | Reproduction | Fix Commit | Regression Test | Evidence Path | State |
|---|---|---|---|---|---|---|---|---|
| `AUD-F01` | High | Stage 7 | `c4d1cac` | `ControlledActionController.execute()` returned cached `executed=True` for any forged `approval_id`/`token`/`actor_id`/`args` sharing a prior `idempotency_key` | `9f1082d` | `tests/unit/test_actions.py::test_idempotent_replay_rejects_mismatched_actor_token_or_args` | `evidence/audit_ledger.md` | verified |
| `AUD-F02` | High | Stage 7 | `c4d1cac` | `preview()` directly returned signed execution `token` with `status='pending'` (self-approval bypass) and `reject()` accepted empty `actor_id` | `9f1082d` | `tests/unit/test_actions.py::test_preview_cannot_execute_without_separate_approval_and_reject_requires_actor` | `evidence/audit_ledger.md` | verified |
| `AUD-F03` | High | Stage 3 / Stage 9 | `c4d1cac` | `HTTP_PROXY=http://127.0.0.1:<port>` hijacked `bounded_http_get_json("http://127.0.0.1:9/v1/models")` because `httpx.AsyncClient` defaulted to `trust_env=True` | `9f1082d` | `tests/unit/test_policy.py::test_bounded_http_ignores_env_http_proxy` | `evidence/audit_ledger.md` | verified |
| `AUD-F04` | High | Stage 6 | `c4d1cac` | `MemoryService.propose(operation="delete", key="harmless_temp_note", record_id=<critical_id>)` queued spoofed key name and deleted target record on approval | `9f1082d` | `tests/unit/test_memory.py::test_update_and_delete_reject_mismatched_key_for_record_id` | `evidence/audit_ledger.md` | verified |
| `AUD-F05` | High | Stage 7 | `c4d1cac` | Dashboard `AuditLogger` only read in-process `deque` (missing `bridge.server` events) and `TOOL_PERMISSIONS` was hardcoded despite `actions_enabled=True` | `9f1082d` | `tests/unit/test_dashboard.py::test_dashboard_reflects_cross_process_audit_events_and_dynamic_permissions` | `evidence/audit_ledger.md` | verified |
| `AUD-F06` | High | Stages 4, 6, 7, 9, 11 | `c4d1cac` | `qualification_report.md` declared `PASS` despite untrusted/disabled `tim-lab` in Gemini CLI, zero browser tests, unavailable `bandit`/`pip-audit`, and misstated unit count (`27` vs `36`) | `161ebcc` (external gates closed) | `evidence/live_verification.md` (Gemini CLI `f107cc71`, `659583fd`, `13d54dc1`, `3701d902`; Firefox E2E; `bandit`/`pip-audit`/`mypy` clean) | `evidence/qualification_report.md` | verified |
| `AUD-F07` | Medium | Stage 6 | `c4d1cac` | `propose(source="sk-...")` persisted raw secrets; `restore_database(empty.db)` wiped memory schema; `#` in DB path broke `file:...` URI | `9f1082d` | `tests/unit/test_memory.py::test_source_rejects_secrets_restore_validates_schema_and_special_char_paths` | `evidence/audit_ledger.md` | verified |
| `AUD-F08` | Medium | Stage 3 | `c4d1cac` | `BRIDGE_MODE="Bearer ..."` returned unredacted secret in tool error; `lm_studio_models` error omitted schema fields; memory/model rejects lacked audit events | `9f1082d` | `tests/unit/test_policy.py::test_tool_errors_are_redacted_audited_and_schema_complete` | `evidence/audit_ledger.md` | verified |
| `AUD-F09` | Medium | Stages 3, 6, 11 | `c4d1cac` | `validate_loopback_url` accepted arbitrary base URL paths and non-editable `BridgeConfig.from_env()` defaulted `memory_db_path` inside `site-packages` parent | `9f1082d` | `tests/unit/test_policy.py::test_base_url_rejects_path_prefix_and_default_db_outside_site_packages` | `evidence/audit_ledger.md` | verified |
| `AUD-F10` | Medium | Stage 7 | `c4d1cac` | `start_dashboard_server(host="::1")` crashed with `gaierror` (`AF_INET`), lacked `Host` validation / security headers, and `refresh()` lacked in-flight guard | `9f1082d` | `tests/unit/test_dashboard.py::test_dashboard_ipv6_security_headers_and_host_validation` | `evidence/audit_ledger.md` | verified |
| `AUD-F11` | Medium | Stage 5 Gate | `c4d1cac` | Top-level `LMStudioAdapter` imports in `server.py` and `dashboard.py` crashed on startup if `lm_studio.py` was removed | `9f1082d` | `tests/unit/test_policy.py::test_bridge_starts_cleanly_with_zero_registered_adapters` | `evidence/audit_ledger.md` | verified |
| `AUD-F12` | Medium | Stages 11–12 | `c4d1cac` | `deployment_plan.md` relocated `.venv` via `mv` after `uv sync`; `rehearse_lifecycle.py` skipped integration tests & post-rollback functional checks | `9f1082d` | `scripts/rehearse_lifecycle.py` (executed post-rollback MCP, SQLite, dashboard, and integration verification) | `evidence/deployment_plan.md` | verified |
| `AUD-F13` | Low | Stage 5 | `c4d1cac` | `get_model_inventory()` truncated >100 models without `truncated` flag, left context lengths untyped, and omitted redaction on several string fields | `9f1082d` | `tests/unit/test_lm_studio_adapter.py::test_inventory_truncation_flag_type_validation_and_redaction` | `evidence/audit_ledger.md` | verified |
| `AUD-F14` | Low | Stages 3, 6, 9 | `c4d1cac` | `AuditLogger.record()` crashed on `stderr` `OSError` (observed `Errno 122`); `MemoryService` ran `_migrate()` write transaction on every read-only instance | `9f1082d` | `tests/unit/test_policy.py::test_audit_logger_survives_stderr_oserror`, `tests/unit/test_memory.py::test_readonly_queries_avoid_repeated_migrations` | `evidence/audit_ledger.md` | verified |
| `AUD-F15` | Medium | Stages 9–11 | `9f1082d` | `bandit` flagged `B310` (`urllib.request.urlopen` in `rehearse_lifecycle.py`) & `B101` (`assert` in `dashboard.py:104`); `mypy` flagged 6 errors in `server.py` (`ToolAnnotations` camelCase) & `memory_admin.py` | `161ebcc` | `.venv/bin/bandit -r src -q` (exit `0`), `.venv/bin/bandit -r src scripts -ll -q` (exit `0`), `.venv/bin/mypy src scripts --ignore-missing-imports` (exit `0`) | `evidence/audit_ledger.md` | verified |

## Coverage Classification (After `161ebcc`)
- **Reviewed & Tested:** `src/bridge/{__init__,version,policy_patterns,audit,policy,memory,memory_admin,actions,dashboard,server}.py`, `src/bridge/adapters/{__init__,registry,lm_studio}.py`, `.gemini/settings.json`, `scripts/{build_release,rehearse_lifecycle,security_audit}.py`, `docs/{architecture,operations,permissions}.md`, `tests/{unit,fault,integration}/*`.
- **Out of Scope (Disabled by Default):** Stage 8 remote Streamable HTTP profile (specification-only in `docs/operations.md`).
