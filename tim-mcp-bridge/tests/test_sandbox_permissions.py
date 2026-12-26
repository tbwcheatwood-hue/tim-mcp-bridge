"""Isolation, coding-mode permission and sandbox tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.permissions import (  # noqa: E402
    allowed_operations,
    require_operation,
    safe_child_env,
)
from bridge.sandbox import (  # noqa: E402
    SandboxError,
    _normalize_executable,
    prepare_command,
    sandbox_status,
)
from bridge.workspace import BridgeError, Workspace  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "BRIDGE_DATA_DIR",
        "BRIDGE_ALLOWED_OPERATIONS",
        "BRIDGE_ALLOW_OPERATIONS",
        "BRIDGE_SANDBOX",
        "BRIDGE_READ_ONLY",
    ):
        monkeypatch.delenv(key, raising=False)
    from bridge import sandbox

    sandbox._STATUS_CACHE.clear()


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    app = workspace / "app"
    (app / "tests").mkdir(parents=True)
    (workspace / "readme.md").write_text("# ws\n", encoding="utf-8")
    (app / "main.py").write_text("print('hello')\n", encoding="utf-8")
    (app / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    return workspace


def _run_script(cmd, script: str, *, env: dict[str, str] | None = None):
    import subprocess

    argv = ["/bin/sh", "-c", script]
    prepared = prepare_command(
        argv,
        workspace_root=cmd["root"],
        cwd=cmd["cwd"],
        write_paths=cmd.get("write_paths", []),
        env=env,
        extra_ro_paths=cmd.get("extra_ro_paths", []),
    )
    try:
        return subprocess.run(
            prepared.argv,
            env=prepared.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        prepared.cleanup()


def test_sandbox_status_reports_real_bwrap_isolation() -> None:
    status = sandbox_status(refresh=True)
    assert status["available"] is True, status
    assert status["backend"] == "bwrap"
    assert status["network"] == "disabled"
    assert status["filesystem"] == "restricted"
    assert status["mode"] == "auto"


def test_prepare_command_disables_network_and_limits_filesystem(root: Path, tmp_path: Path) -> None:
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("TOP-SECRET\n", encoding="utf-8")
    code = (
        "import os, socket, sys\n"
        "print('home=' + os.environ.get('HOME',''))\n"
        "print('tmp=' + os.environ.get('TMPDIR',''))\n"
        "print('secret_env=' + str(os.environ.get('AWS_SECRET_ACCESS_KEY')))\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', 9), timeout=0.2)\n"
        "    print('network=open')\n"
        "except OSError as exc:\n"
        "    print('network=blocked:' + exc.__class__.__name__)\n"
        "print('workspace_read=' + open('main.py').read().strip())\n"
        "print('outside_read=' + str(os.path.exists(sys.argv[1])))\n"
        "open('written.txt', 'w').write('ok\\n')\n"
        "try:\n"
        "    open(os.path.join(os.path.dirname(os.getcwd()), 'readme.md'), 'w').write('bad')\n"
        "    print('root_write=open')\n"
        "except OSError as exc:\n"
        "    print('root_write=blocked:' + exc.__class__.__name__)\n"
    )
    prepared = prepare_command(
        [sys.executable, "-c", code, str(secret)],
        workspace_root=root,
        cwd=root / "app",
        write_paths=[root / "app"],
    )
    try:
        import subprocess

        env = dict(prepared.env, AWS_SECRET_ACCESS_KEY="host-secret-value")
        completed = subprocess.run(
            prepared.argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        scratch = prepared.scratch_dir
        prepared.cleanup()
    assert completed.returncode == 0, completed.stderr
    out = completed.stdout
    assert "home=/bridge-scratch/home" in out
    assert "tmp=/bridge-scratch/tmp" in out
    assert "secret_env=None" in out
    assert "network=blocked:" in out
    assert "workspace_read=print('hello')" in out
    assert "outside_read=False" in out
    assert "root_write=blocked:" in out
    assert (root / "app" / "written.txt").read_text(encoding="utf-8") == "ok\n"
    assert (root / "readme.md").read_text(encoding="utf-8") == "# ws\n"
    assert scratch is not None and not scratch.exists()


def test_prepare_command_mounts_symlinked_interpreter_prefix(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bridge import sandbox

    real_prefix = Path(sys.prefix).resolve()
    alias = tmp_path / "venv-alias"
    alias.symlink_to(real_prefix, target_is_directory=True)
    interpreter = alias / Path(sys.executable).relative_to(sys.prefix)
    script_dir = tmp_path / "srv"
    script_dir.mkdir()
    script = script_dir / "script.py"
    script.write_text(
        f"#!{interpreter}\nprint('alias-interpreter-ok')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(sandbox, "sys_prefix", lambda: str(alias))

    prepared = prepare_command(
        [str(script)],
        workspace_root=root,
        cwd=root / "app",
        extra_ro_paths=[script_dir],
    )
    try:
        completed = subprocess.run(
            prepared.argv,
            env=prepared.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        prepared.cleanup()
    assert completed.returncode == 0, completed.stderr
    assert "alias-interpreter-ok" in completed.stdout


def test_prepare_command_network_opt_in(root: Path) -> None:
    isolated = prepare_command(
        [sys.executable, "-c", "pass"],
        workspace_root=root,
        cwd=root / "app",
    )
    try:
        assert isolated.network == "disabled"
        assert "--unshare-net" in isolated.argv
    finally:
        isolated.cleanup()
    networked = prepare_command(
        [sys.executable, "-c", "pass"],
        workspace_root=root,
        cwd=root / "app",
        allow_network=True,
    )
    try:
        assert networked.network == "host"
        assert "--unshare-net" not in networked.argv
        assert networked.isolated is True
    finally:
        networked.cleanup()


def test_prepare_command_preserves_non_secret_overrides_only(root: Path) -> None:
    code = (
        "import os\n"
        "print('flag=' + str(os.environ.get('TASK_FLAG')))\n"
        "print('secret=' + str(os.environ.get('AWS_SECRET_ACCESS_KEY')))\n"
        "print('home=' + os.environ.get('HOME',''))\n"
    )
    prepared = prepare_command(
        [sys.executable, "-c", code],
        workspace_root=root,
        cwd=root / "app",
        env={
            "TASK_FLAG": "enabled",
            "AWS_SECRET_ACCESS_KEY": "must-not-pass",
            "BRIDGE_READ_ONLY": "false",
            "HOME": "/host-home",
        },
    )
    try:
        import subprocess

        completed = subprocess.run(
            prepared.argv,
            env=prepared.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        prepared.cleanup()
    assert completed.returncode == 0, completed.stderr
    assert "flag=enabled" in completed.stdout
    assert "secret=None" in completed.stdout
    assert "home=/bridge-scratch/home" in completed.stdout


def test_prepare_command_rejects_outside_cwd_and_write_path(root: Path, tmp_path: Path) -> None:
    with pytest.raises(SandboxError) as cwd_error:
        prepare_command(["/bin/true"], workspace_root=root, cwd=tmp_path)
    assert cwd_error.value.code == "SANDBOX_PATH_DENIED"
    with pytest.raises(SandboxError) as write_error:
        prepare_command(
            ["/bin/true"],
            workspace_root=root,
            cwd=root / "app",
            write_paths=[tmp_path],
        )
    assert write_error.value.code == "SANDBOX_PATH_DENIED"


def test_safe_child_env_filters_host_secrets_and_home() -> None:
    env = safe_child_env(
        {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": "/home/private",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "GITHUB_TOKEN": "token",
            "BRIDGE_TEST_SECRET": "hidden",
            "TMPDIR": "/tmp",
        }
    )
    assert env == {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def test_sandbox_fails_closed_when_disabled_and_unisolated_is_explicit(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_SANDBOX", "off")
    status = sandbox_status(refresh=True)
    assert status["available"] is False
    assert status["backend"] == "none"
    assert status["network"] == "host"
    with pytest.raises(SandboxError) as excinfo:
        prepare_command(
            ["/bin/true"],
            workspace_root=root,
            cwd=root / "app",
        )
    assert excinfo.value.code == "SANDBOX_UNAVAILABLE"
    command = prepare_command(
        ["/bin/true"],
        workspace_root=root,
        cwd=root / "app",
        allow_unisolated=True,
    )
    try:
        assert command.isolated is False
        assert command.backend == "none"
        assert command.scratch_dir is not None
        assert command.scratch_dir.exists()
    finally:
        scratch = command.scratch_dir
        command.cleanup()
    assert scratch is not None and not scratch.exists()

    ws = Workspace(root=root, read_only=False, write_allow=("app",))
    with pytest.raises(BridgeError) as error:
        ws._execute(
            [sys.executable, "-c", "print('x')"],
            cwd=root / "app",
            timeout=5,
            label="app:no-sandbox",
            tool="ide_run_task",
            kind="task",
        )
    assert error.value.code == "SANDBOX_UNAVAILABLE"


def test_operation_allowlist_and_approval_gate(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test, build, nonsense")
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    assert ws.allowed_operations == ["test", "build"]
    assert allowed_operations() == ["test", "build"]
    assert ws.policy()["coding_mode"] is True
    assert ws.policy()["allowed_operations"] == ["test", "build"]
    assert ws.policy()["sandbox"]["backend"] == "bwrap"
    assert ws.require_operation("test", approve=True) == "test"
    with pytest.raises(BridgeError) as not_allowed:
        ws.require_operation("package", approve=True)
    assert not_allowed.value.code == "OPERATION_NOT_ALLOWED"
    with pytest.raises(BridgeError) as approval:
        ws.require_operation("test", approve=False)
    assert approval.value.code == "APPROVAL_REQUIRED"
    with pytest.raises(BridgeError) as unknown:
        ws.require_operation("nonsense", approve=True)
    assert unknown.value.code == "INVALID_OPERATION"

    read_only = Workspace(root=root, read_only=True, write_allow=("app",))
    with pytest.raises(BridgeError) as ro:
        read_only.require_operation("test", approve=True)
    assert ro.value.code == "READ_ONLY"

    no_scope = Workspace(root=root, read_only=False, write_allow=())
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    no_scope.allowed_operations = ["test"]
    with pytest.raises(BridgeError) as scope:
        require_operation(no_scope, "test", approve=True)
    assert scope.value.code == "WRITE_SCOPE"


def test_default_policy_has_no_allowed_operations_and_read_only_default(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BRIDGE_READ_ONLY", raising=False)
    ws = Workspace(root=root, write_allow=("app",))
    policy = ws.policy()
    assert policy["read_only"] is True
    assert policy["coding_mode"] is False
    assert policy["allowed_operations"] == []
    assert "sandbox" in policy
    assert ws.health()["sandbox"]["available"] is True


def test_workspace_execute_runs_isolated_and_writes_only_allowed_scope(root: Path) -> None:
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    code = (
        "import os, sys\n"
        "print('sandbox_home=' + os.environ.get('HOME',''))\n"
        "open('task-output.txt', 'w').write('ok')\n"
        "try:\n"
        "    open(os.path.join(os.path.dirname(os.getcwd()), 'readme.md'), 'w').write('bad')\n"
        "    print('root_write=open')\n"
        "except OSError as exc:\n"
        "    print('root_write=blocked:' + exc.__class__.__name__)\n"
    )
    result = ws._execute(
        [sys.executable, "-c", code],
        cwd=root / "app",
        timeout=20,
        label="app:isolated",
        tool="ide_run_task",
        kind="task",
    )
    assert result["status"] == "completed", result
    assert result["exit_code"] == 0
    assert result["sandbox"]["backend"] == "bwrap"
    assert result["sandbox"]["isolated"] is True
    assert result["sandbox"]["network"] == "disabled"
    assert "sandbox_home=/bridge-scratch/home" in result["stdout"]
    assert "root_write=blocked:" in result["stdout"]
    assert (root / "app" / "task-output.txt").read_text(encoding="utf-8") == "ok"
    assert (root / "readme.md").read_text(encoding="utf-8") == "# ws\n"


def test_workspace_run_task_passes_through_sandbox(root: Path) -> None:
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    result = ws.run_task(project="app", task="pytest", approve=True, timeout_seconds=60)
    assert result["status"] == "completed", result
    assert result["exit_code"] == 0, result
    assert result["sandbox"]["isolated"] is True
    assert "1 passed" in result["stdout"]


def test_read_only_memory_propose_opt_in_remains_off_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "src"))
    from ide_server.config import Settings, load_settings

    assert Settings(repo_root=REPO_ROOT).memory_propose_enabled is False
    monkeypatch.setenv("IDE_REPO_ROOT", str(REPO_ROOT))
    monkeypatch.delenv("BRIDGE_MEMORY_PROPOSE_ENABLED", raising=False)
    assert load_settings().memory_propose_enabled is False
    monkeypatch.setenv("BRIDGE_MEMORY_PROPOSE_ENABLED", "true")
    assert load_settings().memory_propose_enabled is True


def test_executable_normalization_keeps_real_venv_active(tmp_path: Path) -> None:
    venv = tmp_path / "isolated-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=20)
    alias = tmp_path / "alias"
    alias.symlink_to(venv, target_is_directory=True)
    exe = alias / "bin" / "python"
    normalized = _normalize_executable(str(exe), tmp_path)
    assert Path(normalized) == venv / "bin" / "python"
    launched = subprocess.run(
        [normalized, "-c", "import sys; print(sys.prefix)"],
        check=True, capture_output=True, text=True, timeout=10,
    )
    assert Path(launched.stdout.strip()) == venv
