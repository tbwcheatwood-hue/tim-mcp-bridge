"""Typed build runner and agent workflow for the standalone Tim MCP bridge.

The runner consumes typed :class:`~bridge.contracts.BuildTask` entries from the
language/framework adapter registry. Discovery never executes project code;
planning validates a task and shows the exact command and working directory;
running executes only an adapter-discovered argv with explicit approval, named
operation allowlisting, write-scope checks, bounded output/runtime, process
group cleanup, structured diagnostics, artifact verification and workflow
budget accounting.
"""

from __future__ import annotations

import functools
import hashlib
import html
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from .contracts import Artifact, BuildTask, Diagnostic, Operation, ProjectInfo
from .workspace import (
    BridgeError,
    MAX_OUTPUT_CHARS,
    MAX_TASK_SECONDS,
    Workspace,
    is_protected,
    utc_now,
)

VALID_OPERATIONS = tuple(op.value for op in Operation)
PREVIEW_HOST = "127.0.0.1"
MAX_DIAGNOSTICS = 200
DEFAULT_BUDGET_SECONDS = 300
DEFAULT_MAX_RUNS = 20

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}
_ACTIVE_LOCK = threading.Lock()


class _BoundedCapture:
    """Retain only a bounded UTF-8 tail of one stream while counting all bytes."""

    def __init__(self, max_chars: int = MAX_OUTPUT_CHARS) -> None:
        self.max_chars = max_chars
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


