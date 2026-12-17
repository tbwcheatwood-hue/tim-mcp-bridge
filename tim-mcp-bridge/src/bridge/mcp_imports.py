"""Operator-approved MCP imports for the Tim MCP toolkit.

Imports are deliberately configuration-driven only: the bridge never installs a
server, never accepts a command from a tool argument and never lets a remote
tool description, schema or result grant permissions. The operator writes an
explicit JSON file and points ``BRIDGE_MCP_IMPORTS_CONFIG`` at it.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .contracts import HealthStatus, Permission
from .registry import ToolRegistry
from .sandbox import SandboxCommand, SandboxError, prepare_command
from .workspace import BridgeError, VERSION, Workspace

_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")
_SECRET_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASS|AUTH|COOKIE|CREDENTIAL)", re.IGNORECASE)
_REDACT_RE = re.compile(r"(?i)\b(token|secret|password|api[_-]?key|authorization)\s*[=:]\s*\S+")
_DEFAULT_TIMEOUT = 10.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_TOOLS = 500
_MAX_SCHEMA_DEPTH_TEXT = 200_000
_PROTOCOL_FALLBACK = "2025-11-25"


def _safe_detail(value: Any, limit: int = 300) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    text = _REDACT_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    return text[:limit]


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_ENV_RE.search(key or ""))


def safe_import_env(
    ws: Workspace,
    extra: dict[str, Any] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Return a secret-free environment for an imported MCP subprocess.

    Host secrets are never inherited. Explicit config env keys are accepted only
    when their names do not look secret-bearing; rejected names are returned so
    reports can show what was dropped without exposing values.
    """
    env: dict[str, str] = {
        key: os.environ[key]
        for key in _SAFE_ENV_KEYS
        if isinstance(os.environ.get(key), str)
    }
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["BRIDGE_WORKSPACE"] = str(ws.root)
    env["BRIDGE_READ_ONLY"] = "true" if ws.read_only else "false"
    env["BRIDGE_MODE"] = "import"
    dropped: list[str] = []
    if isinstance(extra, dict):
        for raw_key, raw_value in sorted(extra.items(), key=lambda item: str(item[0])):
            key = str(raw_key).strip()
            if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                dropped.append(str(raw_key))
                continue
            if _is_secret_key(key) or key == "HOME" or key.startswith("BRIDGE_"):
                dropped.append(key)
                continue
            if isinstance(raw_value, (str, int, float, bool)):
                env[key] = str(raw_value)
            else:
                dropped.append(key)
    return env, dropped


