#!/usr/bin/env python3
"""Speak real MCP to the bridge over stdio and report what actually happened.

This is the integration check that a config file cannot give you: it spawns the
bridge the way a client does, runs the JSON-RPC handshake, lists tools and calls
a few read-only ones. Nothing is mocked; every value below came off the wire.

    scripts/mcp_probe.py                    # spawn scripts/run_bridge.sh
    scripts/mcp_probe.py --call ide_status  # also call named tools

Every stage has its own deadline (startup, initialize, tools/list and each tool
call). On a timeout the child process group is terminated and reaped before the
probe reports the stage that failed.

Exit codes: 0 handshake + calls succeeded, 1 a step failed, 2 could not start.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "tim-mcp-bridge"
SDK = BRIDGE / ".venv"
VENV_PYTHON = SDK / "bin" / "python"

DEFAULT_CALLS = ("bridge_health", "bridge_capabilities", "ide_status", "ide_list_projects")
WRITE_TOOLS = frozenset(
    {
        "ide_write_file",
        "ide_run_task",
        "ide_start_server",
        "ide_stop_server",
        "ide_patch_apply",
        "ide_patch_undo",
        "build_run",
        "build_cancel",
        "build_preview_start",
        "build_preview_stop",
        "ide_scaffold_apply",
        "ide_prepare_dependencies",
        "job_start",
        "job_cancel",
        "artifact_preview_start",
        "artifact_preview_stop",
        "native_launch",
        "native_stop",
    }
)
DEFAULT_STARTUP_TIMEOUT = 10.0
DEFAULT_INIT_TIMEOUT = 20.0
DEFAULT_LIST_TIMEOUT = 20.0
DEFAULT_CALL_TIMEOUT = 30.0
FALLBACK_PROTOCOL_VERSION = "2025-11-25"
MAX_STDERR_TAIL = 2000
JSONRPC_LINE_LIMIT = 8 * 1024 * 1024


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


def _ok(message: str) -> None:
    print(f"[ OK ] {message}", flush=True)


def _fail(message: str) -> None:
    print(f"[FAIL] {message}", flush=True)


class RPCError(Exception):
    """The bridge answered a JSON-RPC request with an error object."""

    def __init__(self, code: Any, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class EOFError_(Exception):
    """The bridge process closed stdout before answering."""


class ProbeError(Exception):
    """A stage-specific probe failure with its own exit code."""

    def __init__(
        self,
        stage: str,
        message: str,
        exit_code: int = 1,
        *,
        kind: str = "failure",
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.exit_code = exit_code
        self.kind = kind


class MCPStdioClient:
    """Minimal newline-delimited JSON-RPC client with hard stage deadlines."""

    def __init__(self, server: str, env: dict[str, str]) -> None:
        self.server = server
        self.env = env
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = ""
        self._eof_error: str | None = None

    async def start(self, timeout: float) -> None:
        server_path = Path(self.server)
        if not server_path.exists():
            raise ProbeError("startup", f"server not found: {self.server}", 2, kind="startup")
        if not os.access(server_path, os.X_OK):
            raise ProbeError(
                "startup", f"server is not executable: {self.server}", 2, kind="startup"
            )
        try:
            self.proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    str(server_path),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=self.env,
                    start_new_session=True,
                    limit=JSONRPC_LINE_LIMIT,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ProbeError(
                "startup",
                f"timed out after {timeout:g}s spawning {self.server}",
                2,
                kind="timeout",
            ) from exc
        except OSError as exc:
            raise ProbeError(
                "startup",
                f"could not spawn {self.server}: {exc.__class__.__name__}: {exc}",
                2,
                kind="startup",
            ) from exc
        self._stdout_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                self._stderr_tail = (self._stderr_tail + text)[-MAX_STDERR_TAIL:]
        except (OSError, ValueError, asyncio.CancelledError):
            pass

    async def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        exit_code: int | None = None
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                message_id = message.get("id")
                if "method" in message:
                    # Server-initiated notifications/requests are not needed by
                    # the probe; do not let them look like call responses.
                    continue
                if message_id in self._pending and (
                    "result" in message or "error" in message
                ):
                    future = self._pending.pop(message_id)
                    if future.done():
                        continue
                    if "error" in message:
                        error = message.get("error") or {}
                        if isinstance(error, dict):
                            future.set_exception(
                                RPCError(error.get("code"), str(error.get("message") or "error"))
                            )
                        else:
                            future.set_exception(RPCError(None, str(error)))
                    else:
                        future.set_result(message.get("result"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a transport error
            self._eof_error = f"stdout reader failed: {exc.__class__.__name__}: {exc}"
        finally:
            if self._eof_error is None:
                try:
                    exit_code = await asyncio.wait_for(proc.wait(), timeout=1.0)
                except (asyncio.TimeoutError, ProcessLookupError):
                    exit_code = proc.returncode
                detail = f"bridge process closed stdout (exit {exit_code})"
                tail = self._stderr_tail.strip()
                if tail:
                    detail += f": {tail[-500:]}"
                self._eof_error = detail
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(EOFError_(self._eof_error))
            self._pending.clear()

    def _raise_eof(self, stage: str, early_exit_stage: str | None) -> ProbeError:
        chosen_stage = early_exit_stage or stage
        detail = self._eof_error or "bridge process closed stdout"
        exit_code = 2 if chosen_stage == "startup" else 1
        kind = "startup" if chosen_stage == "startup" else "transport"
        return ProbeError(chosen_stage, detail, exit_code, kind=kind)

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        stage: str,
        timeout: float,
        early_exit_stage: str | None = None,
    ) -> Any:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise ProbeError("startup", "bridge process is not running", 2, kind="startup")
        if self._eof_error is not None:
            raise self._raise_eof(stage, early_exit_stage)
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            proc.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))
            await asyncio.wait_for(proc.stdin.drain(), timeout=min(timeout, 5.0))
        except asyncio.TimeoutError as exc:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            raise ProbeError(
                stage,
                f"timed out after {timeout:g}s sending {method}",
                exit_code=2 if (early_exit_stage or stage) == "startup" else 1,
                kind="timeout",
            ) from exc
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            raise self._raise_eof(stage, early_exit_stage) from None
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            raise ProbeError(
                stage,
                f"timed out after {timeout:g}s waiting for {method} response",
                exit_code=1,
                kind="timeout",
            ) from exc
        except RPCError as exc:
            raise ProbeError(
                stage,
                f"{method} returned JSON-RPC error {exc.code}: {exc.message}",
                exit_code=1,
                kind="rpc",
            ) from exc
        except EOFError_ as exc:
            raise self._raise_eof(stage, early_exit_stage) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure is reported
            raise ProbeError(
                stage,
                f"{method} failed: {exc.__class__.__name__}: {exc}",
                exit_code=1,
                kind="transport",
            ) from exc

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            return
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            message["params"] = params
        try:
            proc.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))
            await asyncio.wait_for(proc.stdin.drain(), timeout=2.0)
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _signal_group(self, proc: asyncio.subprocess.Process, sig: int) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass

    async def close(self) -> None:
        proc = self.proc
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
                    try:
                        await asyncio.wait_for(proc.stdin.wait_closed(), timeout=0.2)
                    except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, OSError):
                        pass
            except (OSError, ValueError):
                pass
            if proc.returncode is None:
                self._signal_group(proc, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    self._signal_group(proc, signal.SIGKILL)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass
            else:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
        tasks = [task for task in (self._stdout_task, self._stderr_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._stdout_task = None
        self._stderr_task = None
        self._pending.clear()
        self.proc = None


def _field(obj: Any, *names: str) -> Any:
    """First present attribute or dict key, so both SDK generations work."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _capabilities_names(capabilities: Any) -> list[str]:
    names: list[str] = []
    for name in ("tools", "resources", "prompts", "logging"):
        if isinstance(capabilities, dict):
            present = capabilities.get(name) is not None
        else:
            present = getattr(capabilities, name, None) is not None
        if present:
            names.append(name)
    return names


