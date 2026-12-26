# Migration Guide for Existing MCP Clients

This guide covers existing clients that already spawn Tim's MCP Bridge over
stdio. The bridge keeps all existing tool names and required arguments. New
arguments are optional, so an old configuration keeps working without changes.

## What stayed the same

- Transport: newline-delimited JSON-RPC over stdio. Diagnostics stay on stderr.
- Launchers: `~/.local/bin/tim-mcp-bridge` and `scripts/run_bridge.sh`.
- Policy: `BRIDGE_READ_ONLY=true` by default, `BRIDGE_WRITE_ALLOW` scope and
  per-call `approve=true`.
- The shared tool manifest at `tim-mcp-bridge/src/bridge/tools/manifest.json`
  remains the source for read versus write/exec tiers.
- Structured results keep the `{"ok": ..., "mode": "LIVE", "simulated": false}`
  envelope and stable error codes.

## Optional argument additions

### `ide_read_file`

Old call:

```json
{"path": "src/big.py"}
```

New optional pagination arguments:

- `offset` (byte offset), `max_bytes` (up to 262144 per call)
- `cursor` (`bytes:<n>` or `line:<n>`)
- `start_line`, `end_line`, `max_lines` (1-based line range)

`sha256` and `full_sha256` now always identify the complete file. The returned
page has `segment_sha256`, `range`, `has_more`, `next_offset` and
`next_cursor`; `encoding` is `utf-8`. Old small-file reads return the same
content and `truncated: false` fields.

### `ide_patch_preview` / apply / undo

Existing `new_content`, `content`, `delete` and `expected_sha256` calls still
work. New change inputs:

- `edits`: list of `{start_line, end_line, new_text}` or
  `{old_text, new_text, replace_all?}`. Targeted edits require
  `expected_sha256`.
- `diff`: a strict unified diff for one file. Requires `expected_sha256`.
- `rename_to`: move an existing file; requires `expected_sha256` and refuses
  an existing destination.

Ambiguous, overlapping, stale or malformed edits are rejected without changing
files. Preview then apply still revalidates the base hash and writes atomically.

### `build_plan` / `build_run`

Existing calls with `project`, `operation`, `variant?` still work. Additions:

- `task_id` selects an exact discovered task.
- `build_plan` returns an immutable plan with `plan_id`, `plan_fingerprint`,
  selected `variant`, exact `argv`/`setup_argv`, `cwd`, manifest fingerprints,
  environment requirements and expected artifacts.
- Pass `plan_id` to `build_run` to tie approval to that exact plan. If a
  manifest or task command changes before execution, the bridge returns
  `PLAN_CHANGED` and runs nothing. A consumed plan returns `PLAN_ALREADY_USED`.
- Unknown variants are rejected with `VARIANT_NOT_FOUND`; ambiguous variants
  return `AMBIGUOUS_VARIANT`.
- Cargo builds expose explicit `debug` and `release` variants. Node projects
  expose each matching package script as a variant (for example `build` and
  `build:prod`).

Clients that omit the new arguments keep the previous synchronous behavior and
the first compatible available task.

## Client configuration migration

Existing configs need no edit. If you want to adopt the new fields, use the
wizard to print a verified snippet instead of editing by hand:

```bash
tim-mcp-bridge/scripts/bridge_setup_wizard.py --list-profiles
tim-mcp-bridge/scripts/bridge_setup_wizard.py --print-profile generic-stdio
```

The wizard never writes a client configuration unless you pass an explicit
`--write-config PATH --profile NAME` pair. It creates a timestamped backup and
refuses to replace an existing `tim-bridge` entry without `--force`.

## Version metadata and tool catalog

- Bridge version metadata is reported by `bridge_health`, `bridge_capabilities`
  and `python -m bridge.server --version`.
- The tool manifest lists every native tool tier the IDE backend uses.
- Imported tools keep their operator-approved policy and are refreshed with
  `bridge_registry_refresh`.

## Verification after migration

```bash
tim-mcp-bridge/.venv/bin/python -m pytest tim-mcp-bridge/tests -q
tim-mcp-bridge/scripts/bridge_setup_wizard.py --json --workspace /path/to/workspace
scripts/mcp_probe.py
```

The wizard default is non-mutating. `--test-mutation` exercises approval only
inside a temporary disposable workspace.
