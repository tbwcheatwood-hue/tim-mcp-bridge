# Code Navigation and Safe Editing

`EditingService` in `tim-mcp-bridge/src/bridge/editing.py` provides the native
code navigation and editing tools for the standalone MCP toolkit. All paths
use the bridge workspace policy: paths outside the workspace, `.env`, VCS/build
directories and key material are refused or skipped.

## Read-only navigation

| Tool | Method | What it does |
| --- | --- | --- |
| `ide_search_text` | `EditingService.search_text` | Bounded literal or regex text search with optional context lines, include globs and result limits (max 500 results, 512 KiB per file, 8 MiB scanned). |
| `ide_symbols` | `EditingService.find_symbols` | Python AST symbols and regex symbol extraction for JavaScript/TypeScript, Go, Rust, C/C++, JVM, C#, Ruby, PHP, Bash, Dart and common scripting languages. Optional LSP `textDocument/documentSymbol` for a single file. |
| `ide_diagnostics` | `EditingService.diagnostics` | Optional LSP diagnostics or local static diagnostics: Python `ast.parse`, JSON parsing and `node --check` for JavaScript. No project code is executed. |

### Optional language servers

Configure operator-trusted language servers with `BRIDGE_LSP_SERVERS`, a JSON
object mapping a language, file suffix or `"*"` to an argv list:

```bash
export BRIDGE_LSP_SERVERS='{"python":["pyright-langserver","--stdio"]}'
export BRIDGE_LSP_TIMEOUT=5
```

The server command comes only from the operator environment, never from a
tool argument. Each LSP process runs through the bubblewrap sandbox with a
read-only workspace, a private writable scratch directory, safe environment
variables and networking disabled. If isolation is unavailable, diagnostics
returns `lsp_error` and falls back to static checks; it does not start an
unsandboxed server. LSP requests use `Content-Length` JSON-RPC framing with a
hard deadline. On timeout, the probe discards the session, returns the static
fallback where needed and terminates the child process group.

`EditingService` keeps a small pool of warm LSP sessions keyed by workspace,
language and command, and reuses them across `ide_diagnostics` and
`ide_symbols` calls. The default limit is 4 sessions; set
`BRIDGE_LSP_MAX_SESSIONS` to change it. Idle sessions expire after 60 seconds
by default; set `BRIDGE_LSP_IDLE_SECONDS` to change it. Expiry, explicit
service close and process exit close the child process group and remove each
session scratch directory. A dead or timed-out session is replaced on the
next request.

`ide_symbols` caches static symbols per file using path, modification time,
size and language, so workspace-wide queries only parse new or changed files.
The cache is bounded and evicts least-recently-used entries. Diagnostics map
LSP severities and line/column positions to the shared `Diagnostic` shape.

## Multi-file patches

`ide_patch_preview` accepts a non-empty list of changes:

```json
{
  "changes": [
    {"path": "app/src/calc.py", "new_content": "...", "expected_sha256": "<optional current sha256>"},
    {"path": "app/src/new.py", "new_content": "..."},
    {"path": "app/old.py", "new_content": null, "delete": true}
  ]
}
```

Preview is read-only and works in read-only mode. It validates every path,
captures the current SHA-256 of each existing file, rejects a supplied
`expected_sha256` that does not match, generates bounded unified diffs and
caches the preview under a `patch_id`. It reports `allowed_in_scope` for each
file based on `BRIDGE_READ_ONLY` and `BRIDGE_WRITE_ALLOW`.

`ide_patch_apply(patch_id, approve=true)` enforces `_require_write_scope` for
every changed path (read-only, write allowlist and explicit approval). It
re-checks every current file hash immediately before writing. A stale preview
is refused with `STALE_PATCH` and no files are changed. Writes use temporary
files in the same directory, `fsync` and `os.replace`; a failure rolls back
already applied files. The apply writes a bridge-owned undo record under
`<BRIDGE_DATA_DIR>/edits/<patch_id>.json` with mode `0600`.

`ide_patch_undo(patch_id, approve=true)` restores originals (or removes files
created by the patch) only when every current hash still matches the applied
hash. If the user changed a file after apply it returns `STALE_UNDO` and
leaves the user's work untouched.

No edits create git commits, push, or deploy. Use the existing
`ide_git_status` and `ide_git_diff` tools to review the resulting working tree.

## Audit and tests

Every navigation call and patch step is appended to the bridge audit ledger
(`ALLOW`/`DENY`, with redacted path and code details). Tests in
`tim-mcp-bridge/tests/test_navigation_editing.py` use real temporary files and
a real git repository to cover search bounds, symbol extraction, static and
fake LSP diagnostics with timeout cleanup, stale patch rejection, atomic
rollback, undo, policy refusals and git review.