def _payload(result: Any) -> dict[str, Any] | None:
    structured = _field(result, "structured_content", "structuredContent")
    if isinstance(structured, dict):
        nested = structured.get("result", structured)
        return nested if isinstance(nested, dict) else structured
    content = _field(result, "content") or []
    for block in content:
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


def _summarize(name: str, payload: dict[str, Any]) -> str:
    if name == "bridge_health":
        ide = payload.get("ide", {}) if isinstance(payload.get("ide"), dict) else {}
        policy = payload.get("policy", {}) if isinstance(payload.get("policy"), dict) else {}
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


def _positive_timeout(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Real MCP stdio probe for tim-mcp-bridge")
    parser.add_argument("--call", action="append", default=[], help="tool name to invoke")
    parser.add_argument("--server", default=str(ROOT / "scripts" / "run_bridge.sh"))
    parser.add_argument(
        "--timeout",
        type=_positive_timeout,
        default=None,
        help="override all stage deadlines (seconds)",
    )
    parser.add_argument(
        "--startup-timeout",
        type=_positive_timeout,
        default=DEFAULT_STARTUP_TIMEOUT,
        help="deadline for spawning the bridge process (seconds)",
    )
    parser.add_argument(
        "--init-timeout",
        type=_positive_timeout,
        default=DEFAULT_INIT_TIMEOUT,
        help="deadline for initialize (seconds)",
    )
    parser.add_argument(
        "--list-timeout",
        type=_positive_timeout,
        default=DEFAULT_LIST_TIMEOUT,
        help="deadline for tools/list (seconds)",
    )
    parser.add_argument(
        "--call-timeout",
        type=_positive_timeout,
        default=DEFAULT_CALL_TIMEOUT,
        help="deadline for each tools/call (seconds)",
    )
    return parser


def _probe_env() -> dict[str, str]:
    default_workspace = Path("/home/livingroom/JAWBS")
    workspace = str(default_workspace) if default_workspace.is_dir() else str(ROOT)
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "BRIDGE_WORKSPACE": os.environ.get("BRIDGE_WORKSPACE", workspace),
        "BRIDGE_READ_ONLY": os.environ.get("BRIDGE_READ_ONLY", "true"),
        "BRIDGE_WRITE_ALLOW": os.environ.get("BRIDGE_WRITE_ALLOW", "mcp-integration-test"),
    }
    for key in ("BRIDGE_DATA_DIR", "BRIDGE_KILL_SWITCH", "BRIDGE_IDE_URL"):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


