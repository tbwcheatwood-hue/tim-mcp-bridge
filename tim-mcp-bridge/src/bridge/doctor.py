"""Read-only doctor for the Tim MCP bridge launcher and its environment.

``python -m bridge.server --doctor`` (and ``scripts/run_bridge.sh --doctor``)
validate the launcher, Python, MCP SDK, workspace and state paths without
starting the MCP server and without creating any directory, database, audit
log, or other file. Diagnostics for normal MCP stdio runs never touch stdout;
this explicit command prints one JSON report to stdout.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from .sandbox import probe_toolchain_sandbox
from .workspace import BRIDGE_NAME, BridgeError, VERSION, load_project_config

MIN_PYTHON = (3, 10)


def _repo_root() -> Path:
    # tim-mcp-bridge/src/bridge/doctor.py -> repository root
    return Path(__file__).resolve().parents[3]


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _nearest_existing(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _parent_writable(path: Path) -> tuple[bool, str, str]:
    """Check whether ``path`` can be created/appended under an existing ancestor.

    Uses only stat/access checks. It never creates the target or its parents.
    """
    try:
        ancestor = _nearest_existing(path)
        if not ancestor.exists():
            return False, "no existing ancestor directory", str(ancestor)
        if not ancestor.is_dir():
            return False, f"nearest existing ancestor is not a directory: {ancestor}", str(ancestor)
        writable = os.access(ancestor, os.W_OK | os.X_OK)
        if writable:
            return True, f"writable: {ancestor}", str(ancestor)
        return False, f"not writable: {ancestor}", str(ancestor)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200], str(path)


def _check_directory_path(path: Path) -> tuple[bool, str, bool]:
    """Validate a directory path or its nearest existing parent, without creating it."""
    try:
        exists = path.exists()
        if exists:
            if not path.is_dir():
                return False, f"exists but is not a directory: {path}", True
            writable = os.access(path, os.W_OK | os.X_OK)
            return writable, ("writable directory" if writable else f"not writable: {path}"), True
        ok, detail, _ = _parent_writable(path)
        return ok, detail, False
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200], False


def _check_file_path(path: Path) -> tuple[bool, str, bool]:
    """Validate a state file path or its parent without creating anything."""
    try:
        exists = path.exists()
        if exists:
            if path.is_dir():
                return False, f"exists but is a directory: {path}", True
            writable = os.access(path, os.W_OK)
            return writable, ("writable file" if writable else f"not writable: {path}"), True
        ok, detail, _ = _parent_writable(path)
        return ok, detail, False
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200], False


def _check_mcp_sdk() -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        mcp_module = importlib.import_module("mcp")
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        info = {"importable": False, "version": None, "server_api": None}
        check = _check("mcp_sdk", False, f"import failed: {type(exc).__name__}: {str(exc)[:160]}")
        return info, check

    version: str | None = None
    try:
        version = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        version = str(getattr(mcp_module, "__version__", "") or "") or None

    server_api: str | None = None
    api_error: str | None = None
    try:
        from mcp.server.mcpserver import MCPServer  # noqa: F401

        server_api = "MCPServer"
    except Exception:  # pragma: no cover - depends on SDK generation
        try:
            from mcp.server.fastmcp import FastMCP  # noqa: F401

            server_api = "FastMCP"
        except Exception as exc:  # noqa: BLE001
            api_error = f"{type(exc).__name__}: {str(exc)[:120]}"

    info = {"importable": True, "version": version, "server_api": server_api}
    if server_api is None:
        return info, _check("mcp_sdk", False, f"MCP server API unavailable: {api_error}")
    return info, _check("mcp_sdk", True, f"mcp {version or 'unknown'} ({server_api})")


def _installed_launcher_from_state(data_path: Path) -> tuple[Path | None, str | None]:
    """Return an installed launcher path from install metadata, if present."""
    if os.environ.get("BRIDGE_DOCTOR_SKIP_INSTALLED") == "1":
        return None, None
    explicit = os.environ.get("BRIDGE_INSTALLED_LAUNCHER", "").strip()
    if explicit:
        return Path(explicit).expanduser(), None
    state_file = data_path / ".install_state.json"
    if not state_file.is_file():
        return None, None
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"cannot read install metadata {state_file}: {type(exc).__name__}"
    install = state.get("install") if isinstance(state, dict) else None
    launcher_value = install.get("launcher") if isinstance(install, dict) else None
    if isinstance(launcher_value, str) and launcher_value.strip():
        return Path(launcher_value).expanduser(), None
    return None, None


def _check_installed_launcher(
    path: Path,
    *,
    workspace_path: Path,
    data_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify an installed per-user launcher without creating files."""
    exists = path.is_file()
    executable = exists and os.access(path, os.X_OK)
    info: dict[str, Any] = {
        "path": str(path),
        "exists": exists,
        "executable": executable,
        "checked_by": "--doctor",
        "doctor_ok": False,
    }
    if not exists:
        return info, _check("installed_launcher", False, f"installed launcher missing: {path}")
    if not executable:
        return info, _check("installed_launcher", False, f"installed launcher is not executable: {path}")
    env = dict(os.environ)
    env["BRIDGE_DOCTOR_SKIP_INSTALLED"] = "1"
    env["BRIDGE_WORKSPACE"] = str(workspace_path)
    env["BRIDGE_DATA_DIR"] = str(data_path)
    try:
        completed = subprocess.run(
            [str(path), "--doctor"],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return info, _check("installed_launcher", False, f"installed launcher check failed: {info['error']}")
    doctor_ok = False
    detail = f"installed launcher --doctor failed (exit {completed.returncode})"
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        doctor_ok = bool(
            completed.returncode == 0
            and payload.get("doctor") is True
            and payload.get("writes_performed") is False
            and payload.get("ok") is True
        )
        if doctor_ok:
            detail = f"installed launcher --doctor passed: {path}"
        elif completed.returncode == 0 and payload.get("ok") is False:
            detail = f"installed launcher --doctor reported failing checks: {path}"
    info["doctor_ok"] = doctor_ok
    return info, _check("installed_launcher", doctor_ok, detail)


def build_report(
    *,
    launcher: Path | None = None,
    workspace: Path | None = None,
    data_dir: Path | None = None,
    installed_launcher: Path | None = None,
) -> dict[str, Any]:
    """Collect the read-only environment report without side effects."""
    repo_root = _repo_root()
    checks: list[dict[str, Any]] = []

    # -- launcher ----------------------------------------------------------
    launcher_path = launcher
    if launcher_path is None:
        env_launcher = os.environ.get("BRIDGE_LAUNCHER", "").strip()
        launcher_path = (
            Path(env_launcher).expanduser() if env_launcher else repo_root / "scripts" / "run_bridge.sh"
        )
    try:
        launcher_resolved = launcher_path.resolve()
        exists = launcher_path.is_file()
        executable = exists and os.access(launcher_path, os.X_OK)
        resolves_root = launcher_resolved.parent.parent == repo_root
        launcher_ok = bool(exists and executable and resolves_root)
        if not exists:
            detail = f"missing launcher: {launcher_path}"
        elif not executable:
            detail = f"launcher is not executable: {launcher_path}"
        elif not resolves_root:
            detail = (
                f"launcher does not resolve to repo root {repo_root}: "
                f"{launcher_resolved.parent.parent}"
            )
        else:
            detail = f"executable launcher for {repo_root}"
    except OSError as exc:
        launcher_resolved = launcher_path
        exists = executable = resolves_root = launcher_ok = False
        detail = f"{type(exc).__name__}: {exc}"[:200]
    launcher_info = {
        "path": str(launcher_path),
        "resolved_path": str(launcher_resolved),
        "repo_root": str(repo_root),
        "exists": exists,
        "executable": executable,
        "resolves_repo_root": resolves_root,
    }
    checks.append(_check("launcher", launcher_ok, detail))

    # -- python ------------------------------------------------------------
    supported_python = sys.version_info >= MIN_PYTHON
    python_version = ".".join(str(part) for part in sys.version_info[:3])
    python_info = {
        "version": python_version,
        "executable": sys.executable,
        "minimum": ".".join(str(part) for part in MIN_PYTHON),
        "supported": supported_python,
    }
    checks.append(
        _check(
            "python",
            supported_python,
            f"Python {python_version} (requires >= {python_info['minimum']})",
        )
    )

    # -- MCP SDK -----------------------------------------------------------
    mcp_info, mcp_check = _check_mcp_sdk()
    checks.append(mcp_check)

    # -- workspace ---------------------------------------------------------
    workspace_path = workspace
    if workspace_path is None:
        configured = os.environ.get("BRIDGE_WORKSPACE", "").strip()
        workspace_path = Path(configured).expanduser() if configured else repo_root
    workspace_path = workspace_path.expanduser().resolve()
    workspace_exists = workspace_path.is_dir()
    workspace_info = {"path": str(workspace_path), "exists": workspace_exists}
    checks.append(
        _check(
            "workspace",
            workspace_exists,
            f"{workspace_path} exists and is a directory"
            if workspace_exists
            else f"workspace missing or not a directory: {workspace_path}",
        )
    )

    # -- sandbox (read-only probe) ----------------------------------------
    sandbox_info = probe_toolchain_sandbox()
    sandbox_ok = bool(sandbox_info.get("ok"))
    checks.append(
        _check(
            "sandbox",
            sandbox_ok,
            str(sandbox_info.get("detail") or "sandbox probe failed"),
        )
    )

    # -- project config (optional, read-only) -----------------------------
    config_info: dict[str, Any] | None = None
    configured_project = os.environ.get("BRIDGE_PROJECT_CONFIG", "").strip()
    if configured_project:
        config_path = Path(configured_project).expanduser()
        try:
            loaded = load_project_config(config_path, workspace_path)
            tasks = sorted(str(name) for name in loaded["tasks"])
            config_info = {
                "path": str(loaded["config_path"]),
                "project_root": str(loaded["project_root"]),
                "tasks": tasks,
                "valid": True,
            }
            checks.append(
                _check(
                    "project_config",
                    True,
                    f"valid project config: {loaded['config_path']} ({len(tasks)} tasks)",
                )
            )
        except (BridgeError, OSError) as exc:
            detail = getattr(exc, "message", None) or str(exc)
            config_info = {
                "path": str(config_path),
                "valid": False,
                "error": detail,
            }
            checks.append(
                _check("project_config", False, f"invalid project config: {detail}")
            )

    # -- state paths (no creation) ----------------------------------------
    if data_dir is not None:
        data_path = data_dir
    else:
        configured_data = os.environ.get("BRIDGE_DATA_DIR", "").strip()
        data_path = (
            Path(configured_data).expanduser() if configured_data else workspace_path / "data"
        )
    data_path = data_path.expanduser().resolve()

    configured_memory = os.environ.get("BRIDGE_MEMORY_DB", "").strip()
    memory_path = (
        Path(configured_memory).expanduser().resolve() if configured_memory else data_path / "memory.db"
    )
    configured_audit = os.environ.get("BRIDGE_AUDIT_LOG", "").strip()
    audit_path = (
        Path(configured_audit).expanduser().resolve()
        if configured_audit
        else data_path / "bridge_audit.jsonl"
    )
    runs_path = data_path / "bridge_runs.jsonl"

    data_ok, data_detail, data_exists = _check_directory_path(data_path)
    memory_ok, memory_detail, memory_exists = _check_file_path(memory_path)
    audit_ok, audit_detail, audit_exists = _check_file_path(audit_path)
    runs_ok, runs_detail, runs_exists = _check_file_path(runs_path)
    state_ok = bool(data_ok and memory_ok and audit_ok and runs_ok)
    state_info = {
        "data_dir": str(data_path),
        "data_dir_exists": data_exists,
        "data_dir_detail": data_detail,
        "memory_db": str(memory_path),
        "memory_db_exists": memory_exists,
        "memory_db_detail": memory_detail,
        "audit_log": str(audit_path),
        "audit_log_exists": audit_exists,
        "audit_log_detail": audit_detail,
        "runs_log": str(runs_path),
        "runs_log_exists": runs_exists,
        "runs_log_detail": runs_detail,
    }
    checks.append(
        _check(
            "state_paths",
            state_ok,
            "state paths are valid; no files were created"
            if state_ok
            else f"invalid state path(s): data={data_detail}; memory={memory_detail}; "
            f"audit={audit_detail}; runs={runs_detail}",
        )
    )

    # -- installed per-user launcher (optional, read-only) ----------------
    installed_info: dict[str, Any] | None = None
    if installed_launcher is not None:
        installed_path = installed_launcher.expanduser()
        metadata_error = None
    else:
        installed_path, metadata_error = _installed_launcher_from_state(data_path)
    if metadata_error is not None:
        installed_info = {"path": None, "exists": False, "executable": False, "doctor_ok": False, "error": metadata_error}
        checks.append(_check("installed_launcher", False, metadata_error))
    elif installed_path is not None:
        installed_info, installed_check = _check_installed_launcher(
            installed_path,
            workspace_path=workspace_path,
            data_path=data_path,
        )
        checks.append(installed_check)

    return {
        "ok": all(item["ok"] for item in checks),
        "doctor": True,
        "bridge": BRIDGE_NAME,
        "version": VERSION,
        "writes_performed": False,
        "checks": checks,
        "launcher": launcher_info,
        "installed_launcher": installed_info,
        "python": python_info,
        "mcp_sdk": mcp_info,
        "workspace": workspace_info,
        "sandbox": sandbox_info,
        "project_config": config_info,
        "state": state_info,
    }


def run_doctor(argv: list[str] | None = None) -> int:
    """CLI entry point for ``--doctor``; prints JSON and returns 0/1."""
    parser = argparse.ArgumentParser(
        prog="tim-mcp-bridge --doctor",
        description="Verify the bridge launcher and environment without writing state.",
    )
    parser.add_argument("--launcher", type=Path, default=None, help="Launcher script to verify")
    parser.add_argument(
        "--installed-launcher",
        type=Path,
        default=None,
        help="Optional per-user launcher script to verify",
    )
    parser.add_argument("--workspace", type=Path, default=None, help="Workspace root to verify")
    parser.add_argument("--data-dir", type=Path, default=None, help="State directory to verify")
    args = parser.parse_args(argv)
    report = build_report(
        launcher=args.launcher,
        workspace=args.workspace,
        data_dir=args.data_dir,
        installed_launcher=args.installed_launcher,
    )
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=False) + "\n")
    sys.stdout.flush()
    return 0 if report["ok"] else 1


__all__ = ["build_report", "run_doctor"]
