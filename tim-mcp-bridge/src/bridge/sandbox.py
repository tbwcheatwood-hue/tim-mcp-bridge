"""Filesystem and network isolation for project code and build scripts.

On Linux the bridge uses bubblewrap (``bwrap``) when available to run project
code with:

* a private mount namespace where only system directories and safe toolchain
  roots are visible read-only;
* the workspace root read-only, with only explicitly allowed write paths
  mounted read-write;
* an empty private HOME and scratch TMPDIR;
* no host network namespace (``--unshare-net``) by default and no host
  IPC/UTS/cgroups. An explicit ``allow_network=True`` keeps the network host
  namespace for operator-approved servers and detached dev servers.

The sandbox fails closed when isolation cannot be established. Setting
``BRIDGE_SANDBOX=off`` disables it only for an explicit caller that passes
``allow_unisolated=True`` (used by isolated diagnostics/tests, never by default
code execution).

This module is standard-library only.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Sequence

from .permissions import is_secret_env_key, safe_child_env

SANDBOX_MODES = frozenset({"auto", "bwrap", "off"})
_STATUS_CACHE: dict[str, dict[str, object]] = {}
_SAFE_HOME_OPT_IN = False


class SandboxError(RuntimeError):
    """Raised when the bridge cannot establish the requested isolation."""

    def __init__(self, message: str, code: str = "SANDBOX_UNAVAILABLE") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class SandboxCommand:
    """Prepared process command with optional private scratch directory."""

    argv: list[str]
    env: dict[str, str]
    backend: str
    isolated: bool
    scratch_dir: Path | None = None
    write_paths: list[Path] = field(default_factory=list)
    network: str = "disabled"

    def cleanup(self) -> None:
        """Remove the private scratch directory, if one was created."""
        if self.scratch_dir is not None:
            path = self.scratch_dir
            self.scratch_dir = None
            shutil.rmtree(path, ignore_errors=True)


def _mode() -> str:
    raw = os.environ.get("BRIDGE_SANDBOX", "auto").strip().lower()
    if raw not in SANDBOX_MODES:
        return "auto"
    return raw


def _bwrap_path() -> str | None:
    return shutil.which("bwrap")


def _probe_bwrap(binary: str) -> tuple[bool, str]:
    try:
        completed = subprocess.run(
            [binary, "--ro-bind", "/", "/", "--unshare-net", "--", "/bin/true"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=safe_child_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{exc.__class__.__name__}: {str(exc)[:160]}"
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:200]
        return False, detail or f"bwrap probe exited {completed.returncode}"
    return True, "bubblewrap probe succeeded"


def sandbox_status(refresh: bool = False) -> dict[str, object]:
    """Return the current sandbox capability without starting project code."""
    mode = _mode()
    if not refresh and mode in _STATUS_CACHE:
        return dict(_STATUS_CACHE[mode])
    if mode == "off":
        status: dict[str, object] = {
            "available": False,
            "backend": "none",
            "network": "host",
            "filesystem": "host",
            "mode": "off",
            "detail": "sandbox disabled by BRIDGE_SANDBOX=off",
        }
    else:
        binary = _bwrap_path()
        if binary is None:
            status = {
                "available": False,
                "backend": "none",
                "network": "host",
                "filesystem": "host",
                "mode": mode,
                "detail": "bubblewrap (bwrap) not found on PATH",
            }
        else:
            ok, detail = _probe_bwrap(binary)
            status = {
                "available": bool(ok),
                "backend": "bwrap" if ok else "none",
                "network": "disabled" if ok else "host",
                "filesystem": "restricted" if ok else "host",
                "mode": mode,
                "bwrap_path": binary,
                "detail": detail,
            }
    _STATUS_CACHE[mode] = dict(status)
    return dict(status)


def probe_toolchain_sandbox() -> dict[str, object]:
    """Run a tiny read-only sandbox probe with the bridge interpreter.

    This verifies that bwrap can start and that the literal interpreter path
    and its toolchain roots are visible in the sandbox. It creates no files.
    """
    status = sandbox_status(refresh=True)
    info: dict[str, object] = dict(status)
    info["interpreter"] = sys.executable
    info["ok"] = False
    binary = _bwrap_path()
    if not status.get("available") or status.get("backend") != "bwrap" or binary is None:
        info["detail"] = str(status.get("detail") or "bubblewrap unavailable")
        return info
    argv = [
        binary,
        "--die-with-parent",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--unshare-net",
    ]
    for path in _system_ro_paths():
        _add_bind(argv, "--ro-bind", path)
    argv.extend(["--dev", "/dev", "--proc", "/proc"])
    for path in _toolchain_ro_paths():
        _add_bind(argv, "--ro-bind", path)
    argv.extend(
        [
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/local/bin:/usr/bin:/bin",
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            "print('ok')",
        ]
    )
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=safe_child_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        info["detail"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return info
    if completed.returncode == 0 and "ok" in (completed.stdout or ""):
        info["ok"] = True
        info["detail"] = "bubblewrap sandbox can run the bridge interpreter"
    else:
        detail = (completed.stderr or completed.stdout or "").strip()[:200]
        info["detail"] = detail or f"sandbox probe exited {completed.returncode}"
    return info


def _system_ro_paths() -> list[Path]:
    candidates = [Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"), Path("/sbin"), Path("/etc"), Path("/opt")]
    result: list[Path] = []
    for candidate in candidates:
        try:
            if candidate.exists() and candidate.resolve() not in {p.resolve() for p in result}:
                result.append(candidate)
        except OSError:
            continue
    return result


def _toolchain_ro_paths() -> list[Path]:
    """Read-only toolchain roots safe to expose (never the whole HOME)."""
    candidates: list[Path] = []
    home = Path.home()
    for path in (
        home / ".local" / "bin",
        home / ".local" / "opt",
        home / ".cargo" / "bin",
        home / ".cargo" / "registry",
        home / ".rustup",
        Path("/usr/local"),
        Path("/opt"),
    ):
        if path.exists():
            candidates.append(path)
    # Bind the venv prefix used by the running bridge interpreter so project
    # commands that invoke sys.executable keep their installed packages. Keep
    # both the literal prefix and its resolved target: a venv can be reached
    # through a symlink, and shebangs or Makefiles may use either path.
    raw_prefix = Path(sys_prefix())
    prefix_candidates: list[Path] = [raw_prefix]
    try:
        resolved_prefix = raw_prefix.resolve()
    except OSError:
        resolved_prefix = None
    if resolved_prefix is not None and resolved_prefix != raw_prefix:
        prefix_candidates.append(resolved_prefix)
    for prefix in prefix_candidates:
        try:
            resolved = prefix.resolve()
        except OSError:
            continue
        if prefix.exists() and not any(
            resolved == p or resolved.is_relative_to(p.resolve())
            for p in [Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"), Path("/opt")]
        ):
            candidates.append(prefix)
    # Also expose real toolchain locations resolved through symlinks in
    # ~/.local/bin (node, flutter, dart) without exposing sibling home data.
    for tool in ("node", "npm", "npx", "cargo", "rustc", "dart", "flutter", "php", "perl", "python3", "python"):
        found = shutil.which(tool)
        if not found:
            continue
        try:
            real = Path(found).resolve()
        except OSError:
            continue
        tool_candidates = [Path(found).parent, real.parent]
        # A toolchain installed under an opt-style tree (for example
        # ~/.local/opt/node/bin/node or .../flutter/bin/flutter) needs its
        # root read-only so libraries and helper commands remain visible,
        # even when the bridge process runs with a disposable HOME.
        if real.parent.name == "bin":
            tool_candidates.append(real.parent.parent)
        for candidate in tool_candidates:
            if candidate.exists() and not _is_sensitive_home_path(candidate):
                candidates.append(candidate)
    unique: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if _is_sensitive_home_path(resolved):
            continue
        key = Path(os.path.abspath(candidate))
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _is_sensitive_home_path(path: Path) -> bool:
    """Reject HOME itself and likely private user directories."""
    home = Path.home().resolve()
    try:
        resolved = path.resolve()
    except OSError:
        return True
    if resolved in {Path("/"), home}:
        return True
    try:
        rel = resolved.relative_to(home)
    except ValueError:
        return False
    private = {".ssh", ".gnupg", ".config", ".password-store", ".local/share", ".cache", "Documents", "Downloads", ".mozilla", ".thunderbird"}
    if not rel.parts:
        return True
    return rel.parts[0] in private


def sys_prefix() -> str:
    """Indirection kept tiny for tests and interpreters with unusual prefixes."""
    import sys

    return sys.prefix


def _resolve_inside(root: Path, candidate: Path) -> Path:
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise SandboxError(
            "path is outside the workspace root", "SANDBOX_PATH_DENIED"
        )
    return resolved


def _add_bind(argv: list[str], flag: str, source: Path, target: Path | None = None) -> None:
    if source.exists():
        argv.extend([flag, str(source), str(source if target is None else target)])


def _normalize_executable(raw: str, cwd: Path) -> str:
    """Keep Python virtual environments active when invoking a scoped command."""
    if "/" not in raw and os.sep not in raw:
        return raw
    executable = Path(raw).expanduser()
    candidate = executable if executable.is_absolute() else cwd / executable
    try:
        if not candidate.exists():
            return raw
        parent = candidate.parent.resolve()
        if (parent.parent / "pyvenv.cfg").is_file() and candidate.name.startswith("python"):
            # CPython checks for pyvenv.cfg relative to argv[0], not the base
            # binary to which the final symlink points.
            return str(parent / candidate.name)
        return str(candidate.resolve())
    except OSError:
        return raw


def prepare_command(
    argv: Sequence[str],
    *,
    workspace_root: Path,
    cwd: Path,
    write_paths: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
    allow_unisolated: bool = False,
    extra_ro_paths: Sequence[Path] = (),
    allow_network: bool = False,
) -> SandboxCommand:
    """Prepare a sandboxed command line and environment.

    Raises :class:`SandboxError` when isolation is unavailable unless the
    caller explicitly passes ``allow_unisolated=True``.
    """
    root = Path(workspace_root).expanduser().resolve()
    work_dir = Path(cwd).expanduser().resolve()
    if not root.is_dir():
        raise SandboxError("workspace root is missing", "SANDBOX_PATH_DENIED")
    if not work_dir.is_dir():
        raise SandboxError("working directory is missing", "SANDBOX_PATH_DENIED")
    if not work_dir.is_relative_to(root):
        raise SandboxError(
            "working directory is outside the workspace root", "SANDBOX_PATH_DENIED"
        )

    allowed_writes: list[Path] = []
    for raw in write_paths:
        candidate = Path(raw).expanduser()
        resolved = _resolve_inside(root, candidate)
        if resolved.exists() and resolved not in allowed_writes:
            allowed_writes.append(resolved)

    # Normalize redundant or symlinked parent directories without discarding
    # a Python venv's launcher identity (its final symlink is significant).
    normalized_argv = [str(part) for part in argv]
    if normalized_argv:
        normalized_argv[0] = _normalize_executable(normalized_argv[0], work_dir)

    base_env = safe_child_env(os.environ)
    if env is not None:
        # Preserve explicit non-secret overrides from internal callers (for
        # example adapter task.env). Host secrets are never inherited and
        # secret-looking or reserved names are still dropped.
        for raw_key, raw_value in env.items():
            key = str(raw_key)
            if not key or not key.replace("_", "a").isalnum() or key[0].isdigit():
                continue
            if key in {"HOME", "TMPDIR", "TMP", "PWD", "OLDPWD"}:
                continue
            if key.startswith("BRIDGE_") and key not in {
                "BRIDGE_MODE",
                "BRIDGE_WORKSPACE",
                "BRIDGE_READ_ONLY",
            }:
                continue
            if is_secret_env_key(key):
                continue
            base_env[key] = str(raw_value)

    status = sandbox_status()
    if not status.get("available"):
        if not allow_unisolated:
            raise SandboxError(
                "isolated execution is unavailable: "
                + str(status.get("detail") or "bubblewrap unavailable")
                + "; install bubblewrap or explicitly allow unisolated test execution",
                "SANDBOX_UNAVAILABLE",
            )
        scratch = Path(tempfile.mkdtemp(prefix="bridge-sandbox-"))
        try:
            (scratch / "home").mkdir(mode=0o700)
            (scratch / "tmp").mkdir(mode=0o700)
        except OSError:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        unisolated_env = dict(base_env)
        unisolated_env["HOME"] = str(scratch / "home")
        unisolated_env["TMPDIR"] = str(scratch / "tmp")
        unisolated_env["TMP"] = str(scratch / "tmp")
        return SandboxCommand(
            argv=normalized_argv,
            env=unisolated_env,
            backend="none",
            isolated=False,
            scratch_dir=scratch,
            write_paths=allowed_writes,
            network="host",
        )

    binary = _bwrap_path()
    if binary is None:
        raise SandboxError("bubblewrap binary disappeared", "SANDBOX_UNAVAILABLE")
    scratch = Path(tempfile.mkdtemp(prefix="bridge-sandbox-"))
    try:
        (scratch / "home").mkdir(mode=0o700)
        (scratch / "tmp").mkdir(mode=0o700)
        sandbox_env = dict(base_env)
        sandbox_env["HOME"] = "/bridge-scratch/home"
        sandbox_env["TMPDIR"] = "/bridge-scratch/tmp"
        sandbox_env["TMP"] = "/bridge-scratch/tmp"

        # Keep the sandboxed child in the same process group as bwrap so the
        # supervisor's process-group termination also reaps project children.
        # (--new-session would move the child to a separate session.)
        bwrap: list[str] = [
            binary,
            "--die-with-parent",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup-try",
        ]
        if not allow_network:
            bwrap.append("--unshare-net")
        mounted: set[Path] = set()
        for path in _system_ro_paths():
            _add_bind(bwrap, "--ro-bind", path)
            try:
                mounted.add(path.resolve())
            except OSError:
                pass
        bwrap.extend(["--dev", "/dev", "--proc", "/proc"])
        for path in _toolchain_ro_paths():
            _add_bind(bwrap, "--ro-bind", path)
            try:
                mounted.add(path.resolve())
            except OSError:
                pass
        for path in extra_ro_paths:
            candidate = Path(path).expanduser()
            if not candidate.exists() or _is_sensitive_home_path(candidate):
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved in mounted or any(resolved.is_relative_to(item) for item in mounted):
                continue
            _add_bind(bwrap, "--ro-bind", resolved)
            mounted.add(resolved)
        # Private writable scratch at a fixed path that cannot collide with a
        # workspace located under /tmp.
        bwrap.extend(["--bind", str(scratch), "/bridge-scratch"])
        # Workspace is read-only by default; only allowed write paths are rw.
        bwrap.extend(["--ro-bind", str(root), str(root)])
        for path in allowed_writes:
            bwrap.extend(["--bind", str(path), str(path)])
        bwrap.extend(["--chdir", str(work_dir)])
        # Never let bubblewrap inherit the host process environment: only the
        # explicit safe --setenv entries below reach project code.
        bwrap.append("--clearenv")
        for key, value in sorted(sandbox_env.items()):
            bwrap.extend(["--setenv", key, value])
        bwrap.append("--")
        bwrap.extend(str(part) for part in normalized_argv)
        return SandboxCommand(
            argv=bwrap,
            env=sandbox_env,
            backend="bwrap",
            isolated=True,
            scratch_dir=scratch,
            write_paths=allowed_writes,
            network="host" if allow_network else "disabled",
        )
    except Exception:
        shutil.rmtree(scratch, ignore_errors=True)
        raise


__all__ = [
    "SANDBOX_MODES",
    "SandboxCommand",
    "SandboxError",
    "prepare_command",
    "probe_toolchain_sandbox",
    "sandbox_status",
]