async def main(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    wanted = tuple(args.call) or DEFAULT_CALLS
    startup_timeout = args.timeout or args.startup_timeout
    init_timeout = args.timeout or args.init_timeout
    list_timeout = args.timeout or args.list_timeout
    call_timeout = args.timeout or args.call_timeout

    try:
        from mcp.types import LATEST_PROTOCOL_VERSION
    except Exception:  # noqa: BLE001 - fallback keeps the raw client usable
        protocol_version = FALLBACK_PROTOCOL_VERSION
    else:
        protocol_version = LATEST_PROTOCOL_VERSION

    env = _probe_env()
    client = MCPStdioClient(args.server, env)
    print(f"== MCP probe: {args.server}", flush=True)
    try:
        await client.start(startup_timeout)
        init = await client.request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "tim-mcp-probe", "version": "1.0.0"},
            },
            stage="initialize",
            timeout=init_timeout,
            early_exit_stage="startup",
        )
        if not isinstance(init, dict):
            raise ProbeError(
                "initialize", "bridge returned a non-object initialize result", 1, kind="rpc"
            )
        server_info = _field(init, "serverInfo", "server_info") or {}
        if not isinstance(server_info, dict):
            server_info = {}
        server_name = server_info.get("name", "unknown")
        server_version = server_info.get("version", "unknown")
        accepted_protocol = _field(init, "protocolVersion", "protocol_version") or protocol_version
        _ok(
            f"initialize: {server_name} {server_version}, protocol {accepted_protocol}"
        )
        capabilities = _field(init, "capabilities") or {}
        _ok("capabilities: " + ", ".join(_capabilities_names(capabilities)))
        await client.notify("notifications/initialized")

        listing = await client.request(
            "tools/list", {}, stage="tools/list", timeout=list_timeout
        )
        raw_tools = _field(listing, "tools") if isinstance(listing, dict) else None
        if not isinstance(raw_tools, list):
            raise ProbeError(
                "tools/list", "bridge returned a non-list tools result", 1, kind="rpc"
            )
        names: list[str] = []
        for tool in raw_tools:
            name = _field(tool, "name")
            if isinstance(name, str):
                names.append(name)
        _ok(f"tools/list: {len(names)} tools")
        for tool in raw_tools:
            name = _field(tool, "name")
            if not isinstance(name, str):
                continue
            schema = _field(tool, "inputSchema", "input_schema") or {}
            properties = schema.get("properties") if isinstance(schema, dict) else None
            props = sorted(properties.keys()) if isinstance(properties, dict) else []
            flag = "write" if name in WRITE_TOOLS else "read"
            print(f"         {name:<22} [{flag}] args={props or '-'}", flush=True)

        failures = 0
        for name in wanted:
            if name not in names:
                failures += 1
                _fail(f"tools/call {name}: not registered")
                continue
            try:
                result = await client.request(
                    "tools/call",
                    {"name": name, "arguments": {}},
                    stage=f"tools/call {name}",
                    timeout=call_timeout,
                )
            except ProbeError as exc:
                if exc.kind in {"timeout", "transport"}:
                    raise
                failures += 1
                _fail(f"tools/call {name}: {exc.message}")
                continue
            payload = _payload(result)
            if payload is None:
                failures += 1
                _fail(f"tools/call {name}: no JSON body in result")
                continue
            if payload.get("ok") is False:
                failures += 1
                err = payload.get("error", {})
                if isinstance(err, dict):
                    _fail(f"tools/call {name}: {err.get('code')} {err.get('message')}")
                else:
                    _fail(f"tools/call {name}: {err}")
                continue
            _ok(f"{name}: live={payload.get('mode')} simulated={payload.get('simulated')}")
            print(f"         {_summarize(name, payload)}", flush=True)

        if failures:
            print(f"RESULT: {failures} step(s) failed", flush=True)
            return 1
        print("RESULT: handshake, discovery and every call succeeded", flush=True)
        return 0
    except ProbeError as exc:
        _fail(f"{exc.stage}: {exc.message}")
        print(f"RESULT: failed at {exc.stage}", flush=True)
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001 - reported, not hidden
        _fail(f"probe: unexpected {exc.__class__.__name__}: {exc}")
        return 2
    finally:
        await client.close()


if __name__ == "__main__":
    _ensure_sdk()
    sys.exit(asyncio.run(main(sys.argv[1:])))
