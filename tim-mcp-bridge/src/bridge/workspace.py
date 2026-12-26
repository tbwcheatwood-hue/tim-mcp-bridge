"""Workspace access for the Tim MCP bridge.

Every path is resolved under one workspace root and refused if it escapes that
root, is a secret file, or lives in a VCS/build directory. Write and execute
tools are refused unless the bridge runs with ``BRIDGE_READ_ONLY=false`` *and*
the caller passes ``approve=true``; writes are additionally limited to the
projects named by ``BRIDGE_WRITE_ALLOW``. Nothing here fabricates a result: a
tool either observed the real thing or it reports why it could not.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .permissions import allowed_operations, require_operation, safe_child_env
from .sandbox import SandboxError, prepare_command, sandbox_status

VERSION = "1.1.0"
BRIDGE_NAME = "tim-mcp-bridge"

SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".cache",
        "release",
        "out",
        "build",
        "dist",
    }
)
PROTECTED_FILES = frozenset({".env"})
ENV_TEMPLATE_SUFFIXES = frozenset({"example", "sample", "template"})
PROTECTED_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
PROJECT_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Makefile",
    "CMakeLists.txt",
    "requirements.txt",
    "index.html",
    ".sln",
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_READ_BYTES = 262_144
MAX_READ_LINES = 2_000
DEFAULT_READ_LINES = 400
MAX_WRITE_BYTES = 1_048_576
MAX_TREE_ENTRIES = 300
MAX_TREE_DEPTH = 4
MAX_TASK_SECONDS = 300
DEFAULT_SERVER_MAX_SECONDS = 3600
MAX_SERVER_MAX_SECONDS = 86_400
MAX_OUTPUT_CHARS = 20_000
MAX_CONFIG_BYTES = 262_144
MAX_LOG_BYTES = 2 * 1024 * 1024
MIN_LOG_BYTES = 256
MAX_LOG_BYTES_LIMIT = 64 * 1024 * 1024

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
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)


class BridgeError(Exception):
    """A refusal or failure that is reported to the client, never hidden."""

    def __init__(self, message: str, code: str = "BRIDGE_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(low, min(parsed, high))


def _sha256_file(path: Path) -> str:
    """Hash a full file with bounded memory; size does not affect the result."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _decode_utf8_segment(data: bytes, *, offset: int = 0) -> tuple[str, int]:
    """Decode a byte segment, trimming an incomplete final code point.

    A split at a valid UTF-8 boundary is never reported as a binary file.
    Returns (text, consumed_bytes).
    """
    if not data:
        return "", 0
    try:
        return data.decode("utf-8"), len(data)
    except UnicodeDecodeError as exc:
        if exc.reason == "unexpected end of data" or exc.end == len(data):
            # An incomplete multi-byte sequence at the segment end is a pagination
            # boundary, not corrupt data. Trim back to the last full character.
            if exc.reason == "unexpected end of data":
                try:
                    return data[: exc.start].decode("utf-8"), exc.start
                except UnicodeDecodeError:
                    pass
        if offset > 0 and exc.start == 0:
            raise BridgeError(
                f"offset {offset} is not on a UTF-8 character boundary",
                "INVALID_ARGUMENT",
            ) from None
        raise BridgeError(
            "file is not UTF-8 text (binary or invalid encoding)",
            "BINARY_FILE",
        ) from None


