# Tim's MCP Bridge 1.1 — Universal Agentic Development Engine

Version 1.1 expands the existing stdio MCP server from 33 to 64 native tools
without removing or renaming any previous tool. The default remains read-only,
approval-gated writes/execution and the existing sandbox/security boundaries.

## Verified fixes

- **Large-file reading and hashes (`ide_read_file`)**: bounded byte or line
  pagination, UTF-8-safe page boundaries, full-file SHA-256 streamed separately
  from `segment_sha256`, explicit file size/range/truncation/encoding/cursor
  metadata, and small-file compatibility.
- **Targeted editing (`ide_patch_preview`/`apply`/`undo`)**: range replacement,
  exact `old_text` replacement, strict unified diffs, rename, expected base
  hashes required for targeted/diff/rename changes, rejection of stale,
  ambiguous, overlapping or malformed edits, atomic apply and undo with
  mode/line-ending/untouched-byte preservation.
- **Build variants (`build_plan`/`build_run`)**: stable task/variant IDs,
  explicit variant selection, `VARIANT_NOT_FOUND`/`AMBIGUOUS_VARIANT`,
  immutable plans with `plan_id`, manifest fingerprints, environment needs and
  expected artifacts, plus `PLAN_CHANGED`/`PLAN_ALREADY_USED` revalidation.
- **Sandbox virtualenv fix**: interpreter paths resolve the parent directory but
  keep the venv Python symlink name, so sandboxed builds retain venv packages.

## New capability groups

- **Code intelligence**: `ide_index`, `ide_retrieve`, `ide_definitions`,
  `ide_references`, `ide_implementations`, `ide_dependencies` with bounded
  indexing, ignore/protected-file rules and labelled heuristic fallbacks.
- **Lifecycle**: `ide_toolchains`, `ide_list_scaffolds`, `ide_scaffold_plan`,
  `ide_scaffold_apply`, `ide_dependency_plan`, `ide_prepare_dependencies`.
- **Durable jobs**: `job_start`, `job_status`, `job_list`, `job_output`,
  `job_cancel`, `job_reconcile` with durable receipts, bounded paginated
  output, process-group cleanup and restart reconciliation.
- **Artifacts and previews**: `artifact_index`, `artifact_list`,
  `artifact_inspect`, `artifact_retrieve`, `artifact_preview_start`/`stop`/`list`,
  `native_launch`/`inspect`/`list`/`stop`.
- **Operator grants and client discovery**: scoped operator-created grants
  (`scripts/bridge_grants.py`, integrated with approval checks),
  `bridge_profiles` and `bridge_tool_groups` for compact progressive discovery.
- **Setup, doctor and reference agent**:
  `tim-mcp-bridge/scripts/bridge_setup_wizard.py`,
  `tim-mcp-bridge/scripts/lmstudio_reference_agent.py` and the
  [migration](MIGRATION_GUIDE.md), [client profiles](CLIENT_PROFILES.md),
  [reference agent](REFERENCE_AGENT.md) and
  [Linux upgrade/rollback](UPGRADE_ROLLBACK_LINUX.md) guides.

## Acceptance checks and limits

Run from the checkout root:

```bash
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q
.venv/bin/python -m pytest tests/ide_server -q
./scripts/run_bridge.sh --selftest
./scripts/mcp_probe.py
```

The checked-in suite covers the real Bridge over stdio plus disposable
workspaces. It includes the 300 KB UTF-8/read/hash test, targeted edits and
rollback, stale hash and changed-plan rejection, invalid and valid build
variants, a real failing project fixed and rebuilt, durable jobs (including
cancellation and restart cases), grants/refusals, artifacts/previews and the
install/update/rollback checks.

Live external checks on this machine: LM Studio was reachable with 7 models.
A real `openai/gpt-oss-20b` run through the reference harness against the
checkout launcher completed a full live cycle in 7 turns: `ide_list_projects`,
`ide_read_file`, `ide_patch_preview`, approved `ide_patch_apply`, `build_run
test` with exit code 0, and `build_run build` with exit code 0. The harness
reported `status: "completed"`, `live_model_tested: true`, `file_fixed: true`,
`patch_applied: true`, `test_passed: true`, `build_passed: true`, bridge
version `1.1.0` and 64 tools. That run was recorded before the upstream
per-call operator-confirmation change was merged; an unattended rerun now
stops honestly with `OPERATOR_UNAVAILABLE` unless a human confirms at the
terminal or through a client that delivers elicitation.
Two other listed models (`qwen/qwen4-35b-a3b`, `google/gemma-4-26b-a4b-qat`)
failed to load in LM Studio. No Source Forge GUI session was available for an
interactive client drive and that step remains unverified, not mocked. The
live installation, Git history and client configurations were not changed.
