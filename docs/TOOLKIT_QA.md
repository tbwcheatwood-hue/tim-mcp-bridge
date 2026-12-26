# Toolkit end-to-end QA

This document records the client-compatibility and regression checks for the
standalone toolkit conversion. All tests use disposable workspaces and state
directories in the system temp directory. They do not change the live v0.1.0
install, the development checkout, client configuration files, or any ALS or
other client settings. Nothing is pushed, deployed or exposed on a public endpoint.

## Fixture matrix

Committed source-only fixtures live at
`tim-mcp-bridge/tests/fixtures/toolkit/`:

| Fixture | Kind | Purpose | Initial state |
| --- | --- | --- | --- |
| `cli_app/` | Python CLI package with `pyproject.toml`, tests and `__main__.py` | Patch flow, failing test → fix → pass, zipapp build | `pytest` fails 2 tests due to off-by-one bug |
| `web_app/` | Static HTML/CSS/JS app using Node built-ins only | Node test, build script, loopback preview | `node --test` passes; build writes `dist/index.html` |
| `native_app/` | C app with `CMakeLists.txt` and CTest | CMake configure/build/test and native artifact | builds `build/native_app`, prints `native_app ok` |
| `slow_app/` | Python project with a sleeping test | Cancellation and subprocess cleanup | test writes its pid and sleeps |

Fixtures contain no generated `dist/`, `build/`, caches or pid files. Tests
copy them into `tmp_path` before use.

## Host toolchains checked

Verified on this host (2026-12-17, Ubuntu 26.04 x86_64):

| Toolchain | Status | Version |
| --- | --- | --- |
| Python / pytest | available | Python 3.14.4, pytest 8.4.2 |
| Node.js / npm | available | Node v24.22.3, npm 11.19.1 |
| C / CMake / Make / gcc | available | gcc 15.2.0, CMake 4.2.3 |
| Rust / Cargo | available | rustc/cargo 1.100.1 |
| Dart / Flutter | available | Dart 3.14.0, Flutter 3.50.1 |
| PHP | available | PHP 8.5.4 |
| Go / Java / .NET / Meson | missing on this host | reported as `missing_toolchain`, not verified |

Adapter statuses are always explicit: `verified`,
`implemented_unverified`, `missing_toolchain`, or `not_implemented`.

Standalone fixture checks run during development (on temp copies):

```bash
PY=/home/livingroom/tim-mcp-bridge/github-main/.venv/bin/python
$PY -m pytest <tmp>/cli_app -q          # initially 2 failed
(cd <tmp>/cli_app && $PY -m zipapp cli_app -o dist/cli_app.pyz -p "/usr/bin/env python3")
(cd <tmp>/web_app && node --test && node scripts/build.mjs)
(cd <tmp>/native_app && cmake -S . -B build && cmake --build build && ctest --test-dir build)
```

## Real MCP client end-to-end checks

`tim-mcp-bridge/tests/test_toolkit_e2e.py` spawns the real bridge over stdio
with a real `mcp` SDK client and disposable state:

1. **Discovery** — `tools/list`, `bridge_capabilities`,
   `bridge_registry_list`/`bridge_registry_inspect`, `build_adapters`,
   `ide_list_projects`.
2. **Inspection** — `ide_read_file`, bounded `ide_search_text`, `ide_symbols`.
3. **Plan** — `build_plan` shows command and working directory without running.
4. **Real failure** — `build_run` test on `cli_app` returns a real nonzero exit
   code and structured diagnostics.
5. **Preview and apply** — stale expected hash rejected; `ide_patch_preview`
   then `ide_patch_apply` with `approve=true` fixes `cli_app/core.py`.
6. **Fix and build** — rerun test passes; `build_run` build produces a real
   `.pyz` artifact with bytes and hash; artifact verified on disk.
7. **Web app** — Node test/build pass; `build_preview_start` returns a loopback
   `127.0.0.1` URL; an HTTP GET fetches the built page; preview stops.
8. **Native app** — CMake build produces `native_app` artifact; the executable
   runs successfully; CTest passes.
9. **Denied access** — read-only patch apply/build refused with `READ_ONLY`;
   out-of-scope patch refused with `WRITE_SCOPE`/`PATH_DENIED`; a user edit
   between preview and apply causes stale-patch refusal and is preserved.
10. **Undo** — applied bridge-owned patch restores the prior user contents.
11. **Cancellation** — long-running `slow_app` test is cancelled through
    `build_cancel`; the child process group is cleaned up and the run reports
    cancelled.
12. **Missing toolchain** — a Go project on a host without Go reports
    `missing_toolchain`/unavailable and never fakes success.
13. **Broken imported server** — an operator-approved import entry pointing at
    a missing server reports `unavailable`; native tools keep working.

Every MCP request has a timeout. The bridge process and any preview/child
processes are stopped when a test finishes.

## Probe and regression commands

```bash
cd tim-mcp-bridge
./.venv/bin/python -m pytest tests -q
../.venv/bin/python -m pytest tests/ide_server -q

# Probe deadline/cleanup tests and real SDK handshake with disposable state
cd tim-mcp-bridge
./.venv/bin/python -m pytest tests/test_probe_deadlines.py tests/test_mcp_probe_integration.py -q
```

When running toolkit e2e directly, use the bridge virtualenv so the MCP SDK
and pytest are importable:

```bash
/home/livingroom/tim-mcp-bridge/github-main/.venv/bin/python -m pytest \
  tim-mcp-bridge/tests/test_toolkit_e2e.py -q
```

## Safety boundaries tested

- No public listener: previews bind to `127.0.0.1` only; bridges are stdio.
- No unrestricted shell: only discovered typed tasks/build operations execute.
- Approval and scope: `approve=true`, `BRIDGE_WRITE_ALLOW` and named
  `BRIDGE_ALLOWED_OPERATIONS` are required for coding operations.
- Read-only default remains unchanged for existing tools and new write tools.
- No automatic git commit, push or deployment from bridge tools.
- No live migration, live install modification or client config change.

## 1.1 upgrade acceptance coverage

`tests/test_upgrade_gates.py` adds direct checks for the 1.1 gates on real
files and subprocesses: a 300 KB file read in bounded pages with an exact
full-file SHA-256, a UTF-8 character split across the page boundary, a stale
truncated-prefix hash rejected without modifying the file, targeted/diff edits
that preserve untouched bytes/mode/CRLF and roll back, ambiguous/overlapping/
malformed edits rejected, missing base hashes rejected, build variant selection
with unknown-variant rejection and changed-plan/duplicate-plan rejection, a
real failing project diagnosed, patched, retested and built, operator grant
approval/revocation with read-only still enforced, scoped path/protected-file/
execution refusals, and new tools wired through `build_server`.

Additional module suites cover code intelligence, durable jobs, lifecycle and
toolchains, grants, client profiles/wizard and artifacts/previews/native
launches. Live model checks through LM Studio remain explicitly conditional
and are reported as unavailable unless a real loaded model performs the
reference cycle; see `tim-mcp-bridge/docs/REFERENCE_AGENT.md`.