def _signal_group(process: subprocess.Popen[bytes], sig: int) -> None:
    try:
        os.killpg(os.getpgid(process.pid), sig)
        return
    except (OSError, ProcessLookupError):
        pass
    try:
        process.send_signal(sig)
    except (OSError, ProcessLookupError):
        pass


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate a child process group, escalate to SIGKILL, then reap it."""
    if process.poll() is not None:
        try:
            process.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    _signal_group(process, signal.SIGKILL)
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _parse_positive_number(raw: Any, default: float) -> float:
    try:
        value = float(raw) if raw is not None and str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return value if value > 0 else default


def _operation_value(operation: Any) -> str:
    if isinstance(operation, Operation):
        return operation.value
    return str(operation or "").strip().lower().replace("-", "_")


def _normalize_rel_path(raw: str | None, workspace_root: Path | None = None) -> str | None:
    if not raw:
        return raw
    text = str(raw).strip().strip('"').strip("'")
    if not text:
        return text
    try:
        candidate = Path(text)
        if candidate.is_absolute() and workspace_root is not None:
            resolved = candidate.resolve()
            if resolved.is_relative_to(workspace_root):
                return resolved.relative_to(workspace_root).as_posix()
            return str(candidate)
        return candidate.as_posix()
    except (OSError, ValueError):
        return text


class _DiagnosticsParser:
    """Normalize common compiler/test diagnostic lines into Diagnostic objects."""

    _generic = re.compile(
        r"^(?P<path>[^:\n]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*"
        r"(?P<sev>fatal error|error|warning|note):\s*(?P<msg>.+)$",
        re.IGNORECASE,
    )
    _ts = re.compile(
        r"^(?P<path>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*"
        r"(?P<sev>error|warning)\s*(?P<code>TS\d+)?:?\s*(?P<msg>.+)$",
        re.IGNORECASE,
    )
    _dart = re.compile(
        r"^(?P<path>.+?\.dart):(?P<line>\d+):(?P<col>\d+):\s*"
        r"(?P<sev>Error|Warning|Info):\s*(?P<msg>.+)$",
        re.IGNORECASE,
    )
    _eslint = re.compile(
        r"^(?P<path>.+?):(?P<line>\d+):(?P<col>\d+)\s+-\s+"
        r"(?P<sev>error|warning)\s+(?P<msg>.+?)(?:\s+\((?P<code>[^)]+)\))?$",
        re.IGNORECASE,
    )
    _rust_head = re.compile(
        r"^(?P<sev>error|warning)(?:\[(?P<code>[A-Za-z0-9_]+)\])?:\s*(?P<msg>.+)$"
    )
    _rust_loc = re.compile(r"^\s*-->\s*(?P<path>[^:\n]+):(?P<line>\d+):(?P<col>\d+)\s*$")
    _pytest_failed = re.compile(
        r"^(?:FAILED|ERROR)\s+(?P<path>[^\s:]+)(?:::(?P<path_tail>.+))?(?:\s+-\s+(?P<msg>.*))?$"
    )
    _pytest_loc = re.compile(r"^(?P<path>[^\s:]+\.py):(?P<line>\d+):\s*(?P<msg>.+)$")
    _php = re.compile(
        r"^PHP\s+(?P<sev>Parse|Fatal|Warning)\s+error:\s*(?P<msg>.+?)\s+in\s+"
        r"(?P<path>.+?)\s+on\s+line\s+(?P<line>\d+)",
        re.IGNORECASE,
    )
    _python_file = re.compile(r'^\s*File "(?P<path>[^"]+)", line (?P<line>\d+)')

    def __init__(self, workspace_root: Path | None = None) -> None:
        self.workspace_root = workspace_root

    def _norm(self, path: str | None) -> str | None:
        return _normalize_rel_path(path, self.workspace_root)

    def parse(self, text: str) -> list[Diagnostic]:
        if not text:
            return []
        clean = _ANSI_RE.sub("", text)
        lines = clean.splitlines()
        found: list[Diagnostic] = []
        seen: set[tuple[Any, ...]] = set()

        def add(diag: Diagnostic) -> None:
            if len(found) >= MAX_DIAGNOSTICS:
                return
            key = (
                diag.severity,
                diag.path,
                diag.line,
                diag.column,
                diag.code,
                diag.message,
            )
            if key in seen:
                return
            seen.add(key)
            found.append(diag)

        i = 0
        while i < len(lines) and len(found) < MAX_DIAGNOSTICS:
            line = lines[i].rstrip()
            stripped = line.strip()
            if not stripped:
                i += 1
                continue

            match = self._generic.match(stripped)
            if match:
                add(
                    Diagnostic(
                        severity=match.group("sev").lower().replace("fatal error", "error"),
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        column=int(match.group("col")) if match.group("col") else None,
                        message=match.group("msg").strip(),
                        source="compiler",
                    )
                )
                i += 1
                continue

            match = self._ts.match(stripped)
            if match:
                add(
                    Diagnostic(
                        severity=match.group("sev").lower(),
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        column=int(match.group("col")),
                        code=match.group("code"),
                        message=match.group("msg").strip(),
                        source="typescript",
                    )
                )
                i += 1
                continue

            match = self._dart.match(stripped)
            if match:
                add(
                    Diagnostic(
                        severity=match.group("sev").lower(),
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        column=int(match.group("col")),
                        message=match.group("msg").strip(),
                        source="dart",
                    )
                )
                i += 1
                continue

            match = self._eslint.match(stripped)
            if match:
                add(
                    Diagnostic(
                        severity=match.group("sev").lower(),
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        column=int(match.group("col")),
                        code=match.group("code"),
                        message=match.group("msg").strip(),
                        source="eslint",
                    )
                )
                i += 1
                continue

            match = self._rust_head.match(stripped)
            if match:
                severity = match.group("sev").lower()
                code = match.group("code")
                message = match.group("msg").strip()
                path = None
                line_no = None
                col = None
                for look in range(i + 1, min(i + 4, len(lines))):
                    loc = self._rust_loc.match(lines[look])
                    if loc:
                        path = self._norm(loc.group("path"))
                        line_no = int(loc.group("line"))
                        col = int(loc.group("col"))
                        break
                    if lines[look].strip().startswith("error") or lines[look].strip().startswith("warning"):
                        break
                add(
                    Diagnostic(
                        severity=severity,
                        path=path,
                        line=line_no,
                        column=col,
                        code=code,
                        message=message,
                        source="rust",
                    )
                )
                i += 1
                continue

            match = self._php.match(stripped)
            if match:
                raw_sev = match.group("sev").lower()
                add(
                    Diagnostic(
                        severity="warning" if raw_sev == "warning" else "error",
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        message=match.group("msg").strip(),
                        source="php",
                    )
                )
                i += 1
                continue

            match = self._pytest_failed.match(stripped)
            if match:
                path = match.group("path")
                tail = match.group("path_tail")
                msg = match.group("msg") or (tail or "")
                add(
                    Diagnostic(
                        severity="error",
                        path=self._norm(path),
                        message=(msg or f"test failed: {path}").strip()[:500],
                        code="FAILED" if stripped.startswith("FAILED") else "ERROR",
                        source="pytest",
                    )
                )
                i += 1
                continue

            match = self._pytest_loc.match(stripped)
            if match:
                add(
                    Diagnostic(
                        severity="error",
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        message=match.group("msg").strip(),
                        source="pytest",
                    )
                )
                i += 1
                continue

            match = self._python_file.match(line)
            if match:
                msg = ""
                if i + 1 < len(lines):
                    nxt = lines[i + 1].strip()
                    if nxt and not nxt.startswith("File "):
                        msg = nxt[:500]
                add(
                    Diagnostic(
                        severity="error",
                        path=self._norm(match.group("path")),
                        line=int(match.group("line")),
                        message=msg or "Python traceback location",
                        source="python",
                    )
                )
                i += 1
                continue

            i += 1
        return found


def parse_diagnostics(
    text: str, workspace_root: Path | None = None
) -> list[Diagnostic]:
    """Parse stdout/stderr text into bounded, normalized diagnostics."""
    return _DiagnosticsParser(workspace_root).parse(text)


class _PreviewHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _root(self) -> Path:
        return Path(getattr(self, "directory", os.getcwd())).resolve()

    def translate_path(self, path: str) -> str:
        root = self._root()
        translated = Path(super().translate_path(path)).resolve()
        if not translated.is_relative_to(root):
            return str(root / "__bridge_preview_denied__")
        rel = translated.relative_to(root).parts
        if rel and is_protected(rel):
            return str(root / "__bridge_preview_denied__")
        return str(translated)

    def list_directory(self, path: str) -> Any:
        root = self._root()
        try:
            names = os.listdir(path)
        except OSError:
            self.send_error(404, "No such file")
            return None
        entries: list[tuple[str, bool]] = []
        for name in sorted(names):
            full = Path(path) / name
            try:
                resolved = full.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root):
                continue
            rel = resolved.relative_to(root).parts
            if rel and is_protected(rel):
                continue
            entries.append((name, resolved.is_dir()))
        lines = ["<!DOCTYPE html><html><body><h1>Preview</h1><ul>"]
        for name, is_dir in entries:
            href = quote(name) + ("/" if is_dir else "")
            label = html.escape(name + ("/" if is_dir else ""))
            lines.append(f'<li><a href="{href}">{label}</a></li>')
        lines.append("</ul></body></html>")
        body = "".join(lines).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        return io.BytesIO(body)


class BuildRunner:
    """Typed build/check/preview runner with workflow budgets and cleanup."""

    def __init__(self, ws: Workspace, adapters: Any | None = None) -> None:
        self.ws = ws
        if adapters is not None:
            self.adapters = adapters
        else:
            try:
                from .adapters import AdapterRegistry
            except Exception as exc:  # pragma: no cover - depends on merged tree
                raise BridgeError(
                    "adapter registry unavailable; install the adapters package",
                    "ADAPTERS_UNAVAILABLE",
                ) from exc
            try:
                self.adapters = AdapterRegistry(self.ws.root)
            except Exception as exc:  # pragma: no cover
                raise BridgeError(
                    f"adapter registry unavailable: {type(exc).__name__}: {exc}"[:300],
                    "ADAPTERS_UNAVAILABLE",
                ) from exc
        self._budgets: dict[str, dict[str, Any]] = {}
        self._budget_lock = threading.Lock()
        self._previews: dict[str, dict[str, Any]] = {}
        self._preview_lock = threading.Lock()

    # -- sandbox / policy helpers -------------------------------------------
    def _sandbox_module(self) -> Any | None:
        try:
            from . import sandbox as sandbox_module
        except Exception:
            return None
        return sandbox_module

    def _sandbox_status(self) -> dict[str, Any]:
        module = self._sandbox_module()
        if module is None:
            return {
                "backend": "unavailable",
                "available": False,
                "isolated": False,
                "network": "host",
                "reason": "sandbox module unavailable",
            }
        try:
            status = module.sandbox_status()
            if isinstance(status, dict):
                return dict(status)
        except Exception as exc:  # noqa: BLE001 - reported as health
            return {
                "backend": "unavailable",
                "available": False,
                "isolated": False,
                "network": "host",
                "reason": f"{type(exc).__name__}: {str(exc)[:160]}",
            }
        return {"backend": "unknown", "available": False, "isolated": False}

    def _allowed_operations(self) -> tuple[str, ...]:
        raw = os.environ.get("BRIDGE_ALLOWED_OPERATIONS")
        if raw is None:
            raw = os.environ.get("BRIDGE_ALLOW_OPERATIONS", "")
        allowed: list[str] = []
        for part in str(raw or "").split(","):
            value = part.strip().lower().replace("-", "_")
            if value and value not in allowed:
                allowed.append(value)
        extra = getattr(self.ws, "allowed_operations", None)
        if extra:
            for part in extra:
                value = str(part).strip().lower().replace("-", "_")
                if value and value not in allowed:
                    allowed.append(value)
        return tuple(allowed)

    def _require_operation_allowed(self, operation: str, tool: str) -> None:
        allowed = self._allowed_operations()
        if operation not in allowed:
            self.ws._audit(tool, "DENY", {"code": "OPERATION_NOT_ALLOWED", "operation": operation})
            raise BridgeError(
                f"operation {operation!r} is not allowed; set BRIDGE_ALLOWED_OPERATIONS "
                f"to a comma-separated list including {operation}",
                "OPERATION_NOT_ALLOWED",
            )

    def _require_project_scope(
        self, tool: str, project_dir: Path, approve: bool
    ) -> None:
        rel = project_dir.relative_to(self.ws.root).parts
        if not rel:
            if "." not in self.ws.write_allow:
                self.ws._audit(tool, "DENY", {"code": "PATH_DENIED", "path": "."})
                raise BridgeError("refusing to write/execute the workspace root", "PATH_DENIED")
        elif self.ws.write_allow and rel[0] not in self.ws.write_allow:
            self.ws._audit(tool, "DENY", {"code": "WRITE_SCOPE", "path": str(rel[0])})
            raise BridgeError(
                "writes/execution are limited to: " + ", ".join(self.ws.write_allow),
                "WRITE_SCOPE",
            )
        self.ws._require_approval(tool, approve, self.ws.relative(project_dir))

    def _resolve_project_dir(self, project: str | None) -> tuple[Path, str | None]:
        target = self.ws.resolve(project)
        if not target.is_dir():
            raise BridgeError(f"not a directory: {self.ws.relative(target)}", "NOT_A_DIRECTORY")
        rel = self.ws.relative(target)
        return target, None if rel == "." and project is None else rel

    def _write_paths(self, cwd: Path) -> list[Path]:
        paths: list[Path] = []
        if self.ws.write_allow:
            for name in self.ws.write_allow:
                if name in {"", ".", ".."} or "/" in name or "\\" in name:
                    continue
                candidate = (self.ws.root / name).resolve()
                if candidate.is_relative_to(self.ws.root) and candidate.is_dir():
                    paths.append(candidate)
        if cwd.is_relative_to(self.ws.root) and cwd.is_dir() and cwd not in paths:
            paths.append(cwd)
        return paths

    def _adapter_statuses(self) -> dict[str, Any]:
        if self.adapters is None:
            return {}
        try:
            catalog = self.adapters.catalog()
        except Exception as exc:  # noqa: BLE001 - reported as health
            return {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        if not isinstance(catalog, dict):
            return {}
        adapters = catalog.get("adapters")
        if isinstance(adapters, dict):
            return {
                str(key): {
                    "status": (value.get("status") or value.get("verification"))
                    if isinstance(value, dict)
                    else value
                }
                for key, value in adapters.items()
            }
        if isinstance(adapters, list):
            result: dict[str, Any] = {}
            for item in adapters:
                if isinstance(item, dict):
                    name = str(item.get("id") or item.get("name") or "")
                    if name:
                        result[name] = {
                            "status": item.get("status") or item.get("verification"),
                            "ecosystems": item.get("ecosystems"),
                        }
            return result
        return {}

    # -- adapter task discovery / plan --------------------------------------
    def _task_entry(
        self, task: BuildTask, validation_errors: Sequence[str]
    ) -> dict[str, Any]:
        errors = [str(err) for err in validation_errors]
        available = bool(getattr(task, "available", True)) and not errors
        reason = getattr(task, "unavailable_reason", None)
        if not available and not reason:
            reason = "; ".join(errors) if errors else "task unavailable"
        try:
            cwd_path = self.ws.resolve(task.cwd or task.project or ".")
            cwd_display = self.ws.relative(cwd_path)
        except BridgeError:
            cwd_display = str(task.cwd)
        data = task.to_dict() if hasattr(task, "to_dict") else {}
        data.update(
            {
                "task_id": task.task_id,
                "project": task.project,
                "adapter": task.adapter,
                "operation": _operation_value(task.operation),
                "label": task.label,
                "argv": list(task.argv),
                "setup_argv": list(task.setup_argv),
                "command": " ".join(shlex.quote(a) for a in task.argv),
                "setup_command": (
                    " ".join(shlex.quote(a) for a in task.setup_argv)
                    if task.setup_argv
                    else None
                ),
                "cwd": cwd_display,
                "source": task.source,
                "trusted": bool(task.trusted),
                "downloads": bool(task.downloads),
                "requires_approval": bool(
                    task.requires_approval or not task.trusted or task.downloads
                ),
                "timeout_seconds": int(task.timeout_seconds or 120),
                "artifacts": list(task.artifacts),
                "available": available,
                "unavailable_reason": reason,
                "validation_errors": errors,
            }
        )
        return data

    def _discover_and_select(
        self, project: str | None, operation: str
    ) -> tuple[dict[str, Any], BuildTask | None, list[str]]:
        project_dir, project_arg = self._resolve_project_dir(project)
        warnings: list[str] = []
        try:
            raw_tasks = list(
                self.adapters.tasks(project=project_arg, operation=operation)
            )
        except TypeError:
            raw_tasks = list(self.adapters.tasks(project=project_arg))
        except Exception as exc:  # noqa: BLE001 - reported in plan
            warnings.append(f"task discovery failed: {type(exc).__name__}: {str(exc)[:200]}")
            raw_tasks = []

        filtered: list[BuildTask] = []
        for task in raw_tasks:
            if not isinstance(task, BuildTask):
                continue
            if _operation_value(task.operation) != operation:
                continue
            try:
                task_cwd = self.ws.resolve(task.cwd or task.project or ".")
            except BridgeError as exc:
                warnings.append(f"{task.task_id}: {exc.message}")
                continue
            if not task_cwd.is_relative_to(project_dir):
                warnings.append(
                    f"{task.task_id}: cwd {self.ws.relative(task_cwd)} is outside "
                    f"project {self.ws.relative(project_dir)}"
                )
                continue
            if not task_cwd.is_dir():
                warnings.append(f"{task.task_id}: cwd is not a directory")
                continue
            filtered.append(task)

        entries: list[dict[str, Any]] = []
        selected: BuildTask | None = None
        selected_entry: dict[str, Any] | None = None
        for task in filtered:
            try:
                errors = list(self.adapters.validate_task(task))
            except Exception as exc:  # noqa: BLE001
                errors = [f"validation failed: {type(exc).__name__}: {str(exc)[:200]}"]
            entry = self._task_entry(task, errors)
            entries.append(entry)
            if selected is None and entry["available"]:
                selected = task
                selected_entry = entry

        sandbox_info = self._sandbox_status()
        plan: dict[str, Any] = {
            "project": self.ws.relative(project_dir),
            "operation": operation,
            "available": selected is not None,
            "reason": None
            if selected is not None
            else (
                "no discovered task for operation"
                if not entries
                else "no available validated task for operation"
            ),
            "adapter_statuses": self._adapter_statuses(),
            "tasks": entries,
            "selected_task": selected_entry["task_id"] if selected_entry else None,
            "command": selected_entry["command"] if selected_entry else None,
            "setup_command": selected_entry["setup_command"] if selected_entry else None,
            "cwd": selected_entry["cwd"] if selected_entry else self.ws.relative(project_dir),
            "requires_approval": bool(selected_entry and selected_entry["requires_approval"]),
            "approval_required": True,
            "sandbox": sandbox_info,
            "warnings": warnings,
        }
        return plan, selected, warnings

    def plan(
        self,
        project: str | None,
        operation: str,
        variant: str | None = None,
    ) -> dict[str, Any]:
        """Validate and show a typed build plan without executing project code."""
        self.ws._require_live("build_plan", write=False)
        op = _operation_value(operation)
        if op not in VALID_OPERATIONS:
            raise BridgeError(
                f"unsupported operation {operation!r}; expected one of: "
                + ", ".join(VALID_OPERATIONS),
                "INVALID_OPERATION",
            )
        plan, _selected, _warnings = self._discover_and_select(project, op)
        if variant:
            plan["variant"] = variant
        return plan

    # -- process execution ---------------------------------------------------
    def _run_step(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float,
        run_id: str,
        cancel_event: threading.Event,
        stage: str,
        check_argv: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        out_capture = _BoundedCapture(MAX_OUTPUT_CHARS)
        err_capture = _BoundedCapture(MAX_OUTPUT_CHARS)
        process: subprocess.Popen[bytes] | None = None
        threads: list[threading.Thread] = []
        started = time.perf_counter()
        deadline = started + timeout_seconds
        status = "completed"
        timed_out = False
        cancelled = False
        command_missing = False
        exit_code: int | None = None
        error_detail: str | None = None

        if cancel_event.is_set():
            cancelled = True
            status = "cancelled"
        else:
            executable = str(argv[0]) if argv else ""
            check_executable = str(check_argv[0]) if check_argv else executable
            if check_argv is not None:
                executable = check_executable
            if check_executable and ("/" in check_executable or os.sep in check_executable):
                exe_path = Path(check_executable)
                if not exe_path.is_absolute():
                    exe_path = cwd / exe_path
                exe_exists = exe_path.is_file()
            else:
                exe_exists = bool(check_executable) and shutil.which(check_executable, path=env.get("PATH")) is not None
            if not exe_exists:
                command_missing = True
                status = "command_missing"
                error_detail = f"command not found: {executable}"
                err_capture.feed((error_detail + "\n").encode("utf-8", "replace"))
            try:
                if command_missing:
                    process = None
                else:
                    process = subprocess.Popen(  # noqa: S603 - adapter-discovered argv only
                        list(argv),
                        cwd=str(cwd),
                        env=dict(env),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        bufsize=0,
                        start_new_session=True,
                    )
            except FileNotFoundError as exc:
                command_missing = True
                status = "command_missing"
                error_detail = f"command not found: {argv[0] if argv else ''}"
                err_capture.feed((str(exc) + "\n").encode("utf-8", "replace"))
            except OSError as exc:
                command_missing = True
                status = "command_missing"
                error_detail = f"{type(exc).__name__}: {str(exc)[:200]}"
                err_capture.feed((error_detail + "\n").encode("utf-8", "replace"))

        if process is not None:
            with _ACTIVE_LOCK:
                entry = _ACTIVE_RUNS.get(run_id)
                if entry is not None:
                    entry["process"] = process
                    entry["stage"] = stage
            for stream, capture, name in (
                (process.stdout, out_capture, "stdout"),
                (process.stderr, err_capture, "stderr"),
            ):
                thread = threading.Thread(
                    target=_pump_stream,
                    args=(stream, capture),
                    name=f"bridge-build-{stage}-{name}-{run_id}",
                    daemon=True,
                )
                thread.start()
                threads.append(thread)
            while True:
                if cancel_event.is_set():
                    cancelled = True
                    status = "cancelled"
                    _terminate_process_group(process)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    status = "timed_out"
                    _terminate_process_group(process)
                    break
                try:
                    exit_code = process.wait(timeout=min(0.1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
                except OSError as exc:
                    error_detail = f"{type(exc).__name__}: {str(exc)[:200]}"
                    break
            if cancelled and exit_code is None:
                exit_code = None
            for thread in threads:
                thread.join(timeout=2.0)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            with _ACTIVE_LOCK:
                entry = _ACTIVE_RUNS.get(run_id)
                if entry is not None:
                    entry["process"] = None

        stdout, stdout_truncated, stdout_bytes = out_capture.result()
        stderr, stderr_truncated, stderr_bytes = err_capture.result()
        if error_detail and not stderr:
            stderr = error_detail
        truncated = bool(stdout_truncated or stderr_truncated)
        nonzero_exit = bool(exit_code not in (0, None))
        outcome = (
            "cancelled"
            if cancelled
            else "timed_out"
            if timed_out
            else "command_missing"
            if command_missing
            else "nonzero_exit"
            if nonzero_exit
            else "ok"
        )
        return {
            "stage": stage,
            "argv": list(argv),
            "status": status,
            "outcome": outcome,
            "exit_code": exit_code,
            "nonzero_exit": nonzero_exit,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "command_missing": command_missing,
            "truncated": truncated,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "stdout": stdout,
            "stderr": stderr,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": error_detail,
        }

    def _workflow_budget(
        self,
        workflow_id: str | None,
        budget_seconds: int | None,
        max_runs: int | None,
    ) -> tuple[str, int, float]:
        wid = str(workflow_id or "default")
        env_max = _parse_positive_number(os.environ.get("BRIDGE_TASK_MAX_RUNS"), DEFAULT_MAX_RUNS)
        env_seconds = _parse_positive_number(
            os.environ.get("BRIDGE_TASK_BUDGET_SECONDS"), DEFAULT_BUDGET_SECONDS
        )
        run_limit = max(1, int(max_runs if max_runs is not None else env_max))
        second_limit = float(
            budget_seconds if budget_seconds is not None else env_seconds
        )
        if second_limit <= 0:
            second_limit = 1.0
        with self._budget_lock:
            state = self._budgets.setdefault(
                wid, {"runs": 0, "seconds_used": 0.0, "lock": threading.Lock()}
            )
        return wid, run_limit, second_limit

    def _budget_snapshot(
        self, wid: str, run_limit: int, second_limit: float
    ) -> dict[str, Any]:
        with self._budget_lock:
            state = self._budgets.setdefault(
                wid, {"runs": 0, "seconds_used": 0.0, "lock": threading.Lock()}
            )
            with state["lock"]:
                return {
                    "workflow_id": wid,
                    "runs_used": int(state["runs"]),
                    "max_runs": run_limit,
                    "seconds_used": round(float(state["seconds_used"]), 2),
                    "budget_seconds": second_limit,
                }

    def _reserve_budget(
        self,
        wid: str,
        run_limit: int,
        second_limit: float,
        tool: str,
    ) -> dict[str, Any]:
        with self._budget_lock:
            state = self._budgets.setdefault(
                wid, {"runs": 0, "seconds_used": 0.0, "lock": threading.Lock()}
            )
            with state["lock"]:
                if int(state["runs"]) >= run_limit:
                    self.ws._audit(
                        tool,
                        "DENY",
                        {"code": "BUDGET_EXCEEDED", "workflow_id": wid, "max_runs": run_limit},
                    )
                    raise BridgeError(
                        f"workflow {wid!r} reached its run budget ({run_limit} runs)",
                        "BUDGET_EXCEEDED",
                    )
                if float(state["seconds_used"]) >= second_limit:
                    self.ws._audit(
                        tool,
                        "DENY",
                        {
                            "code": "BUDGET_EXCEEDED",
                            "workflow_id": wid,
                            "budget_seconds": second_limit,
                        },
                    )
                    raise BridgeError(
                        f"workflow {wid!r} reached its time budget ({second_limit:g}s)",
                        "BUDGET_EXCEEDED",
                    )
                state["runs"] = int(state["runs"]) + 1
                return {
                    "workflow_id": wid,
                    "runs_used": int(state["runs"]),
                    "max_runs": run_limit,
                    "seconds_used": round(float(state["seconds_used"]), 2),
                    "budget_seconds": second_limit,
                }

    def _record_budget_seconds(self, wid: str, seconds: float) -> None:
        with self._budget_lock:
            state = self._budgets.setdefault(
                wid, {"runs": 0, "seconds_used": 0.0, "lock": threading.Lock()}
            )
            with state["lock"]:
                state["seconds_used"] = float(state["seconds_used"]) + max(0.0, float(seconds))

    def _artifact_report(self, task: BuildTask, project_dir: Path) -> list[dict[str, Any]]:
        artifacts: list[dict[str, Any]] = []
        for pattern in task.artifacts:
            matches = sorted(project_dir.glob(pattern))
            if not matches:
                artifacts.append(
                    Artifact(
                        path=pattern,
                        exists=False,
                        pattern=pattern,
                    ).to_dict()
                )
                continue
            found_valid = False
            for match in matches[:100]:
                if not match.is_file():
                    continue
                try:
                    resolved = match.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(self.ws.root):
                    continue
                rel = resolved.relative_to(self.ws.root).parts
                lowered = tuple(part.lower() for part in rel)
                name = lowered[-1] if lowered else ""
                if any(part in {".git", ".hg", ".svn"} for part in lowered):
                    continue
                if name == ".env" or (
                    name.startswith(".env.")
                    and name.rsplit(".", 1)[-1] not in {"example", "sample", "template"}
                ):
                    continue
                if name.endswith((".pem", ".key", ".p12", ".pfx")):
                    continue
                try:
                    data = resolved.read_bytes()
                    size = len(data)
                    digest = hashlib.sha256(data).hexdigest()
                except OSError:
                    size = None
                    digest = None
                found_valid = True
                artifacts.append(
                    Artifact(
                        path=self.ws.relative(resolved),
                        kind="file",
                        exists=True,
                        bytes=size,
                        sha256=digest,
                        pattern=pattern,
                    ).to_dict()
                )
            if not found_valid:
                artifacts.append(
                    Artifact(
                        path=pattern,
                        exists=False,
                        pattern=pattern,
                    ).to_dict()
                )
        return artifacts

    def _prepare_sandbox(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        write_paths: Sequence[Path],
    ) -> tuple[list[str], dict[str, str], Any | None, dict[str, Any]]:
        module = self._sandbox_module()
        if module is not None and hasattr(module, "prepare_command"):
            try:
                command = module.prepare_command(
                    list(argv),
                    workspace_root=self.ws.root,
                    cwd=cwd,
                    write_paths=list(write_paths),
                    env=dict(env),
                    allow_unisolated=False,
                )
                cmd_argv = list(getattr(command, "argv", list(argv)))
                cmd_env = dict(getattr(command, "env", None) or env)
                isolated = bool(getattr(command, "isolated", True))
                backend = str(getattr(command, "backend", "bwrap"))
                info = {
                    "backend": backend,
                    "available": True,
                    "isolated": isolated,
                    "network": "disabled" if isolated else "host",
                }
                return cmd_argv, cmd_env, command, info
            except Exception as exc:  # noqa: BLE001 - report refusal clearly
                code = getattr(exc, "code", "SANDBOX_UNAVAILABLE")
                reason = getattr(exc, "message", None) or f"{type(exc).__name__}: {str(exc)[:200]}"
                self.ws._audit(
                    "build_run", "DENY", {"code": str(code), "reason": str(reason)[:200]}
                )
                raise BridgeError(f"build sandbox unavailable: {reason}", str(code)) from exc
        return (
            list(argv),
            dict(env),
            None,
            {
                "backend": "direct",
                "available": False,
                "isolated": False,
                "network": "host",
                "reason": "sandbox module unavailable",
            },
        )

    def run(
        self,
        project: str | None,
        operation: str,
        approve: bool = False,
        timeout_seconds: int | None = None,
        workflow_id: str | None = None,
        budget_seconds: int | None = None,
        max_runs: int | None = None,
        variant: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute one validated typed task and return structured results."""
        op = _operation_value(operation)
        if op not in VALID_OPERATIONS:
            raise BridgeError(
                f"unsupported operation {operation!r}; expected one of: "
                + ", ".join(VALID_OPERATIONS),
                "INVALID_OPERATION",
            )
        project_dir, _project_arg = self._resolve_project_dir(project)
        self.ws._require_live("build_run", write=True)
        self._require_operation_allowed(op, "build_run")
        plan, task, _warnings = self._discover_and_select(project, op)
        if task is None:
            reasons = [
                str(entry.get("unavailable_reason") or "")
                for entry in plan.get("tasks", [])
                if entry.get("unavailable_reason")
            ]
            reason = "; ".join(reasons) or plan.get("reason") or "no available task"
            code = (
                "TOOLCHAIN_MISSING"
                if any("toolchain" in item.lower() for item in reasons)
                else "TASK_UNAVAILABLE"
            )
            self.ws._audit("build_run", "DENY", {"code": code, "reason": reason})
            raise BridgeError(f"no runnable task for {op!r}: {reason}", code)
        if not bool(getattr(task, "available", True)):
            reason = task.unavailable_reason or "task unavailable"
            self.ws._audit("build_run", "DENY", {"code": "TOOLCHAIN_MISSING", "reason": reason})
            code = "TOOLCHAIN_MISSING" if "toolchain" in reason.lower() else "TASK_UNAVAILABLE"
            raise BridgeError(f"task {task.task_id!r} is unavailable: {reason}", code)

        try:
            task_cwd = self.ws.resolve(task.cwd or task.project or ".")
        except BridgeError:
            raise
        if not task_cwd.is_dir():
            raise BridgeError(f"task cwd is not a directory: {task.cwd}", "NOT_A_DIRECTORY")
        if not task_cwd.is_relative_to(project_dir):
            self.ws._audit("build_run", "DENY", {"code": "PATH_DENIED", "path": task.cwd})
            raise BridgeError("task working directory escapes the project", "PATH_DENIED")

        self._require_project_scope("build_run", project_dir, approve)

        wid, run_limit, second_limit = self._workflow_budget(
            workflow_id, budget_seconds, max_runs
        )
        budget = self._reserve_budget(wid, run_limit, second_limit, "build_run")

        timeout = max(
            1.0,
            min(
                float(timeout_seconds if timeout_seconds is not None else task.timeout_seconds or 120),
                float(getattr(self.ws, "max_task_seconds", MAX_TASK_SECONDS) or MAX_TASK_SECONDS),
            ),
        )
        requested_run_id = str(run_id).strip() if run_id is not None else ""
        if requested_run_id:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", requested_run_id):
                raise BridgeError(
                    "run_id must be 1-80 characters of letters, digits, dot, dash or underscore",
                    "INVALID_ARGUMENT",
                )
            generated_run_id = requested_run_id
        else:
            generated_run_id = f"build-{int(time.time())}-{os.urandom(3).hex()}"
        cancel_event = threading.Event()
        done_event = threading.Event()
        with _ACTIVE_LOCK:
            if generated_run_id in _ACTIVE_RUNS:
                raise BridgeError(
                    f"build run id is already active: {generated_run_id}",
                    "RUN_EXISTS",
                )
            run_id = generated_run_id
            _ACTIVE_RUNS[run_id] = {
                "run_id": run_id,
                "process": None,
                "cancel_event": cancel_event,
                "done": done_event,
                "started_at": time.monotonic(),
                "project": self.ws.relative(project_dir),
                "operation": op,
            }

        started = time.perf_counter()
        base_env = dict(self.ws._child_env())
        for key, value in (task.env or {}).items():
            key_text = str(key)
            if re.search(r"(secret|token|password|passwd|credential|api[_-]?key)", key_text, re.I):
                continue
            base_env[key_text] = str(value)

        sandbox_handles: list[Any] = []
        setup_result: dict[str, Any] | None = None
        main_result: dict[str, Any] | None = None
        sandbox_info: dict[str, Any] = self._sandbox_status()
        stage = "main"
        try:
            # Optional configure/setup command.
            if task.setup_argv:
                remaining = max(0.5, timeout)
                cmd_argv, cmd_env, handle, info = self._prepare_sandbox(
                    task.setup_argv,
                    cwd=task_cwd,
                    env=base_env,
                    write_paths=self._write_paths(task_cwd),
                )
                if handle is not None:
                    sandbox_handles.append(handle)
                sandbox_info = info
                setup_result = self._run_step(
                    cmd_argv,
                    cwd=task_cwd,
                    env=cmd_env,
                    timeout_seconds=remaining,
                    run_id=run_id,
                    cancel_event=cancel_event,
                    stage="setup",
                    check_argv=task.setup_argv,
                )
                if setup_result["outcome"] != "ok":
                    stage = "setup"
                    main_result = None

            if main_result is None and (setup_result is None or setup_result["outcome"] == "ok"):
                elapsed = time.perf_counter() - started
                remaining = timeout - elapsed
                if remaining <= 0:
                    main_result = {
                        "stage": "main",
                        "argv": list(task.argv),
                        "status": "timed_out",
                        "outcome": "timed_out",
                        "exit_code": None,
                        "nonzero_exit": False,
                        "timed_out": True,
                        "cancelled": False,
                        "command_missing": False,
                        "truncated": False,
                        "stdout_truncated": False,
                        "stderr_truncated": False,
                        "stdout": "",
                        "stderr": "build timeout reached before main command",
                        "stdout_bytes": 0,
                        "stderr_bytes": 0,
                        "duration_ms": 0.0,
                        "error": "timeout",
                    }
                else:
                    cmd_argv, cmd_env, handle, info = self._prepare_sandbox(
                        task.argv,
                        cwd=task_cwd,
                        env=base_env,
                        write_paths=self._write_paths(task_cwd),
                    )
                    if handle is not None:
                        sandbox_handles.append(handle)
                    sandbox_info = info
                    main_result = self._run_step(
                        cmd_argv,
                        cwd=task_cwd,
                        env=cmd_env,
                        timeout_seconds=remaining,
                        run_id=run_id,
                        cancel_event=cancel_event,
                        stage="main",
                        check_argv=task.argv,
                    )
        finally:
            for handle in sandbox_handles:
                cleanup = getattr(handle, "cleanup", None)
                if callable(cleanup):
                    try:
                        cleanup()
                    except Exception:
                        pass
            with _ACTIVE_LOCK:
                _ACTIVE_RUNS.pop(run_id, None)
            done_event.set()

        final = main_result if main_result is not None else setup_result
        if final is None:
            final = {
                "stage": "main",
                "argv": [],
                "status": "completed",
                "outcome": "ok",
                "exit_code": 0,
                "nonzero_exit": False,
                "timed_out": False,
                "cancelled": False,
                "command_missing": False,
                "truncated": False,
                "stdout_truncated": False,
                "stderr_truncated": False,
                "stdout": "",
                "stderr": "",
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "duration_ms": 0.0,
                "error": None,
            }
        if cancel_event.is_set() and final["status"] != "cancelled":
            final["status"] = "cancelled"
            final["cancelled"] = True
            final["outcome"] = "cancelled"
        duration = time.perf_counter() - started
        self._record_budget_seconds(wid, duration)
        budget = self._budget_snapshot(wid, run_limit, second_limit)

        diagnostic_text_parts = []
        if setup_result is not None:
            diagnostic_text_parts.extend(
                [setup_result.get("stdout", ""), setup_result.get("stderr", "")]
            )
        if main_result is not None:
            diagnostic_text_parts.extend(
                [main_result.get("stdout", ""), main_result.get("stderr", "")]
            )
        diagnostics = parse_diagnostics("\n".join(diagnostic_text_parts), self.ws.root)
        artifacts = self._artifact_report(task, project_dir)
        exit_code = final["exit_code"]
        ok = bool(exit_code == 0 and not final["timed_out"] and not final["cancelled"])
        record: dict[str, Any] = {
            "ok": ok,
            "run_id": run_id,
            "kind": "build",
            "label": f"{self.ws.relative(project_dir)}:{op}:{task.task_id}",
            "operation": op,
            "project": self.ws.relative(project_dir),
            "adapter": task.adapter,
            "task_id": task.task_id,
            "variant": variant,
            "stage": final.get("stage", stage),
            "status": final["status"],
            "outcome": final["outcome"],
            "exit_code": exit_code,
            "nonzero_exit": bool(final["nonzero_exit"]),
            "timed_out": bool(final["timed_out"]),
            "cancelled": bool(final["cancelled"]),
            "truncated": bool(final["truncated"]),
            "stdout_truncated": bool(final["stdout_truncated"]),
            "stderr_truncated": bool(final["stderr_truncated"]),
            "duration_ms": round(duration * 1000, 1),
            "stdout": final.get("stdout", ""),
            "stderr": final.get("stderr", ""),
            "stdout_bytes": final.get("stdout_bytes", 0),
            "stderr_bytes": final.get("stderr_bytes", 0),
            "setup_stdout": setup_result.get("stdout") if setup_result else None,
            "setup_stderr": setup_result.get("stderr") if setup_result else None,
            "setup_exit_code": setup_result.get("exit_code") if setup_result else None,
            "diagnostics": [diag.to_dict() for diag in diagnostics],
            "artifacts": artifacts,
            "plan": {
                "project": plan["project"],
                "operation": plan["operation"],
                "task_id": task.task_id,
                "command": " ".join(shlex.quote(a) for a in task.argv),
                "setup_command": (
                    " ".join(shlex.quote(a) for a in task.setup_argv)
                    if task.setup_argv
                    else None
                ),
                "cwd": self.ws.relative(task_cwd),
                "requires_approval": plan["requires_approval"],
                "trusted": bool(task.trusted),
                "downloads": bool(task.downloads),
            },
            "budget": budget,
            "sandbox": sandbox_info,
            "finished_at": utc_now(),
        }
        self.ws._append(self.ws.runs_path, record)
        self.ws._audit(
            "build_run",
            "ALLOW",
            {
                "run_id": run_id,
                "operation": op,
                "project": self.ws.relative(project_dir),
                "task_id": task.task_id,
                "status": record["status"],
                "exit_code": exit_code,
                "truncated": record["truncated"],
                "cancelled": record["cancelled"],
            },
        )
        return record

    def cancel(self, run_id: str, approve: bool = False) -> dict[str, Any]:
        """Cancel an in-flight build run and clean up its process group."""
        wanted = str(run_id or "").strip()
        if not wanted:
            raise BridgeError("run_id is required", "INVALID_ARGUMENT")
        self.ws._require_live("build_cancel", write=True)
        with _ACTIVE_LOCK:
            entry = _ACTIVE_RUNS.get(wanted)
        if entry is None:
            raise BridgeError(f"no active build run: {wanted}", "RUN_NOT_FOUND")
        self.ws._require_approval("build_cancel", approve, wanted)
        cancel_event = entry["cancel_event"]
        cancel_event.set()
        with _ACTIVE_LOCK:
            process = entry.get("process")
        if process is not None:
            _signal_group(process, signal.SIGTERM)
        done = entry["done"]
        done.wait(timeout=3.0)
        if not done.is_set():
            with _ACTIVE_LOCK:
                process = entry.get("process")
            if process is not None:
                _signal_group(process, signal.SIGKILL)
            done.wait(timeout=2.0)
        return {"ok": True, "run_id": wanted, "status": "cancelled"}

    # -- local preview -------------------------------------------------------
    def preview_start(
        self, project: str | None, port: int = 0, approve: bool = False
    ) -> dict[str, Any]:
        """Serve a project's built output (or root) on loopback only."""
        project_dir, _project_arg = self._resolve_project_dir(project)
        self.ws._require_live("build_preview_start", write=True)
        self._require_operation_allowed("preview", "build_preview_start")
        self._require_project_scope("build_preview_start", project_dir, approve)
        try:
            requested_port = int(port)
        except (TypeError, ValueError):
            raise BridgeError("port must be an integer", "INVALID_ARGUMENT") from None
        if requested_port < 0 or requested_port > 65535:
            raise BridgeError("port must be between 0 and 65535", "INVALID_ARGUMENT")
        serve_root = project_dir / "dist"
        if not serve_root.is_dir():
            serve_root = project_dir
        handler = functools.partial(_PreviewHandler, directory=str(serve_root))
        try:
            server = ThreadingHTTPServer((PREVIEW_HOST, requested_port), handler)
        except OSError as exc:
            raise BridgeError(
                f"could not bind preview on {PREVIEW_HOST}:{requested_port}: {exc}",
                "PREVIEW_BIND_FAILED",
            ) from exc
        server.daemon_threads = True
        actual_port = int(server.server_address[1])
        preview_id = f"preview-{int(time.time())}-{os.urandom(3).hex()}"
        thread = threading.Thread(
            target=server.serve_forever,
            name=f"bridge-preview-{preview_id}",
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        thread.start()
        info = {
            "preview_id": preview_id,
            "host": PREVIEW_HOST,
            "port": actual_port,
            "url": f"http://{PREVIEW_HOST}:{actual_port}/",
            "root": str(serve_root),
            "project": self.ws.relative(project_dir),
            "status": "running",
        }
        with self._preview_lock:
            self._previews[preview_id] = {
                "server": server,
                "thread": thread,
                "info": info,
            }
        self.ws._audit(
            "build_preview_start",
            "ALLOW",
            {"preview_id": preview_id, "host": PREVIEW_HOST, "port": actual_port},
        )
        return {"ok": True, **info}

    def preview_stop(self, preview_id: str, approve: bool = False) -> dict[str, Any]:
        """Stop a bridge-started loopback preview server."""
        wanted = str(preview_id or "").strip()
        if not wanted:
            raise BridgeError("preview_id is required", "INVALID_ARGUMENT")
        self.ws._require_live("build_preview_stop", write=True)
        with self._preview_lock:
            entry = self._previews.get(wanted)
        if entry is None:
            raise BridgeError(f"unknown preview_id: {wanted}", "PREVIEW_NOT_FOUND")
        self.ws._require_approval("build_preview_stop", approve, wanted)
        server: ThreadingHTTPServer = entry["server"]
        thread: threading.Thread = entry["thread"]
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)
        with self._preview_lock:
            self._previews.pop(wanted, None)
        self.ws._audit("build_preview_stop", "ALLOW", {"preview_id": wanted})
        return {"ok": True, "preview_id": wanted, "status": "stopped"}

    # -- adapter catalog -----------------------------------------------------
    def adapters_catalog(self, project: str | None = None) -> dict[str, Any]:
        """Read-only adapter/toolchain catalog plus optional project tasks."""
        self.ws._require_live("build_adapters", write=False)
        report: dict[str, Any] = {}
        try:
            catalog = self.adapters.catalog()
            if isinstance(catalog, dict):
                report.update(catalog)
        except Exception as exc:  # noqa: BLE001
            report["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        report.setdefault("workspace_root", str(self.ws.root))
        report.setdefault("operations", list(VALID_OPERATIONS))
        try:
            projects = self.adapters.detect_projects()
            report["projects"] = [
                item.to_dict() if hasattr(item, "to_dict") else item for item in projects
            ]
        except Exception as exc:  # noqa: BLE001
            report.setdefault("warnings", []).append(
                f"project detection failed: {type(exc).__name__}: {str(exc)[:200]}"
            )
        if project is not None:
            project_dir, _arg = self._resolve_project_dir(project)
            rel = self.ws.relative(project_dir)
            report["project"] = rel
            try:
                report["tasks"] = [
                    task.to_dict() if hasattr(task, "to_dict") else task
                    for task in self.adapters.tasks(project=rel)
                ]
            except Exception as exc:  # noqa: BLE001
                report["project_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        report.setdefault("sandbox", self._sandbox_status())
        return report


__all__ = [
    "BuildRunner",
    "MAX_DIAGNOSTICS",
    "VALID_OPERATIONS",
    "parse_diagnostics",
]