def schema_hash(schema: dict[str, Any] | None) -> str:
    """Stable SHA-256 hash of a tool's input schema."""
    canonical = json.dumps(schema if isinstance(schema, dict) else {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_tool_result(raw: Any) -> tuple[dict[str, Any], bool]:
    """Normalize an MCP tools/call result into a JSON-serializable payload."""
    if not isinstance(raw, dict):
        return {"value": raw}, False
    is_error = bool(raw.get("isError") or raw.get("is_error"))
    structured = raw.get("structuredContent")
    if structured is None:
        structured = raw.get("structured_content")
    if isinstance(structured, dict):
        return structured, is_error
    content = raw.get("content")
    if isinstance(content, list):
        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                texts.append(text)
                continue
            if isinstance(parsed, dict):
                return parsed, is_error
            return {"value": parsed}, is_error
        if texts:
            return {"text": "\n".join(texts)[:20_000]}, is_error
    return {key: value for key, value in raw.items() if key not in {"content"}}, is_error


class _StdioMCPClient:
    """Minimal sync stdio JSON-RPC client with deadlines and process cleanup."""

    def __init__(
        self,
        command: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: float,
        sandbox: SandboxCommand | None = None,
    ) -> None:
        self.command = command
        self.cwd = cwd
        self.env = env
        self.timeout = timeout
        self._sandbox = sandbox
        self.proc: subprocess.Popen[bytes] | None = None
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail = ""
        self._next_id = 0
        self._started_at = 0.0

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        try:
            self.proc = subprocess.Popen(  # noqa: S603 - operator-configured argv list, no shell
                self.command,
                cwd=str(self.cwd),
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise BridgeError(
                f"cannot start imported MCP server: {exc.__class__.__name__}: {_safe_detail(exc)}",
                "IMPORT_UNAVAILABLE",
            ) from exc
        self._started_at = time.monotonic()
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            name=f"bridge-import-stdout-{self.proc.pid}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            name=f"bridge-import-stderr-{self.proc.pid}",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                self._stderr_tail = (self._stderr_tail + text)[-2000:]
        except (OSError, ValueError):
            pass

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = proc.stdout.readline(_MAX_RESPONSE_BYTES + 1)
                if not line:
                    break
                if len(line) > _MAX_RESPONSE_BYTES:
                    self._queue.put(("error", "response exceeded maximum size"))
                    # Drain until newline so the stream stays aligned.
                    while True:
                        rest = proc.stdout.readline(4096)
                        if not rest or rest.endswith(b"\n"):
                            break
                    continue
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._queue.put(("message", message))
        except (OSError, ValueError) as exc:
            self._queue.put(("error", f"stdout reader failed: {exc.__class__.__name__}"))
        finally:
            self._queue.put(("eof", None))

    def _signal_group(self, sig: int) -> None:
        proc = self.proc
        if proc is None or proc.returncode is not None:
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

    def close(self) -> None:
        proc = self.proc
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                if proc.poll() is None:
                    self._signal_group(signal.SIGTERM)
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        self._signal_group(signal.SIGKILL)
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            pass
                else:
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
            except OSError:
                pass
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.0)
        if proc is not None:
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        self.proc = None
        if self._sandbox is not None:
            self._sandbox.cleanup()
            self._sandbox = None

    # -- protocol ------------------------------------------------------------
    def _send(self, message: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise BridgeError("imported MCP server is not running", "IMPORT_UNAVAILABLE")
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise BridgeError(
                f"imported MCP server closed stdin: {_exit_detail(proc, self._stderr_tail)}",
                "IMPORT_UNAVAILABLE",
            ) from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            message["params"] = params
        self._send(message)

    def request(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> Any:
        effective = self.timeout if timeout is None else timeout
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + effective
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BridgeError(
                    f"{method} timed out after {effective:g}s",
                    "IMPORT_TIMEOUT",
                )
            try:
                kind, payload = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise BridgeError(
                    f"{method} timed out after {effective:g}s",
                    "IMPORT_TIMEOUT",
                ) from None
            if kind == "eof":
                raise BridgeError(
                    f"{method} failed: {_exit_detail(self.proc, self._stderr_tail)}",
                    "IMPORT_UNAVAILABLE",
                )
            if kind == "error":
                raise BridgeError(
                    f"{method} failed: {_safe_detail(payload)}",
                    "IMPORT_UNAVAILABLE",
                )
            message = payload
            if not isinstance(message, dict):
                continue
            if "method" in message:
                # Server notifications/requests are not part of the import API.
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message.get("error")
                if isinstance(error, dict):
                    detail = f"{error.get('code')}: {_safe_detail(error.get('message'))}"
                else:
                    detail = _safe_detail(error)
                raise BridgeError(
                    f"{method} returned JSON-RPC error {detail}",
                    "IMPORT_RPC_ERROR",
                )
            return message.get("result")

    def initialize(self, *, timeout: float | None = None) -> dict[str, Any]:
        try:
            from mcp.types import LATEST_PROTOCOL_VERSION
        except Exception:  # noqa: BLE001 - optional SDK import
            protocol = _PROTOCOL_FALLBACK
        else:
            protocol = str(LATEST_PROTOCOL_VERSION)
        result = self.request(
            "initialize",
            {
                "protocolVersion": protocol,
                "capabilities": {},
                "clientInfo": {"name": "tim-mcp-bridge-import", "version": VERSION},
            },
            timeout=timeout,
        )
        if not isinstance(result, dict):
            raise BridgeError("initialize returned a non-object result", "IMPORT_ERROR")
        self.notify("notifications/initialized")
        return result

    def list_tools(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        result = self.request("tools/list", {}, timeout=timeout)
        raw = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(raw, list):
            raise BridgeError("tools/list returned no tool list", "IMPORT_ERROR")
        tools: list[dict[str, Any]] = []
        for item in raw[:_MAX_TOOLS]:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            schema = item.get("inputSchema")
            if schema is None:
                schema = item.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            if len(json.dumps(schema, ensure_ascii=False)) > _MAX_SCHEMA_DEPTH_TEXT:
                schema = {"type": "object", "properties": {}, "x_truncated": True}
            description = item.get("description")
            tools.append(
                {
                    "name": name,
                    "description": str(description or "")[:2000],
                    "input_schema": copy.deepcopy(schema),
                    "schema_hash": schema_hash(schema),
                }
            )
        tools.sort(key=lambda item: item["name"])
        return tools

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        result = self.request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=timeout,
        )
        if not isinstance(result, dict):
            return {"value": result}
        return result


def _exit_detail(proc: subprocess.Popen[bytes] | None, stderr_tail: str) -> str:
    code = proc.returncode if proc is not None else None
    base = f"server process closed stdout (exit {code})"
    tail = _safe_detail(stderr_tail.strip(), 200)
    if tail:
        return f"{base}: {tail}"
    return base


# -- operator configuration --------------------------------------------------


def _config_path(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return Path(explicit).expanduser()
    raw = os.environ.get("BRIDGE_MCP_IMPORTS_CONFIG", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _coerce_permission_list(value: Any, *, where: str) -> list[str]:
    if value is None:
        return ["read"]
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        raise ValueError(f"{where}: permissions must be a list or string")
    result: list[str] = []
    for item in values:
        if isinstance(item, Permission):
            text = item.value
        else:
            text = str(item).strip().lower()
        if text not in {p.value for p in Permission}:
            raise ValueError(f"{where}: invalid permission {item!r}")
        if text not in result:
            result.append(text)
    return result or ["read"]


def _load_config(ws: Workspace, explicit: Path | None = None) -> dict[str, Any]:
    path = _config_path(explicit)
    info: dict[str, Any] = {
        "configured": False,
        "ok": True,
        "path": str(path) if path is not None else None,
        "entries": [],
        "errors": [],
    }
    if path is None:
        return info
    if not path.is_file():
        info["errors"].append("BRIDGE_MCP_IMPORTS_CONFIG file not found")
        return info
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        info["configured"] = True
        info["ok"] = False
        info["errors"].append(f"cannot read imports config: {exc.__class__.__name__}: {_safe_detail(exc)}")
        return info
    if not isinstance(parsed, dict) or not isinstance(parsed.get("servers"), dict):
        info["configured"] = True
        info["ok"] = False
        info["errors"].append("imports config must be an object with a 'servers' object")
        return info
    info["configured"] = True
    raw_servers = parsed["servers"]
    entries: list[dict[str, Any]] = []
    for server_id in sorted(str(key) for key in raw_servers):
        raw = raw_servers.get(server_id)
        entry: dict[str, Any] = {
            "server_id": str(server_id),
            "approved": False,
            "status": "invalid",
            "error": None,
            "command": [],
            "cwd": ws.root,
            "approved_tools": [],
            "permissions": {},
            "approved_schema_hashes": {},
            "timeout_seconds": _DEFAULT_TIMEOUT,
            "env": {},
            "env_dropped": [],
            "network": False,
        }
        if not isinstance(raw, dict):
            entry["error"] = "server entry must be an object"
            entries.append(entry)
            continue
        approved = raw.get("approved") is True
        entry["approved"] = approved
        if not approved:
            entry["status"] = "disabled"
            entry["error"] = "server is not operator-approved (approved must be true)"
            entries.append(entry)
            continue
        problems: list[str] = []
        command = raw.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
            problems.append("command must be a non-empty argv list of strings")
        else:
            entry["command"] = list(command)
            entry["command_display"] = " ".join(command)
        cwd_raw = raw.get("cwd")
        if cwd_raw is not None:
            if not isinstance(cwd_raw, str) or not cwd_raw.strip():
                problems.append("cwd must be a non-empty string")
            else:
                candidate = Path(cwd_raw).expanduser()
                if not candidate.is_absolute():
                    candidate = ws.root / candidate
                try:
                    resolved = candidate.resolve()
                except OSError as exc:
                    problems.append(f"cwd is invalid: {exc.__class__.__name__}")
                else:
                    if not resolved.is_relative_to(ws.root):
                        problems.append("cwd must stay inside the workspace root")
                    elif not resolved.is_dir():
                        problems.append("cwd directory does not exist")
                    else:
                        entry["cwd"] = resolved
        approved_tools = raw.get("approved_tools")
        if approved_tools is None:
            approved_tools = []
        if not isinstance(approved_tools, list) or not all(isinstance(item, str) and item for item in approved_tools):
            problems.append("approved_tools must be a list of tool names")
        else:
            entry["approved_tools"] = list(dict.fromkeys(approved_tools))
        permissions_raw = raw.get("permissions")
        permissions: dict[str, list[str]] = {}
        if permissions_raw is not None:
            if not isinstance(permissions_raw, dict):
                problems.append("permissions must be an object mapping tool names to permission lists")
            else:
                for tool_name, value in permissions_raw.items():
                    try:
                        permissions[str(tool_name)] = _coerce_permission_list(
                            value, where=f"permissions.{tool_name}"
                        )
                    except ValueError as exc:
                        problems.append(str(exc))
        entry["permissions"] = permissions
        hashes_raw = raw.get("approved_schema_hashes")
        if hashes_raw is not None:
            if not isinstance(hashes_raw, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in hashes_raw.items()
            ):
                problems.append("approved_schema_hashes must map tool names to sha256 strings")
            else:
                entry["approved_schema_hashes"] = dict(hashes_raw)
        timeout_raw = raw.get("timeout_seconds", _DEFAULT_TIMEOUT)
        try:
            timeout_value = float(timeout_raw)
        except (TypeError, ValueError):
            problems.append("timeout_seconds must be a number")
        else:
            if not 0.2 <= timeout_value <= 120.0:
                problems.append("timeout_seconds must be between 0.2 and 120")
            else:
                entry["timeout_seconds"] = timeout_value
        network_raw = raw.get("network", raw.get("allow_network", False))
        if not isinstance(network_raw, bool):
            problems.append("network must be a boolean")
        else:
            entry["network"] = network_raw
        env_raw = raw.get("env")
        if env_raw is not None and not isinstance(env_raw, dict):
            problems.append("env must be an object")
        elif isinstance(env_raw, dict):
            env_filtered: dict[str, str] = {}
            dropped: list[str] = []
            for key, value in env_raw.items():
                key_text = str(key)
                if (
                    not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_text)
                    or _is_secret_key(key_text)
                    or key_text == "HOME"
                    or key_text.startswith("BRIDGE_")
                ):
                    dropped.append(key_text)
                    continue
                if isinstance(value, (str, int, float, bool)):
                    env_filtered[key_text] = str(value)
                else:
                    dropped.append(key_text)
            entry["env"] = env_filtered
            entry["env_dropped"] = sorted(dropped)
        if problems:
            entry["status"] = "invalid"
            entry["error"] = "; ".join(problems)
        else:
            entry["status"] = "ok"
        entries.append(entry)
    info["entries"] = entries
    return info


def _public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Config summary without command env values or other potentially sensitive data."""
    return {
        "server_id": entry["server_id"],
        "status": entry["status"],
        "approved": entry["approved"],
        "error": entry["error"],
        "approved_tools": list(entry.get("approved_tools") or []),
        "env_keys": sorted((entry.get("env") or {}).keys()),
        "env_dropped": list(entry.get("env_dropped") or []),
        "timeout_seconds": entry["timeout_seconds"],
        "network": bool(entry.get("network", False)),
    }


def _import_extra_ro_paths(entry: dict[str, Any], ws: Workspace) -> list[Path]:
    """Read-only mounts needed by an operator-approved server command.

    The workspace is already mounted read-only, and system/toolchain roots are
    mounted by the sandbox. A server script outside those roots (for example
    in a temporary test directory) needs its own directory visible read-only.
    """
    paths: list[Path] = []
    cwd = Path(entry["cwd"])
    for part in entry.get("command") or []:
        if not isinstance(part, str) or not part or part.startswith("-"):
            continue
        candidate = Path(part).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        try:
            if not candidate.exists():
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(ws.root):
            continue
        mount = resolved.parent if resolved.is_file() else resolved
        if mount.is_relative_to(ws.root) or mount in paths:
            continue
        paths.append(mount)
    return paths


def _make_import_client(
    ws: Workspace,
    entry: dict[str, Any],
    *,
    write_paths: list[Path] | None = None,
) -> _StdioMCPClient:
    env, _dropped = safe_import_env(ws, entry.get("env"))
    try:
        sandbox = prepare_command(
            entry["command"],
            workspace_root=ws.root,
            cwd=entry["cwd"],
            write_paths=list(write_paths or []),
            env=env,
            allow_unisolated=False,
            extra_ro_paths=_import_extra_ro_paths(entry, ws),
            allow_network=bool(entry.get("network", False)),
        )
    except SandboxError as exc:
        raise BridgeError(
            f"cannot sandbox imported MCP server: {exc.message}", exc.code
        ) from exc
    return _StdioMCPClient(
        sandbox.argv,
        cwd=entry["cwd"],
        env=sandbox.env,
        timeout=entry["timeout_seconds"],
        sandbox=sandbox,
    )


def _discover_one(entry: dict[str, Any], ws: Workspace) -> dict[str, Any]:
    """Discover one approved server's tool schemas via stdio, with cleanup."""
    server_id = entry["server_id"]
    if entry["status"] == "disabled":
        return {
            "server_id": server_id,
            "status": "disabled",
            "error": entry.get("error"),
            "health": {"status": HealthStatus.DISABLED.value},
            "tools": [],
        }
    if entry["status"] != "ok":
        return {
            "server_id": server_id,
            "status": "invalid",
            "error": entry.get("error"),
            "health": {"status": HealthStatus.DISABLED.value, "error": entry.get("error")},
            "tools": [],
        }
    started = time.monotonic()
    client: _StdioMCPClient | None = None
    try:
        client = _make_import_client(ws, entry)
        client.start()
        init = client.initialize()
        server_info = init.get("serverInfo") if isinstance(init, dict) else None
        raw_tools = client.list_tools()
        selected = set(entry.get("approved_tools") or [])
        wildcard = "*" in selected
        tools: list[dict[str, Any]] = []
        for tool in raw_tools:
            name = tool["name"]
            tools.append(
                {
                    "name": name,
                    "description": tool["description"],
                    "input_schema": tool["input_schema"],
                    "schema_hash": tool["schema_hash"],
                    "selected": bool(wildcard or name in selected),
                    "permissions": list((entry.get("permissions") or {}).get(name, ["read"])),
                }
            )
        return {
            "server_id": server_id,
            "status": "ok",
            "error": None,
            "health": {
                "status": HealthStatus.OK.value,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            },
            "server_info": server_info if isinstance(server_info, dict) else {},
            "tools": tools,
        }
    except BridgeError as exc:
        return {
            "server_id": server_id,
            "status": "unavailable",
            "error": {"code": exc.code, "message": _safe_detail(exc.message)},
            "health": {
                "status": HealthStatus.UNAVAILABLE.value,
                "error_code": exc.code,
                "detail": _safe_detail(exc.message),
            },
            "tools": [],
        }
    except Exception as exc:  # noqa: BLE001 - unavailable server must not break native tools
        return {
            "server_id": server_id,
            "status": "unavailable",
            "error": {"code": "IMPORT_ERROR", "message": f"{exc.__class__.__name__}: {_safe_detail(exc)}"},
            "health": {
                "status": HealthStatus.UNAVAILABLE.value,
                "error_code": "IMPORT_ERROR",
                "detail": f"{exc.__class__.__name__}: {_safe_detail(exc)}",
            },
            "tools": [],
        }
    finally:
        if client is not None:
            client.close()


def _report_server(entry: dict[str, Any], discovered: dict[str, Any], ws: Workspace, prior_hashes: dict[str, str]) -> dict[str, Any]:
    report: dict[str, Any] = {
        "server_id": entry["server_id"],
        "status": discovered["status"],
        "error": discovered.get("error"),
        "health": discovered.get("health"),
        "tools": [],
        "env_keys": sorted((entry.get("env") or {}).keys()),
        "env_dropped": list(entry.get("env_dropped") or []),
        "network": bool(entry.get("network", False)),
    }
    if discovered["status"] != "ok":
        report["server_info"] = {}
        return report
    report["server_info"] = discovered.get("server_info") or {}
    discovered_tools = discovered.get("tools") or []
    approved_tools = set(entry.get("approved_tools") or [])
    wildcard = "*" in approved_tools
    approved_hashes = entry.get("approved_schema_hashes") or {}
    reported_tools: list[dict[str, Any]] = []
    for tool in discovered_tools:
        name = tool["name"]
        current_hash = tool["schema_hash"]
        expected = approved_hashes.get(name)
        if expected:
            changed = expected != current_hash
        else:
            changed = name in prior_hashes and prior_hashes[name] != current_hash
        permissions = list((entry.get("permissions") or {}).get(name, ["read"]))
        try:
            permission_values = _coerce_permission_list(permissions, where=f"permissions.{name}")
        except ValueError:
            permission_values = ["read"]
        capabilities = ["mcp", "imported", "operator-approved"]
        reported_tools.append(
            {
                "name": name,
                "description": tool["description"],
                "input_schema": tool["input_schema"],
                "schema_hash": current_hash,
                "selected": bool(wildcard or name in approved_tools),
                "source": "imported",
                "source_id": entry["server_id"],
                "permissions": permission_values,
                "capabilities": capabilities,
                "health": {
                    "status": HealthStatus.SCHEMA_CHANGED.value if changed else HealthStatus.OK.value
                },
                "schema_changed": bool(changed),
            }
        )
    report["tools"] = reported_tools
    matched = {item["name"] for item in reported_tools}
    report["missing_approved_tools"] = sorted(
        name for name in approved_tools if name != "*" and name not in matched
    )
    return report


# -- manager -----------------------------------------------------------------


class McpImportManager:
    """Discover and refresh operator-approved imported MCP tools."""

    def __init__(
        self,
        ws: Workspace,
        registry: ToolRegistry,
        config_path: Path | None = None,
    ) -> None:
        self.ws = ws
        self.registry = registry
        self.config_path = Path(config_path).expanduser() if config_path is not None else None
        self._schema_hashes: dict[str, dict[str, str]] = {}
        self._managed_servers: set[str] = set()
        self._last_report: dict[str, Any] = {}

    def _load(self) -> dict[str, Any]:
        return _load_config(self.ws, self.config_path)

    def _entry_for(self, entries: list[dict[str, Any]], server_id: str) -> dict[str, Any] | None:
        for entry in entries:
            if entry["server_id"] == server_id:
                return entry
        return None

    def discover(self, server_id: str | None = None) -> dict[str, Any]:
        """Return operator config status and discovered schemas without registering."""
        self.ws._require_live("bridge_import_discover", write=False)
        info = self._load()
        base = {
            "configured": info["configured"],
            "config_ok": info["ok"],
            "errors": list(info["errors"]),
            "servers": [],
            "native_tools": [
                name
                for name in self.registry.names()
                if (self.registry.get(name) is not None and self.registry.get(name).source == "native")
            ],
        }
        if not info["configured"]:
            return base
        entries = info["entries"]
        if server_id is not None:
            entries = [entry for entry in entries if entry["server_id"] == server_id]
        for entry in entries:
            discovered = _discover_one(entry, self.ws)
            report = _report_server(
                entry,
                discovered,
                self.ws,
                self._schema_hashes.get(entry["server_id"], {}),
            )
            base["servers"].append(report)
        base["server_count"] = len(base["servers"])
        return base

    def refresh(self) -> dict[str, Any]:
        """Reload the operator config, discover selected tools and update the registry."""
        self.ws._require_live("bridge_registry_refresh", write=False)
        info = self._load()
        report: dict[str, Any] = {
            "configured": info["configured"],
            "config_ok": info["ok"],
            "errors": list(info["errors"]),
            "servers": [],
            "imported_tools": [],
            "removed_tools": [],
            "native_tools": [
                name
                for name in self.registry.names()
                if (self.registry.get(name) is not None and self.registry.get(name).source == "native")
            ],
        }
        entries = info["entries"] if info["configured"] else []
        entries_by_id = {entry["server_id"]: entry for entry in entries}
        for server_id in sorted(self._managed_servers - set(entries_by_id)):
            report["removed_tools"].extend(self.registry.remove_source(server_id))
            self._managed_servers.discard(server_id)
        if not info["configured"]:
            # Config disappeared: do not leave previously imported tools active.
            for server_id in sorted(self._managed_servers):
                report["removed_tools"].extend(self.registry.remove_source(server_id))
                self._managed_servers.discard(server_id)
            self._last_report = report
            return report
        for entry in entries:
            server_id = entry["server_id"]
            if entry["status"] != "ok":
                if entry["status"] == "disabled":
                    report["removed_tools"].extend(self.registry.remove_source(server_id))
                    self._managed_servers.discard(server_id)
                    discovered = _discover_one(entry, self.ws)
                    report["servers"].append(_report_server(entry, discovered, self.ws, {}))
                else:
                    if server_id in self._managed_servers:
                        self.registry.update_source_health(
                            server_id,
                            {"status": HealthStatus.UNAVAILABLE.value, "detail": entry.get("error")},
                        )
                    discovered = _discover_one(entry, self.ws)
                    report["servers"].append(_report_server(entry, discovered, self.ws, {}))
                continue
            discovered = _discover_one(entry, self.ws)
            if discovered["status"] != "ok":
                if server_id in self._managed_servers:
                    self.registry.update_source_health(
                        server_id,
                        {"status": HealthStatus.UNAVAILABLE.value, "detail": (discovered.get("health") or {}).get("detail")},
                    )
                report["servers"].append(_report_server(entry, discovered, self.ws, self._schema_hashes.get(server_id, {})))
                continue
            prior = dict(self._schema_hashes.get(server_id, {}))
            approved_tools = set(entry.get("approved_tools") or [])
            wildcard = "*" in approved_tools
            approved_hashes = entry.get("approved_schema_hashes") or {}
            # Remove old imports for this source, then register the selected set
            # freshly. Names remain deterministic; schema_changed entries stay
            # registered but blocked by registry health.
            report["removed_tools"].extend(self.registry.remove_source(server_id))
            reported = _report_server(entry, discovered, self.ws, prior)
            new_hashes = dict(prior)
            registered_names: list[str] = []
            for tool_report in reported["tools"]:
                name = tool_report["name"]
                if not tool_report["selected"]:
                    continue
                current_hash = tool_report["schema_hash"]
                changed = bool(tool_report["schema_changed"])
                health: dict[str, Any] = {"status": HealthStatus.OK.value}
                if changed:
                    health = {
                        "status": HealthStatus.SCHEMA_CHANGED.value,
                        "reason": "input schema changed; review and set approved_schema_hashes or restart",
                        "previous_schema_hash": prior.get(name),
                        "schema_hash": current_hash,
                        "expected_schema_hash": approved_hashes.get(name),
                    }
                else:
                    new_hashes[name] = current_hash
                permissions = tool_report["permissions"]
                spec = self.registry.register_imported(
                    server_id=server_id,
                    original_name=name,
                    description=tool_report["description"],
                    input_schema=tool_report["input_schema"],
                    handler=self._make_handler(server_id, name),
                    permissions=permissions,
                    capabilities=("mcp", "imported", "operator-approved"),
                    health=health,
                    schema_hash=current_hash,
                )
                registered_names.append(spec.name)
                tool_report["resolved_name"] = spec.name
                tool_report["conflict_resolved"] = bool(spec.metadata.get("conflict_resolved"))
            self._schema_hashes[server_id] = new_hashes
            self._managed_servers.add(server_id)
            report["servers"].append(reported)
            report["imported_tools"].extend(registered_names)
        report["imported_tools"] = sorted(dict.fromkeys(report["imported_tools"]))
        report["removed_tools"] = sorted(dict.fromkeys(report["removed_tools"]))
        self._last_report = report
        return report

    def _make_handler(self, server_id: str, tool_name: str):
        def handler(arguments: dict[str, Any]) -> dict[str, Any]:
            return self._call_imported(server_id, tool_name, arguments)

        return handler

    def _call_imported(self, server_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        info = self._load()
        if not info["configured"] or not info["ok"]:
            raise BridgeError("imported MCP configuration is unavailable", "IMPORT_UNAVAILABLE")
        entry = self._entry_for(info["entries"], server_id)
        if entry is None or entry["status"] != "ok":
            raise BridgeError(
                f"imported MCP server {server_id!r} is not operator-approved or is invalid",
                "IMPORT_NOT_APPROVED",
            )
        approved_tools = entry.get("approved_tools") or []
        if "*" not in approved_tools and tool_name not in approved_tools:
            raise BridgeError(
                f"imported tool {tool_name!r} is not in the operator-approved tool list",
                "IMPORT_NOT_APPROVED",
            )
        permissions = (entry.get("permissions") or {}).get(tool_name, ["read"])
        is_write = any(str(value) in {"write", "execute"} for value in permissions)
        write_paths = self.ws._sandbox_write_paths() if is_write else []
        client = _make_import_client(self.ws, entry, write_paths=write_paths)
        try:
            client.start()
            client.initialize()
            raw = client.call_tool(tool_name, arguments)
            payload, is_error = normalize_tool_result(raw)
            return {
                "imported": True,
                "server_id": server_id,
                "tool": tool_name,
                "payload": payload,
                "is_error": is_error,
            }
        finally:
            client.close()

    # -- introspection / helpers --------------------------------------------
    def imported_specs(self) -> list[dict[str, Any]]:
        return [
            item
            for item in self.registry.list_tools(include_schema=False)
            if item.get("source") == "imported"
        ]

    def registry_list(self) -> dict[str, Any]:
        self.ws._require_live("bridge_registry_list", write=False)
        tools = self.registry.list_tools(include_schema=True)
        return {
            "count": len(tools),
            "native_count": sum(1 for item in tools if item.get("source") == "native"),
            "imported_count": sum(1 for item in tools if item.get("source") == "imported"),
            "tools": tools,
        }

    def registry_inspect(self, name: str) -> dict[str, Any]:
        self.ws._require_live("bridge_registry_inspect", write=False)
        tool = self.registry.inspect(name)
        if tool is None:
            raise BridgeError(f"unknown tool: {name}", "TOOL_NOT_FOUND")
        return {"tool": tool}

    def import_discover(self, server_id: str | None = None) -> dict[str, Any]:
        return self.discover(server_id)


# -- helper functions for the server tool surface ----------------------------


def registry_list(registry: ToolRegistry) -> dict[str, Any]:
    """Payload for the read-only ``bridge_registry_list`` tool."""
    registry.ws._require_live("bridge_registry_list", write=False)
    tools = registry.list_tools(include_schema=True)
    return {
        "count": len(tools),
        "native_count": sum(1 for item in tools if item.get("source") == "native"),
        "imported_count": sum(1 for item in tools if item.get("source") == "imported"),
        "health_counts": _health_counts(tools),
        "tools": tools,
    }


def _health_counts(tools: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in tools:
        status = str((item.get("health") or {}).get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


def registry_inspect(registry: ToolRegistry, name: str) -> dict[str, Any]:
    """Payload for the read-only ``bridge_registry_inspect`` tool."""
    registry.ws._require_live("bridge_registry_inspect", write=False)
    tool = registry.inspect(name)
    if tool is None:
        raise BridgeError(f"unknown tool: {name}", "TOOL_NOT_FOUND")
    return {"tool": tool}


def import_discover(manager: McpImportManager, server_id: str | None = None) -> dict[str, Any]:
    """Payload for the read-only ``bridge_import_discover`` tool."""
    return manager.discover(server_id)


def registry_refresh(manager: McpImportManager) -> dict[str, Any]:
    """Payload for the read-only ``bridge_registry_refresh`` tool."""
    return manager.refresh()


__all__ = [
    "McpImportManager",
    "import_discover",
    "normalize_tool_result",
    "registry_inspect",
    "registry_list",
    "registry_refresh",
    "safe_import_env",
    "schema_hash",
]
