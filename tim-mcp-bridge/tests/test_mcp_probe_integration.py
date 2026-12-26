"""Real initialize -> tools/list -> bridge_capabilities integration test.

Runs the real stdio MCP server with disposable workspace and state directories
so the checkout's own data/ audit ledger is never touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_SRC = REPO_ROOT / "tim-mcp-bridge" / "src"

EXPECTED_NATIVE_TOOLS = frozenset(
    {
        # Existing 17 native tools.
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
        # Code navigation and editing.
        "ide_search_text",
        "ide_symbols",
        "ide_diagnostics",
        "ide_patch_preview",
        "ide_patch_apply",
        "ide_patch_undo",
        # Tool registry and operator-approved MCP imports.
        "bridge_registry_list",
        "bridge_registry_inspect",
        "bridge_import_discover",
        "bridge_registry_refresh",
        # Build runner and adapter catalog.
        "build_plan",
        "build_run",
        "build_cancel",
        "build_preview_start",
        "build_preview_stop",
        "build_adapters",
        # Code intelligence.
        "ide_index",
        "ide_retrieve",
        "ide_definitions",
        "ide_references",
        "ide_implementations",
        "ide_dependencies",
        # Lifecycle, toolchains, scaffolds and dependency preparation.
        "ide_toolchains",
        "ide_list_scaffolds",
        "ide_scaffold_plan",
        "ide_scaffold_apply",
        "ide_dependency_plan",
        "ide_prepare_dependencies",
        # Durable async jobs.
        "job_start",
        "job_status",
        "job_list",
        "job_output",
        "job_cancel",
        "job_reconcile",
        # Artifacts, previews and native launches.
        "artifact_index",
        "artifact_list",
        "artifact_inspect",
        "artifact_retrieve",
        "artifact_preview_start",
        "artifact_preview_stop",
        "artifact_preview_list",
        "native_launch",
        "native_inspect",
        "native_list",
        "native_stop",
        # Client compatibility catalog.
        "bridge_profiles",
        "bridge_tool_groups",
    }
)


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    if not root.exists():
        return {}
    snapshot: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        snapshot[path.relative_to(root).as_posix()] = (path.stat().st_size, digest)
    return snapshot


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


def _payload(result: Any) -> dict[str, Any] | None:
    structured = _field(result, "structured_content", "structuredContent")
    if isinstance(structured, dict):
        nested = structured.get("result", structured)
        return nested if isinstance(nested, dict) else structured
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
    return None


async def _scenario(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    before = {
        "root_data": _snapshot(REPO_ROOT / "data"),
        "bridge_data": _snapshot(REPO_ROOT / "tim-mcp-bridge" / "data"),
    }
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "PYTHONPATH": str(BRIDGE_SRC),
        "PYTHONUNBUFFERED": "1",
        "BRIDGE_WORKSPACE": str(workspace),
        "BRIDGE_DATA_DIR": str(state),
        "BRIDGE_READ_ONLY": "true",
        "BRIDGE_KILL_SWITCH": "false",
        "BRIDGE_IDE_URL": "http://127.0.0.1:9",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bridge.server"],
        cwd=str(workspace),
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await asyncio.wait_for(session.initialize(), timeout=15.0)
            server_info = _field(init, "server_info", "serverInfo") or {}
            assert _field(server_info, "name") == "tim-mcp-bridge"
            assert _field(init, "protocol_version", "protocolVersion")

            listing = await asyncio.wait_for(session.list_tools(), timeout=15.0)
            names = {tool.name for tool in listing.tools}
            assert names == EXPECTED_NATIVE_TOOLS, (
                f"missing={sorted(EXPECTED_NATIVE_TOOLS - names)} "
                f"unexpected={sorted(names - EXPECTED_NATIVE_TOOLS)}"
            )

            result = await asyncio.wait_for(
                session.call_tool("bridge_capabilities", {}), timeout=15.0
            )
            assert not bool(_field(result, "is_error", "isError"))
            payload = _payload(result)
            assert payload is not None
            assert payload["mode"] == "LIVE"
            assert payload["transport"] == "stdio"
            assert payload["read_only_mode"] is True
            assert payload["kill_switch"] is False
            assert EXPECTED_NATIVE_TOOLS.issubset(set(payload["supported_tools"]))
            assert payload["workspace_root"] == str(workspace)

    # The server was pointed at disposable state only.
    assert state.is_dir()
    after = {
        "root_data": _snapshot(REPO_ROOT / "data"),
        "bridge_data": _snapshot(REPO_ROOT / "tim-mcp-bridge" / "data"),
    }
    assert after == before


def test_real_stdio_initialize_list_and_capabilities_with_disposable_state(tmp_path: Path) -> None:
    asyncio.run(asyncio.wait_for(_scenario(tmp_path), timeout=45.0))
