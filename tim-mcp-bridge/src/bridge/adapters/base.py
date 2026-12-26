"""Base helpers and the shared contract implementation for adapter plugins.

Adapters only read manifests and probe installed toolchains. They never run
project code during detection, probing, discovery or catalog reporting.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

from ..contracts import (
    AdapterContract,
    BuildTask,
    Operation,
    ToolchainStatus,
    VerificationStatus,
)

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        ".cache",
        ".idea",
        ".vscode",
        ".dart_tool",
        ".gradle",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".parcel-cache",
        "coverage",
        "htmlcov",
        "release",
        "out",
        "build",
        "dist",
        "target",
        "vendor",
        "bin",
        "obj",
        "Debug",
        "Release",
    }
)

MAX_SCAN_DEPTH = 4
MAX_SCAN_DIRS = 800
TYPED_OPERATIONS = tuple(op.value for op in Operation)
PROBE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SYSTEMROOT", "WINDIR")
MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def safe_probe_env() -> dict[str, str]:
    """Minimal environment for probing toolchain versions (no host secrets)."""
    env = {key: os.environ[key] for key in PROBE_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


def which(command: str, extra_path: Iterable[str] = ()) -> str | None:
    if not command or "\x00" in command:
        return None
    if "/" in command:
        candidate = Path(command).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None
    found = shutil.which(command, path=os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
    if found:
        return found
    for directory in extra_path:
        candidate = Path(directory) / command
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _version_line(stdout: str, stderr: str) -> str | None:
    for stream in (stdout, stderr):
        for line in stream.splitlines():
            cleaned = line.strip()
            if cleaned:
                return cleaned[:160]
    return None


@functools.lru_cache(maxsize=256)
def _probe_cached(
    executable: str,
    version_args: tuple[str, ...],
    path_value: str,
    cwd_value: str,
) -> tuple[int | None, str, str, str | None]:
    env = safe_probe_env()
    env["PATH"] = path_value
    try:
        completed = subprocess.run(
            [executable, *version_args],
            cwd=cwd_value,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "", "", f"{exc.__class__.__name__}: {exc}"[:160]
    return completed.returncode, completed.stdout, completed.stderr, None


def probe_toolchain(
    command: str,
    *,
    name: str | None = None,
    version_args: tuple[str, ...] = ("--version",),
    required: bool = True,
    extra_path: Iterable[str] = (),
    cwd: Path | None = None,
    executable: str | None = None,
    require_success: bool = False,
) -> ToolchainStatus:
    """Probe one installed toolchain without executing project code."""
    label = name or command
    resolved = executable or which(command, extra_path)
    if not resolved:
        return ToolchainStatus(
            name=label,
            required=required,
            installed=False,
            detail=f"{command} not found on PATH",
        )
    path_value = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    cwd_value = str(cwd or Path.cwd())
    returncode, stdout, stderr, error = _probe_cached(resolved, version_args, path_value, cwd_value)
    version = _version_line(stdout, stderr)
    detail = error
    installed = True
    if returncode is not None and returncode != 0:
        installed = False if require_success else True
        if detail is None:
            detail = version or f"version probe exited {returncode}"
        if require_success:
            version = None
    return ToolchainStatus(
        name=label,
        required=required,
        installed=installed,
        version=version,
        path=resolved,
        detail=detail,
    )


def module_probe(
    python_executable: str,
    module: str,
    *,
    name: str | None = None,
    required: bool = False,
) -> ToolchainStatus:
    """Check an importable Python module with the selected interpreter."""
    label = name or module
    if not MODULE_NAME_RE.match(module):
        return ToolchainStatus(name=label, required=required, installed=False, detail="invalid module name")
    if not which(python_executable):
        return ToolchainStatus(
            name=label,
            required=required,
            installed=False,
            detail=f"python executable not found: {python_executable}",
        )
    code = f"import {module}; print(getattr({module}, '__version__', 'installed'))"
    returncode, stdout, stderr, error = _probe_cached(
        python_executable, ("-c", code), os.environ.get("PATH", ""), str(Path.cwd())
    )
    ok = returncode == 0 and error is None
    version = _version_line(stdout, stderr) if ok else None
    detail = error
    if detail is None and not ok:
        detail = _version_line(stdout, stderr) or f"import probe exited {returncode}"
    return ToolchainStatus(
        name=label,
        required=required,
        installed=bool(ok),
        version=version,
        path=python_executable,
        detail=detail,
    )


def load_toml(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        parsed = tomllib.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - malformed manifests are ignored safely
        return {}
    return parsed if isinstance(parsed, dict) else {}


def load_json(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def project_rel_path(workspace_root: Path, project_dir: Path) -> str:
    try:
        rel = project_dir.resolve().relative_to(workspace_root.resolve())
    except ValueError:
        return "."
    return "." if rel == Path(".") else rel.as_posix()


def project_python(workspace_root: Path, project_dir: Path) -> str:
    """Choose the project's Python environment without installing anything."""
    candidates = (
        project_dir / ".venv" / "bin" / "python",
        project_dir / ".venv" / "Scripts" / "python.exe",
        workspace_root / ".venv" / "bin" / "python",
        workspace_root / ".venv" / "Scripts" / "python.exe",
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return sys.executable or "python3"


def make_task(
    *,
    adapter_id: str,
    project: str,
    project_dir: Path,
    operation: Operation | str,
    label: str,
    argv: Iterable[str],
    setup_argv: Iterable[str] = (),
    task_suffix: str | None = None,
    source: str = "adapter",
    trusted: bool = True,
    downloads: bool = False,
    requires_approval: bool | None = None,
    timeout_seconds: int = 120,
    artifacts: Iterable[str] = (),
    env: dict[str, str] | None = None,
    available: bool = True,
    unavailable_reason: str | None = None,
    variant: str = "default",
    target: str | None = None,
) -> BuildTask:
    op = operation.value if isinstance(operation, Operation) else str(operation)
    suffix = task_suffix or re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-").lower() or "default"
    variant_id = str(variant or "default")
    task_id = f"{adapter_id}:{op}:{suffix}"
    if variant_id != "default":
        task_id = f"{task_id}:{variant_id}"
    require = (not trusted or downloads) if requires_approval is None else requires_approval
    rel = project_dir.as_posix()
    if project == ".":
        rel = "."
    return BuildTask(
        task_id=task_id,
        project=project,
        adapter=adapter_id,
        operation=op,
        label=label,
        argv=tuple(str(arg) for arg in argv),
        cwd=rel,
        setup_argv=tuple(str(arg) for arg in setup_argv),
        source=source,
        trusted=bool(trusted),
        downloads=bool(downloads),
        requires_approval=bool(require),
        timeout_seconds=int(timeout_seconds),
        artifacts=tuple(str(item) for item in artifacts),
        env=dict(env or {}),
        available=bool(available),
        unavailable_reason=unavailable_reason,
        variant=variant_id,
        target=target,
    )


def validation_errors_for_task(task: BuildTask, workspace_root: Path) -> list[str]:
    errors: list[str] = []
    if task.operation not in TYPED_OPERATIONS:
        errors.append(f"unknown operation: {task.operation}")
    if not task.argv:
        errors.append("argv must not be empty")
    for field_name, values in (("argv", task.argv), ("setup_argv", task.setup_argv)):
        for value in values:
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{field_name} contains an empty argument")
                break
            if "\x00" in value or "\n" in value or "\r" in value:
                errors.append(f"{field_name} contains a control character")
                break
        if values and any(ch in values[0] for ch in ";|&><`$"):
            errors.append(f"{field_name}[0] contains shell control characters")
        if values and Path(values[0]).name.lower() in {"sh", "bash", "zsh", "dash", "ksh", "pwsh", "powershell", "cmd"}:
            if any(arg.lower() in {"-c", "/c", "-command", "-encodedcommand"} for arg in values[1:]):
                errors.append(f"{field_name} invokes an unrestricted shell command")
    if task.cwd:
        cwd = (workspace_root / task.cwd).resolve()
        root = workspace_root.resolve()
        if not cwd.is_relative_to(root):
            errors.append("cwd escapes the workspace root")
        elif not cwd.is_dir():
            errors.append(f"cwd does not exist: {task.cwd}")
    if task.project:
        project_dir = (workspace_root / task.project).resolve()
        root = workspace_root.resolve()
        if not project_dir.is_relative_to(root):
            errors.append("project escapes the workspace root")
        elif not project_dir.is_dir():
            errors.append(f"project does not exist: {task.project}")
    for pattern in task.artifacts:
        if not isinstance(pattern, str) or not pattern:
            errors.append("artifact pattern must be a non-empty string")
            break
        candidate = Path(pattern)
        if candidate.is_absolute() or ".." in candidate.parts:
            errors.append(f"artifact pattern escapes project: {pattern}")
            break
    for key, value in task.env.items():
        if not isinstance(key, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            errors.append(f"invalid env key: {key}")
        if not isinstance(value, str) or "\x00" in value:
            errors.append(f"invalid env value for {key}")
    if not task.available and task.unavailable_reason:
        errors.append(task.unavailable_reason)
    elif not task.available:
        errors.append("task is unavailable")
    return errors


class BaseAdapter:
    """Convenience base for built-in adapters implementing AdapterContract."""

    id = "base"
    name = "Base"
    ecosystems: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    implemented = True
    verified_ecosystems: tuple[str, ...] = ()

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        markers = getattr(self, "markers", ())
        return [marker for marker in markers if (project_dir / marker).exists()]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:  # pragma: no cover - overridden
        return False

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:  # pragma: no cover - overridden
        return []

    def supported_operations(self, project_dir: Path) -> tuple[str, ...]:
        return tuple(self.operations)

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:  # pragma: no cover - overridden
        return []

    def validate_task(self, project_dir: Path, task: BuildTask) -> list[str]:
        # Generic validation runs in the registry; adapter-specific checks can
        # add details here.
        return []

    def verification_map(self, project_dir: Path, toolchains: list[ToolchainStatus] | None = None) -> dict[str, str]:
        if not self.implemented:
            return {eco: VerificationStatus.NOT_IMPLEMENTED.value for eco in self.ecosystems}
        statuses = toolchains if toolchains is not None else self.probe(project_dir)
        missing_required = [item for item in statuses if item.required and not item.installed]
        result: dict[str, str] = {}
        for eco in self.ecosystems:
            if missing_required:
                result[eco] = VerificationStatus.MISSING_TOOLCHAIN.value
            elif eco in self.verified_ecosystems:
                result[eco] = VerificationStatus.VERIFIED.value
            else:
                result[eco] = VerificationStatus.IMPLEMENTED_UNVERIFIED.value
        return result

    def overall_status(self, project_dir: Path, toolchains: list[ToolchainStatus] | None = None) -> str:
        if not self.implemented:
            return VerificationStatus.NOT_IMPLEMENTED.value
        statuses = toolchains if toolchains is not None else self.probe(project_dir)
        if any(item.required and not item.installed for item in statuses):
            return VerificationStatus.MISSING_TOOLCHAIN.value
        if self.verified_ecosystems:
            return VerificationStatus.VERIFIED.value
        return VerificationStatus.IMPLEMENTED_UNVERIFIED.value

    def catalog_entry(self, workspace_root: Path, project_dir: Path, projects_detected: list[str]) -> dict[str, Any]:
        toolchains = self.probe(project_dir)
        verification = self.verification_map(project_dir, toolchains)
        return {
            "id": self.id,
            "name": self.name,
            "ecosystems": list(self.ecosystems),
            "status": self.overall_status(project_dir, toolchains),
            "verification": verification,
            "toolchains": [item.to_dict() for item in toolchains],
            "operations": list(self.operations),
            "implemented": bool(self.implemented),
            "projects_detected": projects_detected,
        }


__all__ = [
    "BaseAdapter",
    "MAX_SCAN_DEPTH",
    "MAX_SCAN_DIRS",
    "Operation",
    "SKIP_DIRS",
    "TYPED_OPERATIONS",
    "load_json",
    "load_toml",
    "make_task",
    "module_probe",
    "probe_toolchain",
    "project_python",
    "project_rel_path",
    "safe_probe_env",
    "validation_errors_for_task",
    "which",
]