def _truthy(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _log_max_bytes() -> int:
    """Read the configured new-log size limit, clamped to a sane range."""
    raw = os.environ.get("BRIDGE_LOG_MAX_BYTES")
    try:
        value = int(str(raw).strip()) if raw and raw.strip() else MAX_LOG_BYTES
    except (TypeError, ValueError):
        value = MAX_LOG_BYTES
    return max(MIN_LOG_BYTES, min(value, MAX_LOG_BYTES_LIMIT))


def _server_max_seconds() -> int:
    raw = os.environ.get("BRIDGE_SERVER_MAX_SECONDS")
    try:
        value = int(str(raw).strip()) if raw and raw.strip() else DEFAULT_SERVER_MAX_SECONDS
    except (TypeError, ValueError):
        value = DEFAULT_SERVER_MAX_SECONDS
    return max(1, min(value, MAX_SERVER_MAX_SECONDS))


_SERVER_SCRATCH: dict[int, Path] = {}
_SERVER_PROCS: dict[int, subprocess.Popen[bytes]] = {}


def _reap_server_process(pid: int) -> None:
    proc = _SERVER_PROCS.pop(int(pid), None)
    if proc is not None:
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
    try:
        os.waitpid(int(pid), os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _cleanup_server_scratch(pid: int) -> None:
    path = _SERVER_SCRATCH.pop(int(pid), None)
    if path is not None:
        shutil.rmtree(path, ignore_errors=True)


def _cleanup_all_server_scratch() -> None:
    for pid in list(_SERVER_SCRATCH):
        _cleanup_server_scratch(pid)
    for pid in list(_SERVER_PROCS):
        _reap_server_process(pid)


atexit.register(_cleanup_all_server_scratch)


def _safe_error_summary(exc: BaseException) -> str:
    """Return a concise error name/errno without paths, content or secrets."""
    errno = getattr(exc, "errno", None)
    name = exc.__class__.__name__
    return f"{name}: errno={errno}" if errno is not None else name


class _BoundedCapture:
    """Retain only a bounded UTF-8 tail of one stream while counting all bytes."""

    def __init__(self, max_chars: int = MAX_OUTPUT_CHARS) -> None:
        self.max_chars = max_chars
        # UTF-8 can take up to four bytes per character; keep a small margin.
        self.max_bytes = max_chars * 4 + 64
        self._buffer = bytearray()
        self.total_bytes = 0
        self._lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self.total_bytes += len(chunk)
            self._buffer.extend(chunk)
            overflow = len(self._buffer) - self.max_bytes
            if overflow > 0:
                del self._buffer[:overflow]

    def result(self) -> tuple[str, bool, int]:
        with self._lock:
            raw = bytes(self._buffer)
            total = self.total_bytes
        text = raw.decode("utf-8", "replace")
        truncated = total > len(raw) or len(text) > self.max_chars
        if len(text) > self.max_chars:
            text = text[-self.max_chars :]
        return text, truncated, total


def _pump_stream(stream: Any, capture: _BoundedCapture) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", "replace")
            capture.feed(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate a child process group, escalating to SIGKILL, then reap it."""
    pgid: int | None = None
    try:
        pgid = os.getpgid(process.pid)
    except (OSError, ProcessLookupError):
        pgid = None
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass

def is_protected(rel: tuple[str, ...]) -> bool:
    """True for secret files, VCS/build directories and key material."""
    lowered = tuple(part.lower() for part in rel)
    if not lowered:
        return False
    if any(part in SKIP_DIRS for part in lowered):
        return True
    name = lowered[-1]
    if name in PROTECTED_FILES:
        return True
    if name.startswith(".env."):
        return name.rsplit(".", 1)[-1] not in ENV_TEMPLATE_SUFFIXES
    return name.endswith(PROTECTED_SUFFIXES)


def _default_root() -> Path:
    configured = os.environ.get("BRIDGE_WORKSPACE")
    if configured and configured.strip():
        return Path(configured).expanduser()
    # tim-mcp-bridge/src/bridge/workspace.py -> workspace root
    return Path(__file__).resolve().parents[3]


def load_project_config(path: Path, workspace_root: Path) -> dict[str, Any]:
    """Validate an operator project config without creating or changing files."""
    config_path = path.expanduser().resolve()
    workspace_root = Path(workspace_root).expanduser().resolve()
    if not config_path.is_file():
        raise BridgeError(
            f"project config is not a file: {config_path}", "PROJECT_CONFIG_MISSING"
        )
    try:
        if config_path.stat().st_size > MAX_CONFIG_BYTES:
            raise BridgeError(
                f"project config exceeds {MAX_CONFIG_BYTES} bytes",
                "PROJECT_CONFIG_INVALID",
            )
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except BridgeError:
        raise
    except (OSError, ValueError) as exc:
        raise BridgeError(
            f"cannot read project config: {exc}", "PROJECT_CONFIG_INVALID"
        ) from exc
    if not isinstance(data, dict):
        raise BridgeError("project config must be a JSON object", "PROJECT_CONFIG_INVALID")
    unknown = set(data) - {"project_root", "tasks"}
    if unknown:
        raise BridgeError(
            "unsupported project config keys: " + ", ".join(sorted(unknown)),
            "PROJECT_CONFIG_INVALID",
        )
    raw_root = data.get("project_root")
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise BridgeError(
            "project config needs a non-empty project_root string",
            "PROJECT_CONFIG_INVALID",
        )
    root_path = Path(raw_root).expanduser()
    if not root_path.is_absolute():
        root_path = config_path.parent / root_path
    project_root = root_path.resolve()
    if not project_root.is_dir():
        raise BridgeError(
            f"project_root is not a directory: {project_root}", "PROJECT_CONFIG_INVALID"
        )
    if not project_root.is_relative_to(workspace_root):
        raise BridgeError(
            "project_root must resolve inside BRIDGE_WORKSPACE",
            "PROJECT_CONFIG_INVALID",
        )

    tasks_raw = data.get("tasks", {})
    if not isinstance(tasks_raw, dict):
        raise BridgeError("project config tasks must be an object", "PROJECT_CONFIG_INVALID")
    configured: dict[str, dict[str, Any]] = {}
    allowed_task_keys = {"argv", "cwd", "timeout_seconds", "kind", "description"}
    for name, spec in tasks_raw.items():
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise BridgeError(
                "task names must be non-empty strings without outer whitespace",
                "PROJECT_CONFIG_INVALID",
            )
        if not isinstance(spec, dict):
            raise BridgeError(f"task {name!r} must be an object", "PROJECT_CONFIG_INVALID")
        bad_keys = set(spec) - allowed_task_keys
        if bad_keys:
            raise BridgeError(
                f"task {name!r} has unsupported keys: " + ", ".join(sorted(bad_keys)),
                "PROJECT_CONFIG_INVALID",
            )
        argv = spec.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(arg, str) and arg for arg in argv)
        ):
            raise BridgeError(
                f"task {name!r} needs a non-empty argv list of strings",
                "PROJECT_CONFIG_INVALID",
            )
        raw_cwd = spec.get("cwd", ".")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            raise BridgeError(
                f"task {name!r} cwd must be a non-empty string",
                "PROJECT_CONFIG_INVALID",
            )
        cwd_path = Path(raw_cwd).expanduser()
        if not cwd_path.is_absolute():
            cwd_path = project_root / cwd_path
        cwd = cwd_path.resolve()
        if not cwd.is_relative_to(project_root):
            raise BridgeError(
                f"task {name!r} cwd escapes project_root", "PROJECT_CONFIG_INVALID"
            )
        if not cwd.is_dir():
            raise BridgeError(
                f"task {name!r} cwd is not a directory: {cwd}",
                "PROJECT_CONFIG_INVALID",
            )
        timeout = spec.get("timeout_seconds", 120)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            raise BridgeError(
                f"task {name!r} timeout_seconds must be a positive number",
                "PROJECT_CONFIG_INVALID",
            )
        timeout = max(1, min(int(timeout), MAX_TASK_SECONDS))
        kind = spec.get("kind", "configured")
        if not isinstance(kind, str) or not kind.strip():
            raise BridgeError(
                f"task {name!r} kind must be a non-empty string",
                "PROJECT_CONFIG_INVALID",
            )
        description = spec.get("description", "")
        if not isinstance(description, str):
            raise BridgeError(
                f"task {name!r} description must be a string",
                "PROJECT_CONFIG_INVALID",
            )
        configured[name] = {
            "kind": kind,
            "argv": list(argv),
            "cwd": cwd,
            "timeout_seconds": timeout,
            "description": description,
        }
    return {
        "config_path": config_path,
        "project_root": project_root,
        "tasks": configured,
    }


class Workspace:
    """The only thing the bridge tools touch."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        read_only: bool | None = None,
        kill_switch: bool | None = None,
        write_allow: tuple[str, ...] | None = None,
        ide_url: str | None = None,
    ) -> None:
        self.root = Path(root or _default_root()).expanduser().resolve()
        if not self.root.is_dir():
            raise BridgeError(f"workspace root is not a directory: {self.root}", "WORKSPACE_MISSING")
        self.project_root: Path | None = None
        self.project_config_workspace: Path | None = None
        self.config_path: Path | None = None
        self.configured_tasks: dict[str, dict[str, Any]] | None = None
        project_config = (os.environ.get("BRIDGE_PROJECT_CONFIG") or "").strip()
        if project_config:
            self._load_project_config(Path(project_config))
        self.read_only = (
            _truthy(os.environ.get("BRIDGE_READ_ONLY"), True) if read_only is None else read_only
        )
        self.kill_switch = (
            _truthy(os.environ.get("BRIDGE_KILL_SWITCH"), False)
            if kill_switch is None
            else kill_switch
        )
        if write_allow is None:
            if self.configured_tasks is not None:
                # An explicit project config authorizes the selected project root.
                write_allow = ()
            else:
                raw = os.environ.get("BRIDGE_WRITE_ALLOW", "mcp-integration-test")
                write_allow = tuple(part.strip() for part in raw.split(",") if part.strip())
        self.write_allow = tuple(write_allow)
        self.allowed_operations = allowed_operations()
        self.ide_url = (ide_url or os.environ.get("BRIDGE_IDE_URL") or "http://127.0.0.1:8787").rstrip("/")
        data_dir = os.environ.get("BRIDGE_DATA_DIR")
        self.data = Path(data_dir).expanduser().resolve() if data_dir else self.root / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        self.audit_path = self.data / "bridge_audit.jsonl"
        self.runs_path = self.data / "bridge_runs.jsonl"
        self.servers_path = self.data / "bridge_servers.json"
        self.started_at = time.time()
        self.max_task_seconds = MAX_TASK_SECONDS
        self._audit_write_failures = 0
        self._run_log_write_failures = 0
        self._last_audit_error: str | None = None
        self._last_run_log_error: str | None = None
        self._server_timers: dict[int, threading.Timer] = {}

    # -- identity / policy ---------------------------------------------------
    def policy(self) -> dict[str, Any]:
        return {
            "read_only": self.read_only,
            "coding_mode": not self.read_only,
            "kill_switch": self.kill_switch,
            "write_allow": list(self.write_allow),
            "allowed_operations": list(self.allowed_operations),
            "sandbox": sandbox_status(),
            "workspace_root": str(self.root),
            "project_root": str(self.root),
            "project_config": str(self.config_path) if self.config_path else None,
            "ide_url": self.ide_url,
        }

    def _load_project_config(self, path: Path) -> None:
        """Load the operator-owned project root and approved task list."""
        loaded = load_project_config(path, self.root)
        self.project_config_workspace = self.root
        self.project_root = loaded["project_root"]
        self.root = self.project_root
        self.config_path = loaded["config_path"]
        self.configured_tasks = loaded["tasks"]

    def health(self) -> dict[str, Any]:
        """Expose concise degraded health when audit or run-log writes fail."""
        degraded = bool(self._audit_write_failures or self._run_log_write_failures)
        return {
            "status": "degraded" if degraded else "ok",
            "degraded": degraded,
            "audit_write_failures": self._audit_write_failures,
            "run_log_write_failures": self._run_log_write_failures,
            "last_error": self._last_audit_error or self._last_run_log_error,
            "sandbox": sandbox_status(),
        }

    def require_operation(self, operation: str, *, approve: bool, tool: str = "build_run") -> str:
        """Enforce coding-mode named operation policy and approval."""
        return require_operation(self, operation, approve=approve, tool=tool)

    def _sandbox_write_paths(self) -> list[Path]:
        if not self.write_allow:
            return [self.root] if not self.read_only else []
        paths: list[Path] = []
        for name in self.write_allow:
            candidate = (self.root / name).resolve()
            if candidate.is_relative_to(self.root) and candidate.exists() and candidate not in paths:
                paths.append(candidate)
        return paths

    def _rotate_log_if_needed(self, path: Path, incoming_bytes: int) -> None:
        """Rotate an existing regular log file to a preserved backup before append."""
        if not path.exists() or not path.is_file():
            return
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size == 0 or size + incoming_bytes <= _log_max_bytes():
            return
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup = path.with_name(f"{path.name}.{stamp}")
        counter = 1
        while backup.exists():
            backup = path.with_name(f"{path.name}.{stamp}.{counter}")
            counter += 1
        os.replace(path, backup)

    def _write_log_record(self, path: Path, record: dict[str, Any]) -> tuple[bool, str | None]:
        line = json.dumps(record, sort_keys=True) + "\n"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_log_if_needed(path, len(line.encode("utf-8")))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
            return True, None
        except OSError as exc:
            return False, _safe_error_summary(exc)

    def _audit(self, tool: str, verdict: str, details: dict[str, Any] | None = None) -> None:
        record = {
            "at": utc_now(),
            "tool": tool,
            "verdict": verdict,
            "details": details or {},
            "pid": os.getpid(),
        }
        ok, error = self._write_log_record(self.audit_path, record)
        if not ok:
            self._audit_write_failures += 1
            self._last_audit_error = error

    def _require_live(self, tool: str, *, write: bool) -> None:
        if self.kill_switch:
            self._audit(tool, "DENY", {"code": "KILL_SWITCH"})
            raise BridgeError("bridge kill switch is engaged; nothing was run", "KILL_SWITCH")
        if write and self.read_only:
            self._audit(tool, "DENY", {"code": "READ_ONLY"})
            raise BridgeError(
                "the bridge is in read-only mode; start it with BRIDGE_READ_ONLY=false to write",
                "READ_ONLY",
            )

    def _require_approval(self, tool: str, approve: bool, target: str, **context: Any) -> None:
        if not approve:
            grant_result: dict[str, Any] = {"allowed": False}
            try:
                from .grants import GrantManager

                project = context.get("project")
                if not project:
                    parts = [part for part in str(target).split("/") if part and part != "."]
                    project = parts[0] if parts else "."
                grant_result = GrantManager(self).authorize_or_error(
                    tool,
                    target,
                    project=str(project),
                    operation=context.get("operation"),
                    plan_id=context.get("plan_id"),
                    plan_fingerprint=context.get("plan_fingerprint"),
                    patch_id=context.get("patch_id"),
                    task_id=context.get("task_id"),
                    required_seconds=context.get("required_seconds"),
                )
            except Exception:  # noqa: BLE001 - grants fail closed
                grant_result = {"allowed": False, "code": "GRANT_MALFORMED"}
            if grant_result.get("allowed"):
                self._audit(
                    tool,
                    "ALLOW",
                    {
                        "target": target,
                        "grant_id": grant_result.get("grant_id"),
                        "approval_source": "operator-grant",
                    },
                )
                return
            details: dict[str, Any] = {"code": "APPROVAL_REQUIRED", "target": target}
            if grant_result.get("code"):
                details["grant_code"] = grant_result.get("code")
            self._audit(tool, "DENY", details)
            raise BridgeError(
                f"{tool} changes the machine; repeat the call with approve=true to allow {target}",
                "APPROVAL_REQUIRED",
            )
        self._audit(tool, "ALLOW", {"target": target, "approval_source": "caller"})

    # -- path scoping --------------------------------------------------------
    def resolve(self, raw: str | None) -> Path:
        """Resolve ``raw`` inside the workspace root, or refuse."""
        if raw is None or not str(raw).strip():
            return self.root
        text = str(raw)
        if "\x00" in text:
            raise BridgeError("path contains a NUL byte", "PATH_DENIED")
        candidate = Path(text).expanduser()
        target = candidate if candidate.is_absolute() else self.root / candidate
        resolved = target.resolve()
        if not resolved.is_relative_to(self.root):
            raise BridgeError("path escapes the workspace root", "PATH_DENIED")
        if self.config_path is not None and resolved == self.config_path:
            raise BridgeError("path is protected (operator project config)", "PATH_DENIED")
        rel = resolved.relative_to(self.root).parts
        if is_protected(rel):
            raise BridgeError("path is protected (secret or VCS/build directory)", "PATH_DENIED")
        return resolved

    def relative(self, path: Path) -> str:
        rel = path.relative_to(self.root)
        return "." if str(rel) == "." else rel.as_posix()

    def _require_write_scope(self, tool: str, path: Path, approve: bool, **context: Any) -> None:
        self._require_live(tool, write=True)
        rel = path.relative_to(self.root).parts
        if not rel:
            raise BridgeError("refusing to write the workspace root", "PATH_DENIED")
        if self.write_allow and rel[0] not in self.write_allow:
            self._audit(tool, "DENY", {"code": "WRITE_SCOPE", "path": str(rel[0])})
            raise BridgeError(
                "writes are limited to: " + ", ".join(self.write_allow),
                "WRITE_SCOPE",
            )
        self._require_approval(tool, approve, self.relative(path), project=rel[0], **context)

    # -- read-only tools -----------------------------------------------------
    def read_file(
        self,
        path: str,
        offset: int = 0,
        max_bytes: int | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        max_lines: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Read a UTF-8 text file in bounded pages with an exact full-file hash.

        Small files keep the original response shape (full content, sha256 of
        the whole file, truncated=false). Large files are paginated by byte
        offset or line range; ``sha256``/``full_sha256`` always identify the
        complete file, while ``segment_sha256`` identifies the returned page.
        """
        self._require_live("ide_read_file", write=False)
        target = self.resolve(path)
        if not target.is_file():
            raise BridgeError(f"not a file: {self.relative(target)}", "NOT_A_FILE")
        size = target.stat().st_size
        rel = self.relative(target)

        cursor_offset: int | None = None
        cursor_line: int | None = None
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.strip():
                raise BridgeError("cursor must be a non-empty string", "INVALID_ARGUMENT")
            raw_cursor = cursor.strip()
            if raw_cursor.startswith("bytes:"):
                try:
                    cursor_offset = int(raw_cursor.split(":", 1)[1])
                except ValueError:
                    raise BridgeError("invalid byte cursor", "INVALID_ARGUMENT") from None
            elif raw_cursor.startswith("line:"):
                try:
                    cursor_line = int(raw_cursor.split(":", 1)[1])
                except ValueError:
                    raise BridgeError("invalid line cursor", "INVALID_ARGUMENT") from None
            else:
                raise BridgeError("cursor must look like bytes:<n> or line:<n>", "INVALID_ARGUMENT")

        line_mode = any(value is not None for value in (start_line, end_line, max_lines, cursor_line))
        if line_mode and (offset or cursor_offset):
            raise BridgeError(
                "use either a byte offset/cursor or a line range, not both",
                "INVALID_ARGUMENT",
            )
        if offset is None or not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise BridgeError("offset must be a non-negative integer", "INVALID_ARGUMENT")
        if cursor_offset is not None:
            if cursor_offset < 0:
                raise BridgeError("cursor offset must be non-negative", "INVALID_ARGUMENT")
            offset = cursor_offset
        if offset > size:
            raise BridgeError(
                f"offset {offset} is past the end of {rel} ({size} bytes)",
                "INVALID_ARGUMENT",
            )
        byte_limit = _clamp_int(max_bytes, 1, MAX_READ_BYTES, MAX_READ_BYTES)
        full_sha = _sha256_file(target)

        start_off = 0
        end_off = size
        requested_start_line: int | None = None
        requested_end_line: int | None = None
        if line_mode:
            start_line_value = start_line if start_line is not None else cursor_line
            if start_line_value is None:
                start_line_value = 1
            if not isinstance(start_line_value, int) or isinstance(start_line_value, bool) or start_line_value < 1:
                raise BridgeError("start_line must be a positive integer", "INVALID_ARGUMENT")
            if end_line is not None and (
                not isinstance(end_line, int) or isinstance(end_line, bool) or end_line < 1
            ):
                raise BridgeError("end_line must be a positive integer", "INVALID_ARGUMENT")
            if end_line is not None and end_line < start_line_value:
                raise BridgeError("end_line must not be before start_line", "INVALID_ARGUMENT")
            requested_start_line = start_line_value
            requested_end_line = end_line
            with target.open("rb") as handle:
                line_no = 0
                while line_no < start_line_value - 1:
                    line = handle.readline()
                    if not line:
                        break
                    line_no += 1
                start_off = handle.tell()
                if start_line_value > 1 and line_no < start_line_value - 1:
                    start_off = size
                if end_line is not None:
                    while line_no < end_line:
                        line = handle.readline()
                        if not line:
                            break
                        line_no += 1
                    end_off = handle.tell()
                else:
                    line_cap = _clamp_int(max_lines, 1, MAX_READ_LINES, DEFAULT_READ_LINES)
                    while line_no < start_line_value - 1 + line_cap:
                        line = handle.readline()
                        if not line:
                            break
                        line_no += 1
                    end_off = handle.tell()
            with target.open("rb") as handle:
                handle.seek(start_off)
                available = max(0, end_off - start_off)
                blob = handle.read(min(byte_limit, available))
        else:
            start_off = offset
            with target.open("rb") as handle:
                handle.seek(offset)
                blob = handle.read(min(byte_limit, max(0, size - offset)))

        try:
            text, consumed = _decode_utf8_segment(blob, offset=start_off)
        except BridgeError as exc:
            if exc.code == "BINARY_FILE":
                raise BridgeError(
                    f"{rel} is not UTF-8 text (binary file, {size} bytes)",
                    "BINARY_FILE",
                ) from None
            raise
        segment_end = start_off + consumed
        has_more = segment_end < size
        truncated = not (start_off == 0 and segment_end == size)
        next_offset = segment_end if has_more else None
        next_cursor = f"bytes:{next_offset}" if next_offset is not None else None
        first_line = 1
        if line_mode:
            first_line = requested_start_line or 1
        elif start_off:
            # Count newlines in the skipped prefix with bounded streaming.
            newline_count = 0
            with target.open("rb") as handle:
                remaining = start_off
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    newline_count += chunk.count(b"\n")
                    remaining -= len(chunk)
            first_line = newline_count + 1
        segment_lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        last_line = first_line + segment_lines - 1 if segment_lines else first_line
        total_lines = 0
        with target.open("rb") as handle:
            last_byte = b""
            for chunk in iter(lambda: handle.read(65536), b""):
                total_lines += chunk.count(b"\n")
                last_byte = chunk[-1:]
        if size and last_byte != b"\n":
            total_lines += 1
        next_start_line = None
        if has_more:
            next_start_line = last_line + (1 if text.endswith("\n") else 0)
            if not text.endswith("\n") and segment_lines:
                next_start_line = last_line
        result = {
            "path": rel,
            "absolute_path": str(target),
            "bytes": size,
            "lines": segment_lines,
            "total_lines": total_lines,
            "sha256": full_sha,
            "full_sha256": full_sha,
            "segment_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "truncated": truncated,
            "content": text,
            "encoding": "utf-8",
            "file_identity": "full-file-sha256",
            "segment_identity": "segment-sha256",
            "range": {
                "start_offset": start_off,
                "end_offset": segment_end,
                "start_line": first_line,
                "end_line": last_line,
                "requested_start_line": requested_start_line,
                "requested_end_line": requested_end_line,
                "max_bytes": byte_limit,
            },
            "has_more": has_more,
            "next_offset": next_offset,
            "next_cursor": next_cursor,
            "next_start_line": next_start_line,
            "read_at": utc_now(),
        }
        self._audit(
            "ide_read_file",
            "ALLOW",
            {"path": rel, "bytes": size, "range": [start_off, segment_end], "truncated": truncated},
        )
        return result

    def list_files(self, directory: str | None = None, depth: int = 1) -> dict[str, Any]:
        self._require_live("ide_list_files", write=False)
        base = self.resolve(directory)
        if not base.is_dir():
            raise BridgeError(f"not a directory: {self.relative(base)}", "NOT_A_DIRECTORY")
        limit = max(0, min(int(depth), MAX_TREE_DEPTH))
        entries: list[dict[str, Any]] = []
        queue: list[tuple[Path, int]] = [(base, 0)]
        while queue and len(entries) < MAX_TREE_ENTRIES:
            current, level = queue.pop(0)
            try:
                children = sorted(current.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
            except OSError as exc:
                entries.append({"path": self.relative(current), "error": str(exc)[:200]})
                continue
            for child in children:
                rel_parts = child.relative_to(self.root).parts
                if child.is_dir() and child.name.lower() in SKIP_DIRS:
                    entries.append({"path": self.relative(child), "type": "dir", "skipped": True})
                    continue
                if child.is_file() and is_protected(rel_parts):
                    entries.append({"path": self.relative(child), "type": "file", "skipped": True})
                    continue
                if child.is_dir():
                    entries.append({"path": self.relative(child), "type": "dir"})
                    if level < limit:
                        queue.append((child, level + 1))
                else:
                    try:
                        size = child.stat().st_size
                    except OSError:
                        size = None
                    entries.append({"path": self.relative(child), "type": "file", "bytes": size})
        return {
            "directory": self.relative(base),
            "depth": limit,
            "count": len(entries),
            "truncated": len(entries) >= MAX_TREE_ENTRIES,
            "entries": entries,
        }

    def list_projects(self) -> dict[str, Any]:
        self._require_live("ide_list_projects", write=False)
        projects: list[dict[str, Any]] = []
        for child in sorted(self.root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith(".") or child.name.lower() in SKIP_DIRS:
                continue
            markers = [marker for marker in PROJECT_MARKERS if (child / marker).exists()]
            if not markers:
                continue
            kind = "unknown"
            if "package.json" in markers and "electron.vite.config.ts" in _names(child):
                kind = "electron"
            elif "package.json" in markers:
                kind = "node"
            elif "pyproject.toml" in markers:
                kind = "python"
            elif "Cargo.toml" in markers:
                kind = "rust"
            elif "go.mod" in markers:
                kind = "go"
            elif "CMakeLists.txt" in markers:
                kind = "native"
            elif "index.html" in markers:
                kind = "static-web"
            projects.append(
                {
                    "name": child.name,
                    "path": child.name,
                    "kind": kind,
                    "markers": markers,
                    "git": (child / ".git").exists(),
                    "last_modified": datetime.fromtimestamp(
                        child.stat().st_mtime, UTC
                    ).isoformat(timespec="seconds"),
                }
            )
        return {
            "workspace": str(self.root),
            "count": len(projects),
            "projects": projects,
        }

    def system_status(self) -> dict[str, Any]:
        self._require_live("system_status", write=False)
        load = os.getloadavg() if hasattr(os, "getloadavg") else (None, None, None)
        usage = shutil.disk_usage(self.root)
        memory: dict[str, Any] = {}
        try:
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                key, _, rest = line.partition(":")
                value = rest.strip().split(" ")[0]
                if value.isdigit():
                    info[key] = int(value)
            total, available = info.get("MemTotal"), info.get("MemAvailable")
            if total and available:
                memory = {
                    "total_mb": round(total / 1024),
                    "available_mb": round(available / 1024),
                    "used_percent": round(100 * (total - available) / total, 1),
                }
        except OSError:
            memory = {}
        return {
            "os": platform.platform(),
            "distribution": _distribution(),
            "kernel": platform.release(),
            "machine": platform.machine(),
            "hostname": platform.node(),
            "user": os.environ.get("USER") or os.environ.get("LOGNAME"),
            "python": platform.python_version(),
            "python_executable": sys.executable,
            "node": _first_line(["node", "--version"]),
            "git": _first_line(["git", "--version"]),
            "workspace_root": str(self.root),
            "disk": {
                "total_gb": round(usage.total / 1024**3, 1),
                "free_gb": round(usage.free / 1024**3, 1),
                "used_percent": round(100 * usage.used / usage.total, 1),
            },
            "memory": memory,
            "load": {"1m": load[0], "5m": load[1], "15m": load[2]},
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "policy": self.policy(),
            "observed_at": utc_now(),
        }

    def ide_status(self) -> dict[str, Any]:
        self._require_live("ide_status", write=False)
        result: dict[str, Any] = {"url": self.ide_url, "reachable": False}
        payload, error = self._http_json(f"{self.ide_url}/api/health", timeout=2.5)
        if payload is None:
            result["error"] = error
            result["hint"] = "start it with ./scripts/run_ide.sh (127.0.0.1:8787)"
            return result
        result.update(
            {
                "reachable": True,
                "version": payload.get("version"),
                "mode": payload.get("mode"),
                "simulated": payload.get("simulated"),
                "policy": payload.get("policy"),
                "bridge": payload.get("bridge"),
                "features": payload.get("features"),
                "repo_root": payload.get("repo_root"),
            }
        )
        return result

    def service_status(self, service_id: str) -> dict[str, Any]:
        """Probe a loopback service; refuse anything that is not loopback."""
        self._require_live("service_status", write=False)
        raw = str(service_id or "").strip()
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"}:
            return {
                "service_id": raw,
                "status": "rejected",
                "source": "policy",
                "reason": "only http(s) loopback services can be probed",
            }
        if host not in LOOPBACK_HOSTS:
            self._audit("service_status", "DENY", {"code": "NON_LOOPBACK", "host": host})
            return {
                "service_id": raw,
                "status": "rejected",
                "source": "policy",
                "reason": "only loopback hosts are allowed",
            }
        payload, error = self._http_json(raw, timeout=2.5)
        if payload is None:
            return {
                "service_id": raw,
                "status": "unreachable",
                "source": "network",
                "error": error,
                "observed_at": utc_now(),
            }
        return {
            "service_id": raw,
            "status": "ok",
            "source": "network",
            "http_status": 200,
            "payload": payload,
            "observed_at": utc_now(),
        }

    def lm_studio_models(self) -> dict[str, Any]:
        self._require_live("lm_studio_models", write=False)
        base = os.environ.get("BRIDGE_LM_STUDIO_URL", "http://127.0.0.1:1234/v1").rstrip("/")
        payload, error = self._http_json(f"{base}/models", timeout=2.5)
        if payload is None:
            return {"base_url": base, "status": "unavailable", "error": error}
        models = [
            item.get("id")
            for item in payload.get("data", [])
            if isinstance(item, dict) and item.get("id")
        ]
        return {"base_url": base, "status": "ok", "count": len(models), "models": models}

    def git_status(self, project: str | None = None) -> dict[str, Any]:
        self._require_live("ide_git_status", write=False)
        cwd = self.resolve(project)
        if not (cwd / ".git").exists():
            raise BridgeError(f"{self.relative(cwd)} is not a git repository", "NOT_A_REPO")
        status = self._git(["status", "--porcelain=v1", "--branch"], cwd)
        files = [line for line in status.splitlines() if line.strip()]
        head = files[0] if files and files[0].startswith("##") else None
        return {
            "project": self.relative(cwd),
            "branch": head[3:] if head else None,
            "clean": len(files) - (1 if head else 0) == 0,
            "changed": len(files) - (1 if head else 0),
            "entries": files[1:] if head else files,
            "observed_at": utc_now(),
        }

    def git_diff(self, project: str | None = None, path: str | None = None) -> dict[str, Any]:
        self._require_live("ide_git_diff", write=False)
        cwd = self.resolve(project)
        if not (cwd / ".git").exists():
            raise BridgeError(f"{self.relative(cwd)} is not a git repository", "NOT_A_REPO")
        args = ["diff", "--no-color", "--stat", "--patch"]
        if path:
            args += ["--", self.relative(self.resolve(Path(project or ".") / path))]
        diff = self._git(args, cwd)
        truncated = len(diff) > MAX_OUTPUT_CHARS
        return {
            "project": self.relative(cwd),
            "bytes": len(diff),
            "truncated": truncated,
            "diff": diff[:MAX_OUTPUT_CHARS],
            "observed_at": utc_now(),
        }

    def list_tasks(self, project: str | None = None) -> dict[str, Any]:
        self._require_live("ide_list_tasks", write=False)
        base = self.resolve(project)
        if not base.is_dir():
            raise BridgeError(f"not a directory: {self.relative(base)}", "NOT_A_DIRECTORY")
        tasks = self._discover(base)
        return {
            "project": self.relative(base),
            "count": len(tasks),
            "tasks": [
                {
                    "name": name,
                    "kind": spec["kind"],
                    "command": " ".join(shlex.quote(a) for a in spec["argv"]),
                    "cwd": self.relative(Path(spec.get("cwd", base))),
                    "timeout_seconds": spec.get("timeout_seconds"),
                }
                for name, spec in sorted(tasks.items())
            ],
        }

    def read_output(self, run_id: str) -> dict[str, Any]:
        self._require_live("ide_read_output", write=False)
        wanted = str(run_id or "").strip()
        if not wanted:
            raise BridgeError("run_id is required", "INVALID_ARGUMENT")
        for line in reversed(self._read_lines(self.runs_path)):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("run_id") != wanted:
                continue
            if record.get("kind") == "server":
                log_path = self.data / "servers" / f"{wanted}.log"
                tail = _read_tail(log_path, MAX_OUTPUT_CHARS)
                record = dict(record)
                record["log"] = tail
            return record
        raise BridgeError(f"unknown run_id: {wanted}", "RUN_NOT_FOUND")

    # -- write / execute tools ----------------------------------------------
    def _ensure_parent_dirs(self, target: Path) -> None:
        """Create missing parents one at a time and re-check every created path."""
        missing: list[Path] = []
        current = target.parent
        while not current.exists():
            if current.is_symlink():
                raise BridgeError("parent path contains a broken symlink", "PATH_DENIED")
            missing.append(current)
            if current == self.root or current.parent == current:
                break
            current = current.parent
        if not current.is_dir():
            raise BridgeError(
                f"parent is not a directory: {self.relative(current)}", "NOT_A_DIRECTORY"
            )
        resolved_current = current.resolve()
        if not resolved_current.is_relative_to(self.root):
            raise BridgeError(
                "parent directory escapes the authorized project root", "PATH_DENIED"
            )
        for directory in reversed(missing):
            try:
                directory.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise BridgeError(f"cannot create parent directory: {exc}", "WRITE_FAILED") from exc
            resolved = directory.resolve()
            if not resolved.is_relative_to(self.root):
                raise BridgeError(
                    "parent directory escapes the authorized project root", "PATH_DENIED"
                )
            if not resolved.is_dir():
                raise BridgeError(
                    f"parent is not a directory: {self.relative(resolved)}", "NOT_A_DIRECTORY"
                )
            if is_protected(resolved.relative_to(self.root).parts):
                raise BridgeError(
                    "path is protected (secret or VCS/build directory)", "PATH_DENIED"
                )

    def write_file(self, path: str, content: str, *, approve: bool) -> dict[str, Any]:
        target = self.resolve(path)
        self._require_write_scope("ide_write_file", target, approve)
        blob = str(content).encode("utf-8")
        if len(blob) > MAX_WRITE_BYTES:
            raise BridgeError(f"content exceeds {MAX_WRITE_BYTES} bytes", "TOO_LARGE")
        if target.exists() and target.is_dir():
            raise BridgeError(f"{self.relative(target)} is a directory", "IS_A_DIRECTORY")
        self._ensure_parent_dirs(target)
        target = self.resolve(self.relative(target))
        if target.exists() and target.is_dir():
            raise BridgeError(f"{self.relative(target)} is a directory", "IS_A_DIRECTORY")
        created = not target.exists()
        before = target.read_text(encoding="utf-8", errors="replace") if not created else ""
        tmp_name: str | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=".bridge-", suffix=".tmp"
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            if not created:
                try:
                    os.chmod(tmp_name, stat.S_IMODE(target.stat().st_mode))
                except OSError:
                    pass
            os.replace(tmp_name, target)
            tmp_name = None
        except OSError as exc:
            raise BridgeError(f"write failed: {exc}", "WRITE_FAILED") from exc
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        self._audit(
            "ide_write_file",
            "ALLOW",
            {"path": self.relative(target), "bytes": len(blob), "created": created},
        )
        return {
            "status": "written",
            "success": True,
            "path": self.relative(target),
            "project_root": str(self.root),
            "absolute_path": str(target),
            "bytes": len(blob),
            "created": created,
            "sha256": hashlib.sha256(blob).hexdigest(),
            "lines_before": before.count("\n"),
            "lines_after": str(content).count("\n"),
            "written_at": utc_now(),
        }

    def run_task(
        self,
        *,
        project: str | None,
        task: str,
        approve: bool,
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        cwd = self.resolve(project)
        if not cwd.is_dir():
            raise BridgeError(f"not a directory: {self.relative(cwd)}", "NOT_A_DIRECTORY")
        self._require_live("ide_run_task", write=True)
        tasks = self._discover(cwd)
        if task not in tasks:
            raise BridgeError(
                f"unknown task {task!r}; available: " + (", ".join(sorted(tasks)) or "none"),
                "TASK_NOT_FOUND",
            )
        spec = tasks[task]
        task_cwd = Path(spec.get("cwd", cwd)).resolve()
        if not task_cwd.is_relative_to(self.root):
            raise BridgeError(
                "task working directory escapes the authorized project root", "PATH_DENIED"
            )
        if not task_cwd.is_dir():
            raise BridgeError(
                f"task working directory is not a directory: {self.relative(task_cwd)}",
                "NOT_A_DIRECTORY",
            )
        self._require_write_scope("ide_run_task", task_cwd / "placeholder", approve)
        budget = max(1, min(int(timeout_seconds or 120), self.max_task_seconds))
        configured_timeout = spec.get("timeout_seconds")
        if configured_timeout:
            budget = min(budget, int(configured_timeout))
        record = self._execute(
            spec["argv"],
            cwd=task_cwd,
            timeout=budget,
            label=f"{self.relative(task_cwd)}:{task}",
            tool="ide_run_task",
            kind="task",
            task=task,
        )
        record["ok"] = record["status"] == "completed" and record["exit_code"] == 0
        return record

    def start_server(
        self,
        *,
        project: str | None,
        task: str,
        approve: bool,
        port: int | None = None,
    ) -> dict[str, Any]:
        cwd = self.resolve(project)
        if not cwd.is_dir():
            raise BridgeError(f"not a directory: {self.relative(cwd)}", "NOT_A_DIRECTORY")
        self._require_live("ide_start_server", write=True)
        self._require_write_scope("ide_start_server", cwd / "placeholder", approve)
        tasks = self._discover(cwd)
        if task not in tasks:
            raise BridgeError(
                f"unknown task {task!r}; available: " + (", ".join(sorted(tasks)) or "none"),
                "TASK_NOT_FOUND",
            )
        spec = tasks[task]
        task_cwd = Path(spec.get("cwd", cwd)).resolve()
        if not task_cwd.is_relative_to(self.root) or not task_cwd.is_dir():
            raise BridgeError(
                "task working directory escapes the authorized project root", "PATH_DENIED"
            )
        validated_port: int | None = None
        if port is not None:
            try:
                validated_port = int(port)
            except (TypeError, ValueError):
                raise BridgeError("port must be an integer", "INVALID_ARGUMENT") from None
            if not 0 <= validated_port <= 65535:
                raise BridgeError("port must be between 0 and 65535", "INVALID_ARGUMENT")
        try:
            sandbox_cmd = prepare_command(
                spec["argv"],
                workspace_root=self.root,
                cwd=task_cwd,
                write_paths=self._sandbox_write_paths(),
                env=self._child_env(),
                allow_unisolated=False,
                allow_network=True,
            )
        except SandboxError as exc:
            raise BridgeError(
                f"cannot run server without isolation: {exc.message}", exc.code
            ) from exc
        run_id = f"run-{int(time.time())}-{os.urandom(3).hex()}"
        logs = self.data / "servers"
        logs.mkdir(parents=True, exist_ok=True)
        log_path = logs / f"{run_id}.log"
        handle = log_path.open("wb")
        try:
            process = subprocess.Popen(  # noqa: S603 - argv comes from operator config or task discovery
                sandbox_cmd.argv,
                cwd=str(task_cwd),
                env=sandbox_cmd.env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            sandbox_cmd.cleanup()
            raise BridgeError(
                f"cannot start server task: {exc.__class__.__name__}", "SERVER_START_FAILED"
            ) from exc
        finally:
            handle.close()
        _SERVER_PROCS[process.pid] = process
        if sandbox_cmd.scratch_dir is not None:
            _SERVER_SCRATCH[process.pid] = sandbox_cmd.scratch_dir
        record = {
            "run_id": run_id,
            "kind": "server",
            "task": task,
            "label": f"{self.relative(task_cwd)}:{task}",
            "command": spec["argv"],
            "cwd": self.relative(task_cwd),
            "pid": process.pid,
            "port": validated_port if validated_port else None,
            "log_path": str(log_path),
            "started_at": utc_now(),
            "sandbox": {
                "backend": sandbox_cmd.backend,
                "isolated": sandbox_cmd.isolated,
                "network": sandbox_cmd.network,
            },
        }
        self._append(self.runs_path, record)
        servers = self._read_servers()
        servers.append(record)
        self._write_servers(servers)
        self._audit("ide_start_server", "ALLOW", {"run_id": run_id, "pid": process.pid})
        time.sleep(0.4)
        alive = process.poll() is None
        if alive:
            timer = threading.Timer(
                _server_max_seconds(), self._expire_server, args=(process.pid, run_id)
            )
            timer.daemon = True
            self._server_timers[process.pid] = timer
            timer.start()
        else:
            _cleanup_server_scratch(process.pid)
            _reap_server_process(process.pid)
        return {
            **record,
            "status": "started" if alive else "exited",
            "exit_code": None if alive else process.returncode,
        }

    def _expire_server(self, pid: int, run_id: str) -> None:
        """Stop a server that reached BRIDGE_SERVER_MAX_SECONDS."""
        self._server_timers.pop(int(pid), None)
        servers = self._read_servers()
        if any(int(item.get("pid", -1)) == int(pid) for item in servers):
            try:
                process_group = os.getpgid(int(pid))
            except ProcessLookupError:
                process_group = None
            if process_group == int(pid):
                try:
                    os.killpg(process_group, signal.SIGTERM)
                except OSError:
                    pass
                time.sleep(0.5)
                try:
                    os.killpg(process_group, signal.SIGKILL)
                except OSError:
                    pass
            self._write_servers(
                [item for item in servers if int(item.get("pid", -1)) != int(pid)]
            )
            self._audit(
                "ide_start_server",
                "ALLOW",
                {"pid": int(pid), "run_id": run_id, "reason": "max_lifetime"},
            )
        _reap_server_process(int(pid))
        _cleanup_server_scratch(int(pid))

    def stop_server(self, *, pid: int, approve: bool) -> dict[str, Any]:
        self._require_live("ide_stop_server", write=True)
        self._require_approval("ide_stop_server", approve, f"pid {pid}")
        if pid in {os.getpid(), os.getppid()}:
            raise BridgeError("refusing to stop the bridge itself", "PID_DENIED")
        servers = self._read_servers()
        match = next((item for item in servers if int(item.get("pid", -1)) == int(pid)), None)
        if match is None:
            raise BridgeError(
                f"pid {pid} was not started by this bridge; refusing to signal it",
                "PID_NOT_TRACKED",
            )
        timer = self._server_timers.pop(int(pid), None)
        if timer is not None:
            timer.cancel()
        try:
            process_group = os.getpgid(int(pid))
        except ProcessLookupError:
            self._write_servers(
                [item for item in servers if int(item.get("pid", -1)) != int(pid)]
            )
            _reap_server_process(int(pid))
            _cleanup_server_scratch(int(pid))
            return {"pid": pid, "status": "already_stopped", "observed_at": utc_now()}
        if process_group != int(pid):
            raise BridgeError("refusing to signal a process group it does not own", "PID_DENIED")
        os.killpg(process_group, signal.SIGTERM)
        for _ in range(50):
            proc = _SERVER_PROCS.get(int(pid))
            if proc is not None:
                if proc.poll() is not None:
                    break
            else:
                try:
                    os.kill(int(pid), 0)
                except ProcessLookupError:
                    break
            time.sleep(0.1)
        else:
            os.killpg(process_group, signal.SIGKILL)
        self._write_servers([item for item in servers if int(item.get("pid", -1)) != int(pid)])
        _reap_server_process(int(pid))
        _cleanup_server_scratch(int(pid))
        self._audit("ide_stop_server", "ALLOW", {"pid": pid})
        return {"pid": pid, "status": "stopped", "observed_at": utc_now()}

    # -- internals -----------------------------------------------------------
    def _child_env(self) -> dict[str, str]:
        env = safe_child_env()
        env["BRIDGE_MODE"] = "live"
        return env

    def _discover(self, base: Path) -> dict[str, dict[str, Any]]:
        if self.configured_tasks is not None:
            return {name: dict(spec) for name, spec in self.configured_tasks.items()}
        tasks: dict[str, dict[str, Any]] = {}
        package = base / "package.json"
        if package.is_file():
            try:
                manifest = json.loads(package.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                manifest = {}
            for name, body in sorted((manifest.get("scripts") or {}).items()):
                if isinstance(body, str) and name:
                    tasks[f"npm:{name}"] = {
                        "kind": "npm",
                        "argv": ["npm", "run", name],
                        "description": body[:200],
                    }
        makefile = base / "Makefile"
        if makefile.is_file():
            try:
                text = makefile.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            for line in text.splitlines():
                match = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*):(?!=)", line)
                if match:
                    target = match.group(1)
                    tasks[f"make:{target}"] = {"kind": "make", "argv": ["make", target]}
        if any((base / name).is_dir() for name in ("tests", "test")) or (
            base / "pyproject.toml"
        ).is_file():
            tasks["pytest"] = {"kind": "python", "argv": [*self._python(base), "-m", "pytest", "-q"]}
        if (base / "pyproject.toml").is_file():
            tasks["compile"] = {
                "kind": "python",
                "argv": [*self._python(base), "-m", "compileall", "-q", "."],
            }
        scripts_dir = base / "scripts"
        if scripts_dir.is_dir():
            for script in sorted(scripts_dir.glob("*.sh"))[:20]:
                tasks[f"script:{script.stem}"] = {"kind": "script", "argv": ["bash", script.name]}
        return tasks

    def _python(self, base: Path) -> list[str]:
        for candidate in (base / ".venv" / "bin" / "python", self.root / ".venv" / "bin" / "python"):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return [str(candidate)]
        return [sys.executable or "python3"]

    def _execute(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout: int,
        label: str,
        tool: str,
        kind: str,
        task: str | None = None,
    ) -> dict[str, Any]:
        run_id = f"run-{int(time.time())}-{os.urandom(3).hex()}"
        started = time.perf_counter()
        status = "completed"
        timed_out = False
        exit_code: int | None = None
        out_capture = _BoundedCapture(MAX_OUTPUT_CHARS)
        err_capture = _BoundedCapture(MAX_OUTPUT_CHARS)
        process: subprocess.Popen[bytes] | None = None
        sandbox_cmd: Any | None = None
        sandbox_info: dict[str, Any] = {"backend": "none", "isolated": False, "network": "host"}
        threads: list[threading.Thread] = []
        try:
            executable = Path(argv[0]) if argv else None
            if executable is None or not (
                (executable.is_file() and os.access(executable, os.X_OK))
                or shutil.which(str(argv[0]))
            ):
                raise FileNotFoundError(f"command not found: {argv[0] if argv else ''}")
            try:
                sandbox_cmd = prepare_command(
                    argv,
                    workspace_root=self.root,
                    cwd=cwd,
                    write_paths=self._sandbox_write_paths(),
                    env=self._child_env(),
                    allow_unisolated=False,
                )
            except SandboxError as exc:
                raise BridgeError(
                    f"cannot run task without isolation: {exc.message}",
                    exc.code,
                ) from exc
            sandbox_info = {
                "backend": sandbox_cmd.backend,
                "isolated": sandbox_cmd.isolated,
                "network": sandbox_cmd.network,
            }
            process = subprocess.Popen(  # noqa: S603 - argv comes from task discovery
                sandbox_cmd.argv,
                cwd=str(cwd),
                env=sandbox_cmd.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
            )
            for stream, capture, name in (
                (process.stdout, out_capture, "stdout"),
                (process.stderr, err_capture, "stderr"),
            ):
                thread = threading.Thread(
                    target=_pump_stream,
                    args=(stream, capture),
                    name=f"bridge-{kind}-{name}-{run_id}",
                    daemon=True,
                )
                thread.start()
                threads.append(thread)
            try:
                exit_code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                status = "timed_out"
                exit_code = None
                _terminate_process_group(process)
        except FileNotFoundError as exc:
            status = "command_missing"
            err_capture.feed(str(exc).encode("utf-8", "replace"))
        finally:
            for thread in threads:
                thread.join(timeout=2.0)
            if process is not None:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            if sandbox_cmd is not None:
                sandbox_cmd.cleanup()
        stdout, stdout_truncated, stdout_bytes = out_capture.result()
        stderr, stderr_truncated, stderr_bytes = err_capture.result()
        if status == "command_missing":
            stderr = stderr[-MAX_OUTPUT_CHARS:]
        truncated = bool(stdout_truncated or stderr_truncated)
        nonzero_exit = bool(exit_code not in (0, None))
        outcome = (
            "timed_out"
            if timed_out
            else "command_missing"
            if status == "command_missing"
            else "nonzero_exit"
            if nonzero_exit
            else "ok"
        )
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        record = {
            "run_id": run_id,
            "kind": kind,
            "label": label,
            "task": task,
            "command": argv,
            "cwd": self.relative(cwd),
            "status": status,
            "outcome": outcome,
            "exit_code": exit_code,
            "nonzero_exit": nonzero_exit,
            "timed_out": timed_out,
            "truncated": truncated,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "duration_ms": duration_ms,
            "stdout": stdout,
            "stderr": stderr,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "sandbox": sandbox_info,
            "finished_at": utc_now(),
        }
        self._append(self.runs_path, record)
        self._audit(
            tool,
            "ALLOW",
            {
                "run_id": run_id,
                "status": status,
                "outcome": outcome,
                "exit_code": exit_code,
                "truncated": truncated,
                "label": label,
            },
        )
        return record

    def _git(self, args: list[str], cwd: Path) -> str:
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["git", *args],
                cwd=str(cwd),
                env=self._child_env(),
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BridgeError(f"git failed: {exc}", "GIT_FAILED") from exc
        if completed.returncode != 0:
            raise BridgeError(
                f"git {' '.join(args)} failed: {completed.stderr.strip()[:300]}",
                "GIT_FAILED",
            )
        return completed.stdout

    def _http_json(self, url: str, *, timeout: float) -> tuple[dict[str, Any] | None, str | None]:
        host = (urlsplit(url).hostname or "").lower()
        if host not in LOOPBACK_HOSTS:
            return None, "refused: only loopback hosts are probed"
        try:
            request = Request(url, headers={"Accept": "application/json"}, method="GET")
            with urlopen(request, timeout=timeout) as response:  # noqa: S310 - loopback only
                body = response.read(MAX_READ_BYTES)
            parsed = json.loads(body.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - any failure is reported, not hidden
            return None, f"{exc.__class__.__name__}: {exc}"[:300]
        if not isinstance(parsed, dict):
            return None, "service returned non-object JSON"
        return parsed, None

    def _read_lines(self, path: Path) -> list[str]:
        if not path.is_file():
            return []
        try:
            return path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

    def _append(self, path: Path, record: dict[str, Any]) -> None:
        ok, error = self._write_log_record(path, record)
        if not ok:
            self._run_log_write_failures += 1
            self._last_run_log_error = error

    def _read_servers(self) -> list[dict[str, Any]]:
        if not self.servers_path.is_file():
            return []
        try:
            parsed = json.loads(self.servers_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []

    def _write_servers(self, servers: list[dict[str, Any]]) -> None:
        try:
            self.servers_path.write_text(json.dumps(servers, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except OSError:
            pass


def _read_tail(path: Path, max_chars: int) -> str:
    """Read at most the final max_chars characters of a file without loading it all."""
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            max_bytes = max_chars * 4 + 64
            handle.seek(max(0, size - max_bytes))
            raw = handle.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace")
    return text[-max_chars:] if len(text) > max_chars else text


def _names(directory: Path) -> set[str]:
    try:
        return {child.name for child in directory.iterdir()}
    except OSError:
        return set()


def _first_line(argv: list[str]) -> str | None:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv
            argv,
            capture_output=True,
            text=True,
            timeout=7,
            check=False,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = (completed.stdout or completed.stderr or "").strip().splitlines()
    return line[0] if line else None


def _distribution() -> str | None:
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        return None
    return None


__all__ = [
    "BRIDGE_NAME",
    "BridgeError",
    "VERSION",
    "Workspace",
    "is_protected",
    "load_project_config",
    "utc_now",
]
