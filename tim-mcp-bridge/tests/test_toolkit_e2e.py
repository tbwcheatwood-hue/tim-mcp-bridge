"""End-to-end QA for the standalone toolkit over real MCP stdio.

These tests spawn the real bridge as a client does, copy committed fixtures into
a disposable workspace, and never touch the checkout's data directories, the
live install, or any client configuration. They require the integrated lead
tool surface (33 native tools) and the sandbox/toolchains available on the host.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_SRC = REPO_ROOT / "tim-mcp-bridge" / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "toolkit"

EXPECTED_NATIVE_TOOLS = frozenset(
    {
        "bridge_health",
        "bridge_capabilities",
        "system_status",
        "ide_status",
        "ide_list_projects",
        "ide_list_files",
        "ide_read_file",
        "ide_list_tasks",
        "ide_git_status",
        "ide_git_diff",
        "ide_read_output",
        "service_status",
        "lm_studio_models",
        "ide_write_file",
        "ide_run_task",
        "ide_start_server",
        "ide_stop_server",
        "ide_search_text",
        "ide_symbols",
        "ide_diagnostics",
        "ide_patch_preview",
        "ide_patch_apply",
        "ide_patch_undo",
        "bridge_registry_list",
        "bridge_registry_inspect",
        "bridge_import_discover",
        "bridge_registry_refresh",
        "build_plan",
        "build_run",
        "build_cancel",
        "build_preview_start",
        "build_preview_stop",
        "build_adapters",
    }
)


def _field(obj: Any, *names: str) -> Any:
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    if isinstance(obj, dict):
        for name in names:
            if obj.get(name) is not None:
                return obj[name]
    return None


def _payload(result: Any) -> dict[str, Any]:
    structured = _field(result, "structured_content", "structuredContent")
    if isinstance(structured, dict):
        nested = structured.get("result", structured)
        if isinstance(nested, dict):
            return nested
        return structured
    for block in getattr(result, "content", []) or []:
        text = _field(block, "text")
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    raise AssertionError(f"tool result had no JSON payload: {result!r}")


def _find_key(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if key in obj and obj[key] is not None:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key(item, key)
            if found is not None:
                return found
    return None


def _error_code(payload: dict[str, Any]) -> str | None:
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("code")) if error.get("code") is not None else None
    if isinstance(error, str):
        return error
    return None


def _exit_code(payload: dict[str, Any]) -> int | None:
    if "exit_code" in payload:
        value = payload.get("exit_code")
        return int(value) if value is not None else None
    nested = _find_key(payload, "exit_code")
    return int(nested) if nested is not None else None


def _artifact_paths(workspace: Path, project: str, payload: dict[str, Any]) -> list[Path]:
    artifacts = payload.get("artifacts")
    if artifacts is None:
        artifacts = _find_key(payload, "artifacts")
    if not isinstance(artifacts, list):
        return []
    found: list[Path] = []
    for item in artifacts:
        raw = item.get("path") if isinstance(item, dict) else item
        if not isinstance(raw, str) or not raw:
            continue
        candidate = Path(raw)
        candidates = [candidate] if candidate.is_absolute() else [
            workspace / candidate,
            workspace / project / candidate,
            workspace / project / Path(candidate).name,
        ]
        for path in candidates:
            if path.is_file():
                found.append(path)
                break
    return found


def _copy_fixtures(workspace: Path, *names: str) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copytree(FIXTURES / name, workspace / name)


@asynccontextmanager
async def _bridge(
    workspace: Path,
    state: Path,
    *,
    read_only: bool = False,
    write_allow: str = "cli_app,web_app,native_app",
    allowed_operations: str = "lint,format_check,type_check,test,build,package,preview",
    imports_config: Path | None = None,
    operator_fixture: bool = True,
    tool_groups: str | None = None,
    operator_channel: str = "terminal",
    elicitation_callback: Any = None,
    path_env: str | None = None,
):
    home = state.parent / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": path_env if path_env is not None else os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "PYTHONPATH": str(BRIDGE_SRC),
        "PYTHONUNBUFFERED": "1",
        "BRIDGE_WORKSPACE": str(workspace),
        "BRIDGE_DATA_DIR": str(state),
        "BRIDGE_READ_ONLY": "true" if read_only else "false",
        "BRIDGE_WRITE_ALLOW": write_allow,
        "BRIDGE_ALLOWED_OPERATIONS": allowed_operations,
        "BRIDGE_KILL_SWITCH": "false",
        "BRIDGE_OPERATOR_CHANNEL": operator_channel,
        "BRIDGE_IDE_URL": "http://127.0.0.1:9",
    }
    if imports_config is not None:
        env["BRIDGE_MCP_IMPORTS_CONFIG"] = str(imports_config)
    if tool_groups is not None:
        env["BRIDGE_TOOL_GROUPS"] = tool_groups
    args = ["-m", "bridge.server"]
    if operator_fixture:
        # Inject a bounded simulator in the test process only; no production bypass.
        args = ["-c", "from bridge import command_engine; "
                "command_engine.confirm_in_terminal = lambda *_: True; "
                "from bridge.server import main; raise SystemExit(main())"]
    params = StdioServerParameters(
        command=sys.executable,
        args=args,
        cwd=str(workspace),
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream, elicitation_callback=elicitation_callback) as session:
            await asyncio.wait_for(session.initialize(), timeout=20.0)
            yield session


async def _call(
    session: ClientSession,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> dict[str, Any]:
    result = await asyncio.wait_for(
        session.call_tool(name, arguments or {}), timeout=timeout
    )
    payload = _payload(result)
    return payload


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _await_pid_file(path: Path, timeout: float = 15.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        await asyncio.sleep(0.1)
    raise AssertionError(f"child pid file was not written: {path}")


def _process_dead(pid: int) -> bool:
    for _ in range(60):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.05)
    return False


async def _full_workflow(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    state = tmp_path / "state"
    _copy_fixtures(workspace, "cli_app", "web_app", "native_app")

    async with _bridge(workspace, state) as session:
        listing = await asyncio.wait_for(session.list_tools(), timeout=20.0)
        names = {tool.name for tool in listing.tools}
        assert EXPECTED_NATIVE_TOOLS.issubset(names), sorted(EXPECTED_NATIVE_TOOLS - names)

        prompts = await asyncio.wait_for(session.list_prompts(), timeout=20.0)
        prompt_names = {prompt.name for prompt in prompts.prompts}
        assert "workflow_guide" in prompt_names, prompt_names
        guide = await asyncio.wait_for(
            session.get_prompt("workflow_guide", {"project": "cli_app"}), timeout=20.0
        )
        guide_text = json.dumps(guide.model_dump(mode="json"))
        assert "cli_app" in guide_text
        assert "ide_patch_preview" in guide_text
        assert "build_run" in guide_text

        caps = await _call(session, "bridge_capabilities")
        assert caps.get("ok") is True, caps
        assert EXPECTED_NATIVE_TOOLS.issubset(set(caps.get("supported_tools", [])))
        assert "workflow_guide" in caps.get("prompts", [])
        assert caps.get("sdk", {}).get("dynamic_tools", {}).get("available") is True
        assert caps.get("sdk", {}).get("errors") == []

        registry = await _call(session, "bridge_registry_list")
        assert registry.get("ok") is True, registry
        assert "ide_patch_preview" in json.dumps(registry)
        assert "build_run" in json.dumps(registry)
        inspect = await _call(session, "bridge_registry_inspect", {"name": "build_run"})
        assert inspect.get("ok") is True, inspect
        assert "execute" in json.dumps(inspect).lower() or "write" in json.dumps(inspect).lower()

        adapters = await _call(session, "build_adapters")
        assert adapters.get("ok") is True, adapters
        adapters_text = json.dumps(adapters).lower()
        assert "python" in adapters_text and "javascript" in adapters_text
        assert "verified" in adapters_text and "missing_toolchain" in adapters_text

        projects = await _call(session, "ide_list_projects")
        project_names = {
            item.get("name") for item in projects.get("projects", []) if isinstance(item, dict)
        }
        assert {"cli_app", "web_app", "native_app"}.issubset(project_names)

        # Inspect files, bounded search and symbol lookup.
        core_path = workspace / "cli_app" / "cli_app" / "core.py"
        read = await _call(session, "ide_read_file", {"path": "cli_app/cli_app/core.py"})
        assert read.get("ok") is True, read
        assert "return a + b + 1" in read.get("content", "")
        original_sha = read["sha256"]
        search = await _call(
            session,
            "ide_search_text",
            {"query": "a + b", "path": "cli_app", "max_results": 20},
        )
        assert search.get("ok") is True, search
        assert "core.py" in json.dumps(search)
        symbols = await _call(
            session, "ide_symbols", {"path": "cli_app", "query": "add", "max_results": 20}
        )
        assert symbols.get("ok") is True, symbols
        assert "add" in json.dumps(symbols)

        # Discovery/planning does not execute anything.
        plan = await _call(session, "build_plan", {"project": "cli_app", "operation": "test"})
        assert plan.get("ok") is True, plan
        plan_text = json.dumps(plan)
        assert "pytest" in plan_text
        assert "cli_app" in plan_text

        # Real failing test before the patch.
        failed = await _call(
            session,
            "build_run",
            {"project": "cli_app", "operation": "test", "approve": True, "timeout_seconds": 60},
            timeout=120.0,
        )
        assert _exit_code(failed) not in (0, None), failed
        assert _find_key(failed, "diagnostics"), failed
        assert not (workspace / "cli_app" / "dist").exists()

        # A stale expected hash is refused before any change.
        fixed_text = core_path.read_text(encoding="utf-8").replace(
            "return a + b + 1", "return a + b"
        )
        stale = await _call(
            session,
            "ide_patch_preview",
            {
                "changes": [
                    {
                        "path": "cli_app/cli_app/core.py",
                        "new_content": fixed_text,
                        "expected_sha256": "0" * 64,
                    }
                ]
            },
        )
        assert stale.get("ok") is False, stale
        assert _error_code(stale) in {
            "STALE_PATCH",
            "PATCH_STALE",
            "HASH_MISMATCH",
            "VERSION_MISMATCH",
            "EXPECTED_SHA256_MISMATCH",
        }
        assert core_path.read_text(encoding="utf-8").count("a + b + 1") == 1

        preview = await _call(
            session,
            "ide_patch_preview",
            {
                "changes": [
                    {
                        "path": "cli_app/cli_app/core.py",
                        "new_content": fixed_text,
                        "expected_sha256": original_sha,
                    }
                ]
            },
        )
        assert preview.get("ok") is True, preview
        patch_id = _find_key(preview, "patch_id")
        assert isinstance(patch_id, str) and patch_id
        applied = await _call(
            session, "ide_patch_apply", {"patch_id": patch_id, "approve": True}
        )
        assert applied.get("ok") is True, applied
        assert core_path.read_text(encoding="utf-8") == fixed_text

        # Same test now passes, then a real build artifact is produced.
        passed = await _call(
            session,
            "build_run",
            {"project": "cli_app", "operation": "test", "approve": True, "timeout_seconds": 60},
            timeout=120.0,
        )
        assert passed.get("ok") is True, passed
        assert _exit_code(passed) == 0, passed

        built = await _call(
            session,
            "build_run",
            {"project": "cli_app", "operation": "build", "approve": True, "timeout_seconds": 60},
            timeout=120.0,
        )
        assert built.get("ok") is True, built
        assert _exit_code(built) == 0, built
        cli_artifacts = _artifact_paths(workspace, "cli_app", built)
        assert cli_artifacts, built
        assert cli_artifacts[0].suffix == ".pyz"
        assert cli_artifacts[0].stat().st_size > 0
        artifact_meta = _find_key(built, "artifacts")
        assert artifact_meta

        # Web app: test, build artifact, loopback-only preview.
        web_test = await _call(
            session,
            "build_run",
            {"project": "web_app", "operation": "test", "approve": True, "timeout_seconds": 60},
            timeout=120.0,
        )
        assert web_test.get("ok") is True and _exit_code(web_test) == 0, web_test
        web_build = await _call(
            session,
            "build_run",
            {"project": "web_app", "operation": "build", "approve": True, "timeout_seconds": 60},
            timeout=120.0,
        )
        assert web_build.get("ok") is True and _exit_code(web_build) == 0, web_build
        web_artifacts = _artifact_paths(workspace, "web_app", web_build)
        assert web_artifacts and web_artifacts[0].name == "index.html", web_build
        assert "Hello from Tim bridge" in web_artifacts[0].read_text(encoding="utf-8")

        preview_start = await _call(
            session, "build_preview_start", {"project": "web_app", "approve": True}
        )
        assert preview_start.get("ok") is True, preview_start
        preview_url = _find_key(preview_start, "url")
        preview_id = _find_key(preview_start, "preview_id")
        assert isinstance(preview_url, str) and isinstance(preview_id, str)
        parsed = urlparse(preview_url)
        assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1", preview_url
        with urllib.request.urlopen(preview_url, timeout=5) as response:
            body = response.read().decode("utf-8", "replace")
        assert "Hello from Tim bridge" in body
        preview_stop = await _call(
            session, "build_preview_stop", {"preview_id": preview_id, "approve": True}
        )
        assert preview_stop.get("ok") is True, preview_stop

        # Native app: plan includes command/cwd, CMake builds real artifact.
        native_plan = await _call(
            session, "build_plan", {"project": "native_app", "operation": "build"}
        )
        assert native_plan.get("ok") is True, native_plan
        native_build = await _call(
            session,
            "build_run",
            {"project": "native_app", "operation": "build", "approve": True, "timeout_seconds": 90},
            timeout=150.0,
        )
        assert native_build.get("ok") is True, native_build
        assert _exit_code(native_build) == 0, native_build
        native_artifacts = _artifact_paths(workspace, "native_app", native_build)
        assert native_artifacts, native_build
        run_binary = subprocess.run(
            [str(native_artifacts[0])], capture_output=True, text=True, timeout=10, check=False
        )
        assert run_binary.returncode == 0, run_binary
        assert "native_app ok" in run_binary.stdout
        native_test = await _call(
            session,
            "build_run",
            {"project": "native_app", "operation": "test", "approve": True, "timeout_seconds": 90},
            timeout=150.0,
        )
        assert native_test.get("ok") is True and _exit_code(native_test) == 0, native_test


def test_full_toolkit_workflow_with_real_mcp_client(tmp_path: Path) -> None:
    asyncio.run(asyncio.wait_for(_full_workflow(tmp_path), timeout=240.0))


async def _denials_and_undo(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _copy_fixtures(workspace, "cli_app", "web_app")
    core_path = workspace / "cli_app" / "cli_app" / "core.py"
    web_path = workspace / "web_app" / "src" / "app.js"
    original_core = core_path.read_text(encoding="utf-8")
    fixed_core = original_core.replace("return a + b + 1", "return a + b")
    original_web = web_path.read_text(encoding="utf-8")

    # Read-only: preview may plan, apply/build must refuse and leave files alone.
    async with _bridge(
        workspace,
        tmp_path / "ro-state",
        read_only=True,
        write_allow="cli_app",
    ) as session:
        preview = await _call(
            session,
            "ide_patch_preview",
            {"changes": [{"path": "cli_app/cli_app/core.py", "new_content": fixed_core}]},
        )
        assert preview.get("ok") is True, preview
        patch_id = _find_key(preview, "patch_id")
        denied = await _call(
            session, "ide_patch_apply", {"patch_id": patch_id, "approve": True}
        )
        assert denied.get("ok") is False, denied
        assert _error_code(denied) == "READ_ONLY", denied
        assert core_path.read_text(encoding="utf-8") == original_core

        build_denied = await _call(
            session,
            "build_run",
            {"project": "cli_app", "operation": "test", "approve": True},
        )
        assert build_denied.get("ok") is False, build_denied
        assert _error_code(build_denied) == "READ_ONLY", build_denied

    # Writable with explicit scope: out-of-scope patch refused; stale patch
    # rejected after an external user edit; successful apply can be undone.
    async with _bridge(
        workspace,
        tmp_path / "rw-state",
        write_allow="cli_app",
    ) as session:
        outside_preview = await _call(
            session,
            "ide_patch_preview",
            {"changes": [{"path": "web_app/src/app.js", "new_content": "// changed\n"}]},
        )
        assert outside_preview.get("ok") is True, outside_preview
        outside_id = _find_key(outside_preview, "patch_id")
        outside_apply = await _call(
            session, "ide_patch_apply", {"patch_id": outside_id, "approve": True}
        )
        assert outside_apply.get("ok") is False, outside_apply
        assert _error_code(outside_apply) in {"WRITE_SCOPE", "PATH_DENIED"}
        assert web_path.read_text(encoding="utf-8") == original_web

        # Preview, then make a user edit before apply: must reject as stale.
        preview = await _call(
            session,
            "ide_patch_preview",
            {"changes": [{"path": "cli_app/cli_app/core.py", "new_content": fixed_core}]},
        )
        assert preview.get("ok") is True, preview
        stale_id = _find_key(preview, "patch_id")
        user_edit = original_core + "\n# user edit that must survive\n"
        core_path.write_text(user_edit, encoding="utf-8")
        stale_apply = await _call(
            session, "ide_patch_apply", {"patch_id": stale_id, "approve": True}
        )
        assert stale_apply.get("ok") is False, stale_apply
        assert _error_code(stale_apply) in {
            "STALE_PATCH",
            "PATCH_STALE",
            "HASH_MISMATCH",
            "VERSION_MISMATCH",
        }
        assert core_path.read_text(encoding="utf-8") == user_edit

        # Fresh preview on the user's file, apply and undo restores it.
        fresh = await _call(
            session,
            "ide_patch_preview",
            {"changes": [{"path": "cli_app/cli_app/core.py", "new_content": fixed_core}]},
        )
        fresh_id = _find_key(fresh, "patch_id")
        apply_ok = await _call(
            session, "ide_patch_apply", {"patch_id": fresh_id, "approve": True}
        )
        assert apply_ok.get("ok") is True, apply_ok
        assert core_path.read_text(encoding="utf-8") == fixed_core
        undo = await _call(
            session, "ide_patch_undo", {"patch_id": fresh_id, "approve": True}
        )
        assert undo.get("ok") is True, undo
        assert core_path.read_text(encoding="utf-8") == user_edit


def test_readonly_out_of_scope_stale_patch_and_undo(tmp_path: Path) -> None:
    asyncio.run(asyncio.wait_for(_denials_and_undo(tmp_path), timeout=90.0))


async def _missing_toolchain_and_broken_import(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _copy_fixtures(workspace, "cli_app")
    go_app = workspace / "go_app"
    go_app.mkdir()
    (go_app / "go.mod").write_text("module example.com/goapp\n\ngo 1.22\n", encoding="utf-8")
    (go_app / "main.go").write_text(
        'package main\nimport "fmt"\nfunc main(){ fmt.Println("hi") }\n',
        encoding="utf-8",
    )

    # Broken operator-approved import must not break native tools.
    imports = tmp_path / "imports.json"
    imports.write_text(
        json.dumps(
            {
                "servers": {
                    "broken": {
                        "command": ["/nonexistent/tim-bridge-import-server"],
                        "approved": True,
                        "approved_tools": ["ping"],
                        "permissions": {"ping": ["read"]},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    # Isolate tool discovery rather than depend on the runner lacking Go.
    bin_only = tmp_path / "missing-go-bin"
    bin_only.mkdir()
    if bubblewrap := shutil.which("bwrap"):
        (bin_only / "bwrap").symlink_to(Path(bubblewrap).resolve())
    async with _bridge(
        workspace,
        tmp_path / "import-state",
        write_allow="cli_app,go_app",
        imports_config=imports,
        path_env=str(bin_only),
    ) as session:
        discover = await _call(session, "bridge_import_discover")
        assert discover.get("ok") is True, discover
        discover_text = json.dumps(discover).lower()
        assert "broken" in discover_text
        assert "unavailable" in discover_text or "error" in discover_text
        refresh = await _call(session, "bridge_registry_refresh")
        assert refresh.get("ok") is True, refresh
        caps = await _call(session, "bridge_capabilities")
        assert caps.get("ok") is True, caps
        native_ok = await _call(session, "ide_list_projects")
        assert native_ok.get("ok") is True, native_ok
        registry = await _call(session, "bridge_registry_list")
        assert registry.get("ok") is True, registry
        assert "broken" in json.dumps(registry).lower()

        # Missing Go toolchain is reported honestly; no fake success.
        adapters = await _call(session, "build_adapters")
        catalog_text = json.dumps(adapters).lower()
        assert "go" in catalog_text
        plan = await _call(session, "build_plan", {"project": "go_app", "operation": "build"})
        plan_text = json.dumps(plan).lower()
        if plan.get("ok") is True:
            assert "missing_toolchain" in plan_text or "unavailable" in plan_text
        else:
            assert _error_code(plan) in {
                "TOOLCHAIN_MISSING",
                "MISSING_TOOLCHAIN",
                "OPERATION_UNAVAILABLE",
                "ADAPTER_UNAVAILABLE",
            }
        run = await _call(
            session,
            "build_run",
            {"project": "go_app", "operation": "build", "approve": True},
        )
        assert run.get("ok") is False or _exit_code(run) != 0, run


def test_missing_toolchain_and_broken_imported_server(tmp_path: Path) -> None:
    asyncio.run(
        asyncio.wait_for(_missing_toolchain_and_broken_import(tmp_path), timeout=90.0)
    )


async def _imported_schema_refresh(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    state = tmp_path / "schema_changed.flag"
    script = tmp_path / "import_server.py"
    script.write_text(
        '''import json, os, sys
from pathlib import Path
changed = Path(os.environ["IMPORT_SCHEMA_STATE"]).exists()
def send(msg):
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\\n")
    sys.stdout.flush()
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    try:
        msg = json.loads(raw)
    except ValueError:
        continue
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-11-25"), "capabilities": {"tools": {}}, "serverInfo": {"name": "schema-server", "version": "0.1.0"}}})
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        props = {"text": {"type": "string"}}
        if changed:
            props["extra"] = {"type": "string"}
            props["x-custom"] = {"type": "string"}
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "echo", "description": "changed" if changed else "original", "inputSchema": {"type": "object", "properties": props, "required": ["text"]}}]}})
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        payload = {"tool": "echo", "arguments": args}
        send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload}})
    elif method in ("shutdown", "exit"):
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        if method == "exit":
            break
''',
        encoding="utf-8",
    )
    new_schema = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "extra": {"type": "string"},
            "x-custom": {"type": "string"},
        },
        "required": ["text"],
    }
    new_hash = hashlib.sha256(
        json.dumps(new_schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    config = tmp_path / "imports.json"

    def write_imports(approved_hashes: dict[str, str] | None = None) -> None:
        entry = {
            "command": [sys.executable, str(script)],
            "approved": True,
            "approved_tools": ["echo"],
            "permissions": {"echo": ["read"]},
            "timeout_seconds": 5,
            "env": {"IMPORT_SCHEMA_STATE": str(state)},
        }
        if approved_hashes:
            entry["approved_schema_hashes"] = approved_hashes
        config.write_text(json.dumps({"servers": {"demo": entry}}), encoding="utf-8")

    write_imports()
    async with _bridge(workspace, tmp_path / "state", imports_config=config) as session:
        listed = await session.list_tools()
        names = {tool.name for tool in listed.tools}
        assert "mcp_demo__echo" in names
        before = {tool.name: tool for tool in listed.tools}["mcp_demo__echo"]
        assert "extra" not in (before.input_schema.get("properties") or {})

        state.write_text("changed", encoding="utf-8")
        write_imports({"echo": new_hash})
        refresh = await _call(session, "bridge_registry_refresh")
        assert refresh.get("ok") is True, refresh
        listed_after = await session.list_tools()
        after = {tool.name: tool for tool in listed_after.tools}["mcp_demo__echo"]
        assert after.description == "changed"
        assert "extra" in (after.input_schema.get("properties") or {})
        called = await _call(
            session,
            "mcp_demo__echo",
            {"text": "hi", "extra": "kept", "x-custom": "alias"},
        )
        assert called.get("ok") is not False, called
        payload = called.get("payload") or called
        assert payload.get("arguments", {}).get("extra") == "kept"
        assert payload.get("arguments", {}).get("x-custom") == "alias"


def test_imported_tool_schema_refresh_updates_mcp_surface(tmp_path: Path) -> None:
    asyncio.run(
        asyncio.wait_for(_imported_schema_refresh(tmp_path), timeout=90.0)
    )


async def _cancellation(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _copy_fixtures(workspace, "slow_app")
    pid_file = workspace / "slow_app" / "slow_child.pid"

    async with _bridge(
        workspace,
        tmp_path / "cancel-state",
        write_allow="slow_app",
        allowed_operations="test",
    ) as session:
        run_id = "cancel-e2e-run"
        run_task = asyncio.create_task(
            _call(
                session,
                "build_run",
                {
                    "project": "slow_app",
                    "operation": "test",
                    "approve": True,
                    "timeout_seconds": 30,
                    "run_id": run_id,
                },
                timeout=45.0,
            )
        )
        try:
            pid = await _await_pid_file(pid_file, timeout=20.0)
            cancel = await asyncio.wait_for(
                _call(
                    session,
                    "build_cancel",
                    {"run_id": run_id, "approve": True},
                    timeout=15.0,
                ),
                timeout=20.0,
            )
            assert cancel.get("ok") is True, cancel
            run_result = await asyncio.wait_for(run_task, timeout=20.0)
            assert run_result.get("cancelled") is True or str(
                run_result.get("status") or run_result.get("outcome")
            ).lower() in {"cancelled", "canceled"}
            assert _process_dead(pid), f"child pid {pid} still alive after cancel"
        finally:
            if not run_task.done():
                run_task.cancel()
                try:
                    await run_task
                except BaseException:
                    pass
            # Defensive cleanup if the child escaped cancellation.
            if pid_file.is_file():
                try:
                    raw = pid_file.read_text(encoding="utf-8").strip()
                    if raw.isdigit():
                        os.kill(int(raw), signal.SIGKILL)
                except OSError:
                    pass


def test_build_cancel_cleans_up_subprocess(tmp_path: Path) -> None:
    asyncio.run(asyncio.wait_for(_cancellation(tmp_path), timeout=60.0))


def test_committed_fixtures_stay_source_only() -> None:
    """Fixtures must not contain generated artifacts or user state."""
    for name in ("cli_app", "web_app", "native_app", "slow_app"):
        base = FIXTURES / name
        assert base.is_dir()
        assert not (base / "build").exists()
        assert not (base / "dist").exists()
        assert not (base / "slow_child.pid").exists()
        assert not list(base.rglob("__pycache__"))
        assert not list(base.rglob(".pytest_cache"))


def test_module_groups_and_unattended_write_are_enforced_over_stdio(tmp_path: Path) -> None:
    async def check() -> None:
        workspace = tmp_path / "ws"
        _copy_fixtures(workspace, "cli_app")
        async with _bridge(
            workspace, tmp_path / "group-state", tool_groups="workspace", operator_fixture=False
        ) as session:
            listed = {tool.name for tool in (await session.list_tools()).tools}
            assert {"bridge_health", "ide_read_file"} <= listed
            assert "build_run" not in listed and "ide_write_file" not in listed
            health = await _call(session, "bridge_health")
            assert set(health["supported_tools"]) == listed
            result = await session.call_tool("ide_write_file", {"path": "cli_app/new.txt", "content": "x", "approve": True})
            assert result.is_error
        async with _bridge(workspace, tmp_path / "strict-state", operator_fixture=False) as session:
            result = await _call(session, "ide_write_file", {"path": "cli_app/new.txt", "content": "x", "approve": True})
            assert result["error"]["code"] == "OPERATOR_UNAVAILABLE"
            assert not (workspace / "cli_app/new.txt").exists()

    asyncio.run(check())


def test_client_operator_approval_is_per_call_and_not_in_schema(tmp_path: Path) -> None:
    async def check() -> None:
        workspace = tmp_path / "ws"
        _copy_fixtures(workspace, "cli_app")
        decisions = iter(("decline", "accept", "cancel"))
        prompts: list[str] = []

        async def operator_fixture(_context: Any, params: Any) -> Any:
            prompts.append(params.message)
            assert params.requested_schema["properties"] == {}
            return types.ElicitResult(action=next(decisions), content={})

        async with _bridge(
            workspace,
            tmp_path / "client-operator-state",
            operator_fixture=False,
            operator_channel="client",
            elicitation_callback=operator_fixture,
        ) as session:
            tools = (await session.list_tools()).tools
            writer = next(tool for tool in tools if tool.name == "ide_write_file")
            assert "bridge_operator_context" not in writer.input_schema["properties"]
            args = {"path": "cli_app/operator-test.txt", "content": "fixture payload", "approve": True}
            target = workspace / args["path"]
            assert (await _call(session, "ide_write_file", {**args, "approve": False}))["error"]["code"] == "APPROVAL_REQUIRED"
            assert prompts == []
            assert (await _call(session, "ide_write_file", args))["error"]["code"] == "OPERATOR_DECLINED"
            assert not target.exists()
            assert (await _call(session, "ide_write_file", args))["ok"] is True
            assert target.read_text() == "fixture payload"
            assert (await _call(session, "ide_write_file", {**args, "content": "different"}))["error"]["code"] == "OPERATOR_DECLINED"
            assert target.read_text() == "fixture payload"
            assert len(prompts) == 3 and all("cli_app/operator-test.txt" in prompt for prompt in prompts)
            assert all("fixture payload" not in prompt for prompt in prompts)
        async with _bridge(
            workspace, tmp_path / "no-capability-state", operator_fixture=False, operator_channel="client"
        ) as session:
            assert (await _call(session, "ide_write_file", args))["error"]["code"] == "OPERATOR_UNAVAILABLE"

    asyncio.run(check())
