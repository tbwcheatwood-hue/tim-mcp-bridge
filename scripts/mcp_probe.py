#!/usr/bin/env python3
"""Speak real MCP to the bridge over stdio and report what actually happened.

This is the integration check that a config file cannot give you: it spawns the
bridge the way a client does, runs the JSON-RPC handshake, lists tools and calls
a few read-only ones. Nothing is mocked; every value below came off the wire.

    scripts/mcp_probe.py                    # spawn scripts/run_bridge.sh
    scripts/mcp_probe.py --call ide_status  # also call named tools

Exit codes: 0 handshake + calls succeeded, 1 a step failed, 2 could not start.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "tim-mcp-bridge"
SDK = BRIDGE / ".venv"
VENV_PYTHON = SDK / "bin" / "python"

DEFAULT_CALLS = ("bridge_health", "bridge_capabilities", "ide_status", "ide_list_projects")


def _ensure_sdk() -> None:
    """Re-exec under the bridge venv when started with a Python lacking `mcp`.

    Lets `./scripts/mcp_probe.py` work from any shell, which is how START_HERE
    tells people to run it. Testing for the import is the only reliable check:
    `.venv/bin/python` is a symlink to the system interpreter, so comparing
    resolved executable paths would wrongly conclude we are already inside the
    venv.
    """
    try:
        import mcp  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get("MCP_PROBE_REEXEC") == "1":
        return  # already tried; let main() report the real ImportError
    if not (VENV_PYTHON.is_file() and os.access(VENV_PYTHON, os.X_OK)):
        return
    env = dict(os.environ, MCP_PROBE_REEXEC="1")
    os.execve(
        str(VENV_PYTHON),
        [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]],
        env,
    )


def _fail(message: str) -> int:
    print(f"[FAIL] {message}")
    return 1


def _ok(message: str) -> None:
    print(f"[ OK ] {message}")


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Real MCP stdio probe for tim-mcp-bridge")
    parser.add_argument("--call", action="append", default=[], help="tool name to invoke")
    parser.add_argument("--server", default=str(ROOT / "scripts" / "run_bridge.sh"))
    args = parser.parse_args(argv)
    wanted = tuple(args.call) or DEFAULT_CALLS

    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError as exc:
        print(f"[FAIL] MCP SDK not importable from {SDK}: {exc}")
        return 2

    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "BRIDGE_WORKSPACE": os.environ.get("BRIDGE_WORKSPACE", str(ROOT)),
        "BRIDGE_READ_ONLY": os.environ.get("BRIDGE_READ_ONLY", "true"),
        "BRIDGE_WRITE_ALLOW": os.environ.get("BRIDGE_WRITE_ALLOW", "mcp-integration-test"),
    }
    params = StdioServerParameters(command=args.server, args=[], env=env)
    print(f"== MCP probe: {args.server}")

    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                # SDK 1.x uses camelCase fields, 2.x uses snake_case; accept both.
                server = _field(init, "server_info", "serverInfo")
                protocol = _field(init, "protocol_version", "protocolVersion")
                _ok(f"initialize: {server.name} {server.version}, protocol {protocol}")
                caps = init.capabilities
                _ok(
                    "capabilities: "
                    + ", ".join(
                        name
                        for name in ("tools", "resources", "prompts", "logging")
                        if getattr(caps, name, None) is not None
                    )
                )

                listing = await session.list_tools()
                names = [tool.name for tool in listing.tools]
                _ok(f"tools/list: {len(names)} tools")
                for tool in listing.tools:
                    schema = _field(tool, "input_schema", "inputSchema") or {}
                    props = sorted((schema.get("properties") or {}).keys())
                    flag = "write" if tool.name in {
                        "ide_write_file",
                        "ide_run_task",
                        "ide_start_server",
                        "ide_stop_server",
                    } else "read"
                    print(f"         {tool.name:<22} [{flag}] args={props or '-'}")

                failures = 0
                for name in wanted:
                    if name not in names:
                        failures += 1
                        print(f"[FAIL] {name}: not registered")
                        continue
                    try:
                        result = await session.call_tool(name, {})
                    except Exception as exc:  # noqa: BLE001 - reported, not hidden
                        failures += 1
                        print(f"[FAIL] {name}: call raised {exc.__class__.__name__}: {exc}")
                        continue
                    payload = _payload(result)
                    if payload is None:
                        failures += 1
                        print(f"[FAIL] {name}: no JSON body in result")
                        continue
                    if payload.get("ok") is False:
                        failures += 1
                        err = payload.get("error", {})
                        print(f"[FAIL] {name}: {err.get('code')} {err.get('message')}")
                        continue
                    _ok(f"{name}: live={payload.get('mode')} simulated={payload.get('simulated')}")
                    print(f"         {_summarize(name, payload)}")

                if failures:
                    print(f"RESULT: {failures} step(s) failed")
                    return 1
                print("RESULT: handshake, discovery and every call succeeded")
                return 0
    except Exception as exc:  # noqa: BLE001 - reported, not hidden
        print(f"[FAIL] could not start/complete MCP session: {exc.__class__.__name__}: {exc}")
        return 2


def _field(obj, *names):
    """First present attribute, so the probe works on MCP SDK 1.x and 2.x."""
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _payload(result):
    structured = _field(result, "structured_content", "structuredContent")
    if isinstance(structured, dict):
        return structured.get("result", structured)
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _summarize(name: str, payload: dict) -> str:
    if name == "bridge_health":
        ide = payload.get("ide", {})
        policy = payload.get("policy", {})
        return (
            f"ide_reachable={ide.get('reachable')} read_only={policy.get('read_only')} "
            f"workspace={payload.get('workspace_root')}"
        )
    if name == "bridge_capabilities":
        return (
            f"tools={len(payload.get('supported_tools', []))} "
            f"read_only={payload.get('read_only_mode')} kill_switch={payload.get('kill_switch')}"
        )
    if name == "ide_status":
        return (
            f"url={payload.get('url')} reachable={payload.get('reachable')} "
            f"version={payload.get('version')} mode={payload.get('mode')}"
        )
    if name == "ide_list_projects":
        return f"count={payload.get('count')} workspace={payload.get('workspace')}"
    if name == "ide_read_file":
        return f"path={payload.get('path')} bytes={payload.get('bytes')} sha256={str(payload.get('sha256'))[:12]}"
    if name == "ide_git_status":
        return f"project={payload.get('project')} branch={payload.get('branch')} changed={payload.get('changed')}"
    if name == "ide_list_tasks":
        return f"project={payload.get('project')} count={payload.get('count')}"
    return json.dumps(payload)[:200]


if __name__ == "__main__":
    _ensure_sdk()
    sys.exit(asyncio.run(main(sys.argv[1:])))
