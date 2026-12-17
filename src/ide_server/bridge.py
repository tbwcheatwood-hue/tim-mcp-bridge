"""Real local MCP stdio bridge using the official Python MCP client."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .actions import (
    READ_ONLY_MODULAR_TOOLS,
    TOOL_TIERS,
    WRITE_MODULAR_TOOLS,
    authorize_tool_call,
)
from .config import Settings
from .errors import IdeError, PolicyError, ValidationError
from .security import redact_text

READ_ONLY_TOOLS = frozenset(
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
    }
    | set(READ_ONLY_MODULAR_TOOLS)
)
# Write/execute tools are reachable here too, but the bridge itself enforces
# read-only mode and an explicit approve=true argument before touching anything.
WRITE_TOOLS = frozenset(
    {"ide_write_file", "ide_run_task", "ide_start_server", "ide_stop_server"}
    | set(WRITE_MODULAR_TOOLS)
)
ALLOWED_TOOLS = READ_ONLY_TOOLS | WRITE_TOOLS
CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TZ",
    "USER",
    "LOGNAME",
    "SYSTEMROOT",
    "LD_LIBRARY_PATH",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)


def _iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _extract_payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(result, "content", None) or []
    texts: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            texts.append(text)
    if texts:
        joined = "\n".join(texts).strip()
        try:
            parsed = json.loads(joined)
            if isinstance(parsed, dict):
                return parsed
            return {"result": parsed}
        except json.JSONDecodeError:
            return {"text": joined[:8000]}
    return {"result": str(result)[:2000]}


class MCPBridge:
    """Spawns the real ``bridge.server`` per call; never fabricates results."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.python = settings.bridge_python
        self.cwd = settings.bridge_cwd
        self.module = settings.bridge_module

    def availability(self) -> dict[str, Any]:
        python = self.python
        cwd = self.cwd
        module_path = cwd / "src" / "bridge" / "server.py"
        python_ok = bool(python and python.is_file() and os.access(python, os.X_OK))
        cwd_ok = bool(cwd and cwd.is_dir())
        module_ok = module_path.is_file()
        reason = None
        if not python_ok:
            reason = "bridge_python_missing"
        elif not cwd_ok:
            reason = "bridge_cwd_missing"
        elif not module_ok:
            reason = "bridge_module_missing"
        return {
            "available": python_ok and cwd_ok and module_ok,
            "transport": "stdio",
            "python": str(python) if python else None,
            "cwd": str(cwd) if cwd else None,
            "module": self.module,
            "module_path": str(module_path),
            "reason": reason,
        }

    def _child_env(self, *, read_only: bool, kill_switch: bool) -> dict[str, str]:
        env = {key: os.environ[key] for key in CHILD_ENV_KEYS if key in os.environ}
        existing_path = env.get("PYTHONPATH", "")
        src = str(self.cwd / "src")
        env["PYTHONPATH"] = f"{src}{os.pathsep}{existing_path}" if existing_path else src
        env["PYTHONUNBUFFERED"] = "1"
        env["BRIDGE_MODE"] = "live"
        env["BRIDGE_READ_ONLY"] = "true" if read_only else "false"
        env["BRIDGE_KILL_SWITCH"] = "true" if kill_switch else "false"
        env["BRIDGE_MEMORY_DB"] = str(self.cwd / "data" / "memory.db")
        env["BRIDGE_AUDIT_LOG"] = str(self.cwd / "data" / "audit.jsonl")
        for key in (
            "BRIDGE_PROJECT_CONFIG",
            "BRIDGE_WORKSPACE",
            "BRIDGE_WRITE_ALLOW",
            "BRIDGE_DATA_DIR",
        ):
            value = os.environ.get(key)
            if value:
                env[key] = value
        return env

    async def call(
        self,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        read_only: bool,
        kill_switch: bool,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if tool not in ALLOWED_TOOLS:
            raise ValidationError(
                f"tool {tool!r} is not in the bridge allowlist", "TOOL_NOT_ALLOWED"
            )
        try:
            authorize_tool_call(
                tool=tool,
                read_only=read_only,
                kill_switch=kill_switch,
                arguments=arguments,
            )
        except PolicyError as exc:
            if exc.code == "READ_ONLY" and tool in WRITE_TOOLS:
                tier = TOOL_TIERS.get(tool, "write")
                raise PolicyError(
                    f"Read-Only Mode is on; {tier} tool {tool!r} is blocked",
                    "READ_ONLY",
                    423,
                ) from exc
            raise
        status = self.availability()
        if not status["available"]:
            raise IdeError(
                503,
                "MCP_UNAVAILABLE",
                f"local MCP bridge unavailable ({status['reason']}); no results were fabricated",
            )

        params = StdioServerParameters(
            command=str(self.python),
            args=["-m", self.module],
            env=self._child_env(read_only=read_only, kill_switch=kill_switch),
            cwd=str(self.cwd),
        )
        budget = float(timeout or self.settings.mcp_timeout_seconds)
        started = time.perf_counter()
        try:
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await asyncio.wait_for(session.initialize(), timeout=budget)
                    result = await asyncio.wait_for(
                        session.call_tool(tool, arguments or {}), timeout=budget
                    )
        except TimeoutError as exc:
            raise IdeError(504, "MCP_TIMEOUT", f"MCP call exceeded {budget:.1f}s") from exc
        except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
            raise
        except BaseException as exc:  # noqa: BLE001 - stdio may raise exception groups
            message = redact_text(str(exc))[:400] or exc.__class__.__name__
            raise IdeError(502, "MCP_FAILURE", f"local MCP bridge call failed: {message}") from exc

        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        payload = _extract_payload(result)
        return {
            "mode": "LIVE",
            "simulated": False,
            "transport": "stdio",
            "tool": tool,
            "arguments": arguments or {},
            "latency_ms": latency_ms,
            "observed_at": _iso(),
            "tool_error": bool(getattr(result, "is_error", False)),
            "result": payload,
            "untrusted_data": True,
        }
