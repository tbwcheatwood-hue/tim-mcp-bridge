"""Compact setup/doctor wizard for Tim's MCP Bridge.

The default workflow is non-mutating: it inspects the launcher, installed
revision, dependencies, workspace policy, sandbox, toolchains and then performs
a real MCP stdio handshake and read operation inside a disposable temporary
workspace. It never edits a client config, never touches the live workspace and
never writes to the user's data directory. The optional ``--test-mutation``
step uses its own disposable workspace and data directory to exercise the
operator approval flow.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .profiles import (
    DEFAULT_LAUNCHER,
    get_profile,
    list_profiles,
    validate_profile_config,
)

FALLBACK_PROTOCOL_VERSION = "2025-11-25"
DEFAULT_STARTUP_TIMEOUT = 10.0
DEFAULT_REQUEST_TIMEOUT = 20.0
MAX_STDERR_TAIL = 4000


def repo_root() -> Path:
    # tim-mcp-bridge/src/bridge/wizard.py -> repo root
    return Path(__file__).resolve().parents[3]


def _check(name: str, ok: bool, detail: str, action: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"name": name, "ok": bool(ok), "detail": detail}
    if action and not ok:
        item["action"] = action
    return item


class MCPStdioClient:
    """Small newline-delimited JSON-RPC stdio client with bounded deadlines."""

    def __init__(self, command: str | Path, env: dict[str, str], cwd: str | Path | None = None) -> None:
        self.command = str(command)
        self.env = env
        self.cwd = str(cwd) if cwd is not None else None
        self.proc: subprocess.Popen[bytes] | None = None
        self._next_id = 0
        self._buffer = b""
        self._stderr_chunks: list[str] = []
        self._stderr_bytes = 0
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lock = threading.Lock()

    @property
    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return "".join(self._stderr_chunks)[-MAX_STDERR_TAIL:]

    def start(self, timeout: float = DEFAULT_STARTUP_TIMEOUT) -> None:
        path = Path(self.command)
        if not path.is_file():
            raise RuntimeError(f"server not found: {self.command}")
        if not os.access(path, os.X_OK):
            raise RuntimeError(f"server is not executable: {self.command}")
        try:
            self.proc = subprocess.Popen(  # noqa: S603 - operator-selected launcher only
                [self.command],
                cwd=self.cwd,
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
            )
        except OSError as exc:
            raise RuntimeError(f"could not start {self.command}: {type(exc).__name__}: {exc}") from exc
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        # Give immediate startup failures a short window to surface.
        time.sleep(min(0.05, timeout))

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                with self._stderr_lock:
                    self._stderr_bytes += len(chunk)
                    self._stderr_chunks.append(text)
                    joined = "".join(self._stderr_chunks)
                    if len(joined) > MAX_STDERR_TAIL:
                        self._stderr_chunks = [joined[-MAX_STDERR_TAIL:]]
        except (OSError, ValueError):
            pass

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("bridge process is not running")
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        try:
            self.proc.stdin.write(
                (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
            )
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(f"bridge closed stdin ({type(exc).__name__})") from exc

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> Any:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("bridge process is not running")
        self._next_id += 1
        request_id = self._next_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            proc.stdin.write(
                (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
            )
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(
                f"could not send {method}; bridge process closed stdin"
                + (f": {self.stderr_tail[-300:]}" if self.stderr_tail else "")
            ) from exc
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                raw = self._buffer[:newline]
                self._buffer = self._buffer[newline + 1 :]
                if not raw.strip():
                    continue
                try:
                    decoded = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(decoded, dict):
                    continue
                if decoded.get("id") != request_id:
                    continue
                if "error" in decoded and decoded["error"] is not None:
                    error = decoded.get("error")
                    if isinstance(error, dict):
                        raise RuntimeError(
                            f"{method} JSON-RPC error {error.get('code')}: {error.get('message')}"
                        )
                    raise RuntimeError(f"{method} JSON-RPC error: {error}")
                return decoded.get("result")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{method} timed out after {timeout:g}s")
            try:
                ready, _, _ = select.select([fd], [], [], min(remaining, 0.25))
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"bridge stdout closed during {method}") from exc
            if not ready:
                if proc.poll() is not None:
                    tail = self.stderr_tail.strip()
                    raise RuntimeError(
                        f"bridge exited with code {proc.returncode} during {method}"
                        + (f": {tail[-300:]}" if tail else "")
                    )
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                raise RuntimeError(f"bridge stdout closed during {method}") from exc
            if not chunk:
                tail = self.stderr_tail.strip()
                raise RuntimeError(
                    f"bridge closed stdout during {method}"
                    + (f": {tail[-300:]}" if tail else "")
                )
            self._buffer += chunk

    def initialize(self, *, timeout: float = DEFAULT_REQUEST_TIMEOUT) -> dict[str, Any]:
        try:
            from mcp.types import LATEST_PROTOCOL_VERSION

            protocol_version = LATEST_PROTOCOL_VERSION
        except Exception:  # noqa: BLE001 - keep the raw client usable
            protocol_version = FALLBACK_PROTOCOL_VERSION
        result = self.request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "tim-bridge-wizard", "version": "1.0.0"},
            },
            timeout=timeout,
        )
        if not isinstance(result, dict):
            raise RuntimeError("initialize returned a non-object result")
        self.notify("notifications/initialized")
        return result

    def list_tools(self, *, timeout: float = DEFAULT_REQUEST_TIMEOUT) -> list[dict[str, Any]]:
        result = self.request("tools/list", {}, timeout=timeout)
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise RuntimeError("tools/list returned a non-list result")
        return [item for item in tools if isinstance(item, dict)]

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> dict[str, Any]:
        result = self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
        )
        payload = tool_result_payload(result)
        if payload is None:
            raise RuntimeError(f"{name} returned no JSON payload")
        return payload

    def _signal(self, sig: int) -> None:
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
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
            if proc.poll() is None:
                self._signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._signal(signal.SIGKILL)
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
        self.proc = None

    def __enter__(self) -> "MCPStdioClient":
        self.start()
        return self

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        self.close()


def tool_result_payload(result: Any) -> dict[str, Any] | None:
    """Extract the bridge JSON envelope from an MCP tools/call result."""
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent", result.get("structured_content"))
    if isinstance(structured, dict):
        nested = structured.get("result", structured)
        return nested if isinstance(nested, dict) else structured
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def find_launcher(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_launcher = os.environ.get("BRIDGE_LAUNCHER", "").strip()
    if env_launcher:
        return Path(env_launcher).expanduser()
    installed = Path(DEFAULT_LAUNCHER).expanduser()
    if installed.is_file():
        return installed
    return repo_root() / "scripts" / "run_bridge.sh"


def _installed_state(data_dir: Path | None = None) -> dict[str, Any]:
    base = data_dir or Path.home() / ".local" / "share" / "tim-mcp-bridge"
    state_file = base / ".install_state.json"
    if not state_file.is_file():
        return {"present": False, "path": str(state_file)}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"present": False, "path": str(state_file), "error": f"{type(exc).__name__}: {exc}"}
    install = data.get("install") if isinstance(data, dict) else None
    return {
        "present": True,
        "path": str(state_file),
        "version": data.get("version") if isinstance(data, dict) else None,
        "launcher": install.get("launcher") if isinstance(install, dict) else None,
        "repo_root": install.get("repo_root") if isinstance(install, dict) else None,
        "workspace": install.get("workspace") if isinstance(install, dict) else None,
    }


def _git_revision(path: Path) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"revision": None, "error": f"{type(exc).__name__}: {exc}"}
    if completed.returncode != 0:
        return {"revision": None, "error": (completed.stderr or "not a git checkout").strip()[:200]}
    revision = completed.stdout.strip()
    result: dict[str, Any] = {"revision": revision or None}
    try:
        status = subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        result["dirty"] = bool(status.stdout.strip()) if status.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        result["dirty"] = None
    return result


def _dependency_report() -> dict[str, Any]:
    mcp_version: str | None = None
    try:
        mcp_version = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        try:
            import mcp  # type: ignore

            mcp_version = str(getattr(mcp, "__version__", "") or "") or None
        except Exception:  # noqa: BLE001
            mcp_version = None
    server_api: str | None = None
    try:
        from mcp.server.mcpserver import MCPServer  # noqa: F401

        server_api = "MCPServer"
    except Exception:  # noqa: BLE001
        try:
            from mcp.server.fastmcp import FastMCP  # noqa: F401

            server_api = "FastMCP"
        except Exception:  # noqa: BLE001
            server_api = None
    return {
        "python_version": ".".join(str(part) for part in sys.version_info[:3]),
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "mcp_version": mcp_version,
        "mcp_server_api": server_api,
        "ok": sys.version_info >= (3, 10) and mcp_version is not None and server_api is not None,
    }


def _tool_groups_from_manifest() -> dict[str, Any]:
    manifest_path = Path(__file__).resolve().parent / "tools" / "manifest.json"
    try:
        entries = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "path": str(manifest_path), "error": f"{type(exc).__name__}: {exc}"}
    read_tools = [str(item["name"]) for item in entries if item.get("tier") == "read"]
    write_tools = [str(item["name"]) for item in entries if item.get("tier") in {"write", "exec"}]
    groups: dict[str, list[str]] = {}
    for name in read_tools + write_tools:
        prefix = name.split("_", 1)[0]
        groups.setdefault(prefix, []).append(name)
    return {
        "ok": True,
        "path": str(manifest_path),
        "total": len(read_tools) + len(write_tools),
        "read_only_tools": read_tools,
        "write_tools": write_tools,
        "groups": {key: sorted(value) for key, value in sorted(groups.items())},
    }


def _sandbox_report() -> dict[str, Any]:
    try:
        from .sandbox import probe_toolchain_sandbox, sandbox_status

        status = dict(sandbox_status(refresh=True))
        probe = dict(probe_toolchain_sandbox())
        return {
            "ok": bool(status.get("available")) and bool(probe.get("ok")),
            "status": status,
            "toolchain_probe": probe,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


def _toolchain_report() -> dict[str, Any]:
    tools: dict[str, Any] = {}
    for name, version_args in (
        ("git", ("--version",)),
        ("python3", ("--version",)),
        ("node", ("--version",)),
        ("npm", ("--version",)),
        ("cargo", ("--version",)),
        ("go", ("version",)),
        ("gcc", ("--version",)),
        ("cmake", ("--version",)),
        ("make", ("--version",)),
        ("java", ("-version",)),
        ("dotnet", ("--version",)),
        ("dart", ("--version",)),
        ("flutter", ("--version",)),
        ("ruby", ("--version",)),
        ("php", ("--version",)),
        ("bwrap", ("--version",)),
    ):
        path = shutil.which(name)
        entry: dict[str, Any] = {"installed": path is not None, "path": path, "version": None}
        if path:
            try:
                completed = subprocess.run(
                    [path, *version_args],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                    env={
                        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                        "HOME": os.environ.get("HOME", "/tmp"),
                        "LANG": "C",
                    },
                )
                lines = [
                    line.strip()
                    for line in ((completed.stdout or "") + "\n" + (completed.stderr or "")).splitlines()
                    if line.strip()
                ]
                entry["version"] = lines[0][:160] if lines else None
            except (OSError, subprocess.TimeoutExpired) as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"[:160]
        tools[name] = entry
    return {"tools": tools, "installed_count": sum(1 for item in tools.values() if item["installed"])}


def _bridge_env(
    *,
    workspace: Path,
    data_dir: Path,
    read_only: bool = True,
    write_allow: str = "",
    allowed_operations: str = "",
) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "BRIDGE_WORKSPACE": str(workspace),
        "BRIDGE_DATA_DIR": str(data_dir),
        "BRIDGE_READ_ONLY": "true" if read_only else "false",
        "BRIDGE_WRITE_ALLOW": write_allow,
        "BRIDGE_ALLOWED_OPERATIONS": allowed_operations,
        "BRIDGE_KILL_SWITCH": "false",
        "PYTHONUNBUFFERED": "1",
    }
    return env


def _mcp_check(launcher: Path) -> dict[str, Any]:
    """Run a real handshake + read operation in a disposable workspace."""
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        return _check(
            "mcp_handshake",
            False,
            f"launcher missing or not executable: {launcher}",
            "install the per-user launcher with scripts/install_bridge.sh install, or pass --launcher",
        )
    started = time.perf_counter()
    steps: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="bridge-wizard-mcp-") as temp:
        temp_path = Path(temp)
        workspace = temp_path / "workspace"
        project = workspace / "probe"
        project.mkdir(parents=True)
        (project / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0.0.0"\n', encoding="utf-8"
        )
        sample = project / "sample.txt"
        sample.write_text("bridge wizard read probe\n", encoding="utf-8")
        data_dir = temp_path / "data"
        env = _bridge_env(workspace=workspace, data_dir=data_dir, read_only=True)
        client = MCPStdioClient(launcher, env, cwd=workspace)
        try:
            client.start()
            init = client.initialize()
            server_info = init.get("serverInfo") or init.get("server_info") or {}
            steps["initialize"] = {
                "ok": True,
                "protocol": init.get("protocolVersion") or init.get("protocol_version"),
                "server": server_info,
            }
            tools = client.list_tools()
            names = [str(item.get("name")) for item in tools if isinstance(item.get("name"), str)]
            steps["tools_list"] = {
                "ok": len(names) > 0,
                "count": len(names),
                "sample": names[:8],
            }
            health = client.call_tool("bridge_health")
            steps["bridge_health"] = {
                "ok": health.get("ok") is True and health.get("mode") == "LIVE",
                "mode": health.get("mode"),
                "simulated": health.get("simulated"),
                "workspace_root": health.get("workspace_root"),
                "read_only": (health.get("policy") or {}).get("read_only")
                if isinstance(health.get("policy"), dict)
                else None,
            }
            listing = client.call_tool("ide_list_projects")
            projects = listing.get("projects") if isinstance(listing.get("projects"), list) else []
            steps["ide_list_projects"] = {
                "ok": listing.get("ok") is True and any(p.get("path") == "probe" for p in projects if isinstance(p, dict)),
                "count": len(projects),
            }
            read = client.call_tool("ide_read_file", {"path": "probe/sample.txt"})
            steps["ide_read_file"] = {
                "ok": read.get("ok") is True
                and read.get("content") == "bridge wizard read probe\n"
                and len(str(read.get("sha256") or "")) == 64,
                "path": read.get("path"),
                "bytes": read.get("bytes"),
                "sha256": read.get("sha256"),
            }
            all_ok = all(bool(item.get("ok")) for item in steps.values())
            return {
                **_check(
                    "mcp_handshake",
                    all_ok,
                    "real MCP stdio handshake, tools/list and read operations succeeded"
                    if all_ok
                    else "one or more MCP steps failed: "
                    + ", ".join(name for name, item in steps.items() if not item.get("ok")),
                    "run scripts/mcp_probe.py and check the launcher stderr; verify the bridge venv has mcp installed",
                ),
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "steps": steps,
                "writes_to_workspace": False,
            }
        except Exception as exc:  # noqa: BLE001 - reported with exact reason
            detail = f"{type(exc).__name__}: {exc}"
            tail = client.stderr_tail.strip()
            if tail:
                detail += f" (stderr: {tail[-300:]})"
            return {
                **_check(
                    "mcp_handshake",
                    False,
                    detail,
                    "verify launcher, Python venv, mcp SDK and BRIDGE_WORKSPACE; run scripts/mcp_probe.py",
                ),
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "steps": steps,
                "writes_to_workspace": False,
            }
        finally:
            client.close()


def _disposable_mutation_check(launcher: Path) -> dict[str, Any]:
    """Exercise operator approval via a disposable workspace and data dir."""
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        return _check(
            "operator_confirmation",
            False,
            f"launcher missing or not executable: {launcher}",
            "install the launcher or pass --launcher",
        )
    with tempfile.TemporaryDirectory(prefix="bridge-wizard-mutation-") as temp:
        temp_path = Path(temp)
        workspace = temp_path / "workspace"
        project = workspace / "probe"
        project.mkdir(parents=True)
        data_dir = temp_path / "data"
        env = _bridge_env(
            workspace=workspace,
            data_dir=data_dir,
            read_only=False,
            write_allow="probe",
            allowed_operations="test,build",
        )
        marker = secrets.token_hex(8)
        target = f"probe/confirm-{marker}.txt"
        client = MCPStdioClient(launcher, env, cwd=workspace)
        try:
            client.start()
            client.initialize()
            denied = client.call_tool("ide_write_file", {"path": target, "content": marker})
            denied_code = None
            if denied.get("ok") is False and isinstance(denied.get("error"), dict):
                denied_code = denied["error"].get("code")
            approved = client.call_tool(
                "ide_write_file",
                {"path": target, "content": marker, "approve": True},
            )
            approved_code = None
            if approved.get("ok") is False and isinstance(approved.get("error"), dict):
                approved_code = approved.get("error", {}).get("code")
            read_back = client.call_tool("ide_read_file", {"path": target})
            file_exists = (workspace / target).is_file()
            content_matches = file_exists and (workspace / target).read_text(encoding="utf-8") == marker
            unattended_refused = (
                approved.get("ok") is False
                and approved_code in {"OPERATOR_UNAVAILABLE", "OPERATOR_DECLINED", "OPERATOR_TIMEOUT"}
                and not file_exists
            )
            interactive_approved = (
                approved.get("ok") is True
                and read_back.get("ok") is True
                and read_back.get("content") == marker
                and content_matches
            )
            ok = (
                denied.get("ok") is False
                and denied_code == "APPROVAL_REQUIRED"
                and (unattended_refused or interactive_approved)
            )
            if unattended_refused:
                message = (
                    "unapproved write was refused with APPROVAL_REQUIRED and the per-call operator "
                    f"confirmation was enforced (unattended approval refused with {approved_code})"
                )
            elif interactive_approved:
                message = "unapproved write was refused with APPROVAL_REQUIRED and an operator-approved write succeeded in a disposable workspace"
            else:
                message = "operator confirmation flow did not behave as expected"
            return {
                **_check(
                    "operator_confirmation",
                    ok,
                    message,
                    "check BRIDGE_READ_ONLY/BRIDGE_WRITE_ALLOW policy, operator channel and audit log in the disposable data dir",
                ),
                "performed": True,
                "disposable": True,
                "workspace_was_temporary": True,
                "denied_code": denied_code,
                "approved_ok": approved.get("ok") is True,
                "approved_code": approved_code,
                "unattended_operator_refusal": unattended_refused,
                "content_matches": content_matches,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                **_check(
                    "operator_confirmation",
                    False,
                    f"{type(exc).__name__}: {exc}",
                    "rerun with the installed launcher and inspect stderr",
                ),
                "performed": False,
                "disposable": True,
            }
        finally:
            client.close()


def run_checks(
    *,
    workspace: str | Path | None = None,
    launcher: str | Path | None = None,
    data_dir: str | Path | None = None,
    test_mutation: bool = False,
) -> dict[str, Any]:
    """Collect the full wizard report. The default path is non-mutating."""
    ws = Path(workspace).expanduser().resolve() if workspace else repo_root()
    launcher_path = find_launcher(launcher)
    checks: list[dict[str, Any]] = []

    launcher_exists = launcher_path.is_file()
    launcher_exec = launcher_exists and os.access(launcher_path, os.X_OK)
    try:
        resolved_launcher = launcher_path.resolve()
    except OSError:
        resolved_launcher = launcher_path
    checks.append(
        _check(
            "launcher",
            launcher_exists and launcher_exec,
            f"launcher={'ok' if launcher_exists and launcher_exec else 'missing or not executable'}: {launcher_path} -> {resolved_launcher}",
            "install with scripts/install_bridge.sh install, or pass --launcher /path/to/run_bridge.sh",
        )
    )
    root = repo_root()
    revision = _git_revision(root)
    checks.append(
        _check(
            "revision",
            revision.get("revision") is not None,
            f"repository revision {revision.get('revision') or revision.get('error')}"
            + (f" (dirty={revision.get('dirty')})" if "dirty" in revision else ""),
            "run from a git checkout or inspect the installed launcher path",
        )
    )
    deps = _dependency_report()
    checks.append(
        _check(
            "dependencies",
            deps["ok"],
            f"python {deps['python_version']}, mcp {deps['mcp_version']}, server API {deps['mcp_server_api']}",
            "install bridge dependencies with tim-mcp-bridge/.venv/bin/python -m pip install -r tim-mcp-bridge/requirements.txt",
        )
    )
    ws_ok = ws.is_dir() and os.access(ws, os.R_OK | os.X_OK)
    policy = {
        "workspace": str(ws),
        "read_only_default": os.environ.get("BRIDGE_READ_ONLY", "true"),
        "write_allow_default": os.environ.get("BRIDGE_WRITE_ALLOW", "mcp-integration-test"),
        "allowed_operations": os.environ.get("BRIDGE_ALLOWED_OPERATIONS", ""),
    }
    checks.append(
        _check(
            "workspace",
            ws_ok,
            f"workspace {ws} is readable" if ws_ok else f"workspace is missing or unreadable: {ws}",
            "pass --workspace /path/to/JAWBS or set BRIDGE_WORKSPACE",
        )
    )
    manifest = _tool_groups_from_manifest()
    checks.append(
        _check(
            "tool_groups",
            bool(manifest.get("ok")),
            f"{manifest.get('total', 0)} tools in {len(manifest.get('groups', {}))} groups"
            if manifest.get("ok")
            else str(manifest.get("error")),
            "verify tim-mcp-bridge/src/bridge/tools/manifest.json exists",
        )
    )
    sandbox = _sandbox_report()
    checks.append(
        _check(
            "sandbox",
            bool(sandbox.get("ok")),
            str((sandbox.get("status") or {}).get("detail") or sandbox.get("error") or "sandbox unavailable"),
            "install bubblewrap (bwrap) and keep the checkout in a normal directory; do not rely on BRIDGE_SANDBOX=off",
        )
    )
    toolchains = _toolchain_report()
    checks.append(
        _check(
            "toolchains",
            toolchains["installed_count"] > 0,
            f"{toolchains['installed_count']} of {len(toolchains['tools'])} common tools found; missing: "
            + (
                ", ".join(name for name, item in toolchains["tools"].items() if not item["installed"])
                or "none"
            ),
            "install the specific missing toolchain for your project; missing toolchains are reported per project by build_adapters",
        )
    )
    mcp_check = _mcp_check(launcher_path)
    checks.append(mcp_check)
    if test_mutation:
        checks.append(_disposable_mutation_check(launcher_path))

    # Core checks are all checks except the optional mutation test.
    core_ok = all(bool(item.get("ok")) for item in checks if item.get("name") != "operator_confirmation")
    return {
        "ok": core_ok,
        "wizard": True,
        "bridge": "tim-mcp-bridge",
        "workspace_was_not_modified": True,
        "default_no_write": True,
        "launcher": str(launcher_path),
        "resolved_launcher": str(resolved_launcher),
        "workspace": str(ws),
        "installed_state": _installed_state(Path(data_dir).expanduser() if data_dir else None),
        "revision": revision,
        "dependencies": deps,
        "policy": policy,
        "tool_groups": manifest,
        "sandbox": sandbox,
        "toolchains": toolchains,
        "checks": checks,
        "mutation_test": {
            "requested": bool(test_mutation),
            "performed": any(item.get("name") == "operator_confirmation" for item in checks),
        },
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _write_profile_config(
    profile_name: str,
    target: str | Path,
    *,
    launcher: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    profile = get_profile(profile_name, str(launcher or DEFAULT_LAUNCHER))
    snippet = profile["setup_snippet"]
    target_path = Path(target).expanduser()
    existing: dict[str, Any] = {}
    if target_path.exists():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "written": False, "error": f"cannot read existing config: {exc}"}
        if not isinstance(loaded, dict):
            return {"ok": False, "written": False, "error": "existing config root is not an object"}
        existing = loaded
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    entry = snippet["mcpServers"]["tim-bridge"]
    if "tim-bridge" in servers and servers["tim-bridge"] != entry and not force:
        return {
            "ok": False,
            "written": False,
            "error": "tim-bridge already exists with different settings; pass --force to replace it",
        }
    servers["tim-bridge"] = entry
    existing["mcpServers"] = servers
    validation = validate_profile_config(profile_name, existing, launcher=str(launcher or DEFAULT_LAUNCHER))
    if not validation.get("ok"):
        return {"ok": False, "written": False, "error": "; ".join(validation.get("errors", []))}
    backup: str | None = None
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        backup = f"{target_path}.bak-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        shutil.copy2(target_path, backup)
    temp = target_path.with_name(f".{target_path.name}.{os.urandom(3).hex()}.tmp")
    temp.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    os.replace(temp, target_path)
    return {
        "ok": True,
        "written": True,
        "path": str(target_path),
        "backup": backup,
        "profile": profile["name"],
        "note": "restart the client to pick up the configuration; Desktop approvals may still be required",
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tim-bridge-setup-wizard",
        description="Verify Tim's MCP Bridge integration without modifying live data by default.",
    )
    parser.add_argument("--doctor", action="store_true", help="run the non-mutating checks (default)")
    parser.add_argument("--json", action="store_true", help="print JSON only")
    parser.add_argument("--workspace", default=None, help="workspace root to inspect")
    parser.add_argument("--launcher", default=None, help="bridge launcher to verify")
    parser.add_argument("--data-dir", default=None, help="state directory to inspect (never written by default)")
    parser.add_argument(
        "--test-mutation",
        action="store_true",
        help="also test operator approval with a disposable temporary workspace",
    )
    parser.add_argument("--list-profiles", action="store_true", help="list client profiles")
    parser.add_argument("--print-profile", default=None, help="print one client profile JSON")
    parser.add_argument("--profile", default=None, help="profile used with --write-config")
    parser.add_argument("--write-config", default=None, help="explicitly write/merge a client config path")
    parser.add_argument("--force", action="store_true", help="allow replacing an existing tim-bridge entry")
    return parser


def run_wizard(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv if argv is not None else sys.argv[1:]))
    if args.list_profiles:
        profiles = [
            {
                "id": item["id"],
                "name": item["name"],
                "verification": item["verification"],
                "transport": item["transport"],
            }
            for item in list_profiles()
        ]
        print(json.dumps(profiles, indent=2))
        return 0
    if args.print_profile:
        try:
            profile = get_profile(args.print_profile, str(args.launcher or DEFAULT_LAUNCHER))
        except KeyError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 2
        print(json.dumps(profile, indent=2))
        return 0
    if args.write_config:
        if not args.profile:
            print(json.dumps({"ok": False, "error": "--write-config requires --profile"}, indent=2))
            return 2
        result = _write_profile_config(
            args.profile,
            args.write_config,
            launcher=args.launcher,
            force=args.force,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 2
    report = run_checks(
        workspace=args.workspace,
        launcher=args.launcher,
        data_dir=args.data_dir,
        test_mutation=args.test_mutation,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("TIM MCP Bridge setup wizard")
        print("---------------------------")
        for item in report["checks"]:
            marker = "OK" if item["ok"] else "FAIL"
            print(f"[{marker}] {item['name']}: {item['detail']}")
            if item.get("action"):
                print(f"       action: {item['action']}")
        print(f"RESULT: {'healthy' if report['ok'] else 'not healthy'}")
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    return run_wizard(argv)


__all__ = [
    "MCPStdioClient",
    "find_launcher",
    "repo_root",
    "run_checks",
    "run_wizard",
    "tool_result_payload",
]

if __name__ == "__main__":
    raise SystemExit(main())
