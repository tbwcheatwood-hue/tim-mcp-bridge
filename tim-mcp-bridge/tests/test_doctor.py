"""Read-only ``--doctor`` and launcher-path tests (no server start, no writes)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.install import install_launcher  # noqa: E402
from bridge.workspace import Workspace  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = REPO_ROOT / "scripts" / "run_bridge.sh"
VENV_DIR = Path(sys.prefix)


def _run(
    launcher: Path,
    *args: str,
    cwd: Path,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("BRIDGE_LAUNCHER", None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [str(launcher), *args],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _copy_repo_for_spaces(destination: Path) -> Path:
    """Create a minimal repo copy at a path with spaces, symlinking the venv."""
    scripts = destination / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(LAUNCHER, scripts / "run_bridge.sh")
    shutil.copytree(REPO_ROOT / "tim-mcp-bridge" / "src", destination / "tim-mcp-bridge" / "src")
    (destination / "tim-mcp-bridge" / "pyproject.toml").write_text(
        (REPO_ROOT / "tim-mcp-bridge" / "pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (destination / "tim-mcp-bridge" / ".venv").symlink_to(VENV_DIR)
    return destination


def test_doctor_reports_ok_without_creating_state_from_another_cwd(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace root"
    workspace.mkdir()
    elsewhere = tmp_path / "some other cwd"
    elsewhere.mkdir()
    state_dir = tmp_path / "state dir not yet" / "nested"
    existing_audit = REPO_ROOT / "data" / "bridge_audit.jsonl"
    existing_audit_before = existing_audit.read_bytes() if existing_audit.is_file() else None

    result = _run(
        LAUNCHER,
        "--doctor",
        cwd=elsewhere,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(state_dir),
        },
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["doctor"] is True
    assert report["writes_performed"] is False
    checks = {item["name"]: item for item in report["checks"]}
    assert set(checks) == {"launcher", "python", "mcp_sdk", "workspace", "sandbox", "state_paths"}
    assert all(item["ok"] for item in checks.values())
    assert report["sandbox"]["ok"] is True
    assert report["sandbox"]["backend"] == "bwrap"
    assert report["python"]["supported"] is True
    assert report["mcp_sdk"]["importable"] is True
    assert report["mcp_sdk"]["version"]
    assert report["workspace"]["path"] == str(workspace.resolve())
    assert report["state"]["data_dir"] == str(state_dir.resolve())
    assert report["state"]["memory_db"].endswith("memory.db")
    assert report["state"]["audit_log"].endswith("bridge_audit.jsonl")

    # The no-write doctor must not create the requested state directory or any
    # database/audit file in the workspace or checkout.
    assert not state_dir.exists()
    assert not (workspace / "data").exists()
    assert not (workspace / "data" / "bridge_audit.jsonl").exists()
    assert not (workspace / "data" / "memory.db").exists()
    # If the checkout already had a local audit ledger, doctor must not touch it.
    if existing_audit_before is None:
        assert not existing_audit.exists()
    else:
        assert existing_audit.read_bytes() == existing_audit_before


def test_doctor_works_from_path_with_spaces_and_symlink(tmp_path: Path) -> None:
    repo_copy = _copy_repo_for_spaces(tmp_path / "repo with spaces" / "tim bridge")
    launcher = repo_copy / "scripts" / "run_bridge.sh"
    workspace = tmp_path / "work space"
    workspace.mkdir()
    state_dir = tmp_path / "state space"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    result = _run(
        launcher,
        "--doctor",
        cwd=elsewhere,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(state_dir),
        },
    )
    assert result.returncode == 0, result.stderr + result.stdout
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["launcher"]["resolves_repo_root"] is True
    assert report["launcher"]["repo_root"] == str(repo_copy.resolve())
    assert not state_dir.exists()

    # Invoke through a symlink from yet another directory.
    link = tmp_path / "a link to run_bridge.sh"
    link.symlink_to(launcher)
    linked = _run(
        link,
        "--doctor",
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(state_dir),
        },
    )
    assert linked.returncode == 0, linked.stderr + linked.stdout
    linked_report = json.loads(linked.stdout)
    assert linked_report["ok"] is True
    assert linked_report["launcher"]["resolves_repo_root"] is True
    # Running via the symlink must still use the checkout root, not tmp_path.
    assert linked_report["workspace"]["path"] == str(workspace.resolve())
    assert not state_dir.exists()
    assert not (repo_copy / "data").exists()


def test_doctor_validates_project_config_without_writing_state(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    app = workspace / "app"
    app.mkdir(parents=True)
    config = workspace / "project.json"
    config.write_text(
        json.dumps({"project_root": "app", "tasks": {"check": {"argv": ["/bin/true"]}}}),
        encoding="utf-8",
    )
    state_dir = tmp_path / "state not yet"

    result = _run(
        LAUNCHER,
        "--doctor",
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(state_dir),
            "BRIDGE_PROJECT_CONFIG": str(config),
        },
    )
    assert result.returncode == 0, result.stderr + result.stdout
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["writes_performed"] is False
    assert report["project_config"]["valid"] is True
    assert report["project_config"]["project_root"] == str(app.resolve())
    assert report["project_config"]["tasks"] == ["check"]
    assert not state_dir.exists()

    bad = workspace / "bad-project.json"
    bad.write_text(
        json.dumps({"project_root": str(tmp_path.parent), "tasks": {}}),
        encoding="utf-8",
    )
    failed = _run(
        LAUNCHER,
        "--doctor",
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(state_dir),
            "BRIDGE_PROJECT_CONFIG": str(bad),
        },
    )
    assert failed.returncode == 1
    failed_report = json.loads(failed.stdout)
    failed_checks = {item["name"]: item for item in failed_report["checks"]}
    assert failed_checks["project_config"]["ok"] is False
    assert failed_report["project_config"]["valid"] is False
    assert not state_dir.exists()


def test_doctor_reports_missing_workspace_and_bad_state_without_side_effects(
    tmp_path: Path,
) -> None:
    missing_workspace = tmp_path / "missing workspace"
    missing_state = tmp_path / "missing state"

    result = _run(
        LAUNCHER,
        "--doctor",
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(missing_workspace),
            "BRIDGE_DATA_DIR": str(missing_state),
        },
    )
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["ok"] is False
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["workspace"]["ok"] is False
    assert "missing" in checks["workspace"]["detail"]
    assert not missing_workspace.exists()
    assert not missing_state.exists()

    blocker = tmp_path / "state-blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    before = blocker.read_bytes()
    invalid_state = _run(
        LAUNCHER,
        "--doctor",
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(tmp_path),
            "BRIDGE_DATA_DIR": str(blocker / "data"),
        },
    )
    assert invalid_state.returncode == 1
    invalid_report = json.loads(invalid_state.stdout)
    invalid_checks = {item["name"]: item for item in invalid_report["checks"]}
    assert invalid_checks["state_paths"]["ok"] is False
    assert blocker.read_bytes() == before
    assert not (blocker / "data").exists()


def test_doctor_verifies_installed_launcher_without_writing_state(tmp_path: Path) -> None:
    workspace = tmp_path / "installed ws"
    workspace.mkdir()
    bin_dir = tmp_path / "installed bin"
    data_dir = tmp_path / "installed data"
    install = install_launcher(
        repo_root=REPO_ROOT,
        bin_dir=bin_dir,
        data_dir=data_dir,
        workspace=workspace,
    )
    installed_launcher = Path(install["launcher"])
    before_files = sorted(p.name for p in data_dir.iterdir())
    result = _run(
        LAUNCHER,
        "--doctor",
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(data_dir),
            "BRIDGE_INSTALLED_LAUNCHER": "",
        },
    )
    assert result.returncode == 0, result.stderr + result.stdout
    report = json.loads(result.stdout)
    assert report["writes_performed"] is False
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["installed_launcher"]["ok"] is True
    assert report["installed_launcher"]["path"] == str(installed_launcher)
    assert report["installed_launcher"]["doctor_ok"] is True
    assert sorted(p.name for p in data_dir.iterdir()) == before_files
    assert not (data_dir / "bridge_audit.jsonl").exists()
    assert not (data_dir / "memory.db").exists()

    missing = tmp_path / "missing installed launcher"
    failed = _run(
        LAUNCHER,
        "--doctor",
        "--installed-launcher",
        str(missing),
        cwd=tmp_path,
        env_overrides={
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(data_dir),
        },
    )
    assert failed.returncode == 1
    failed_report = json.loads(failed.stdout)
    failed_checks = {item["name"]: item for item in failed_report["checks"]}
    assert failed_checks["installed_launcher"]["ok"] is False
    assert not missing.exists()


def test_workspace_read_only_default_is_unchanged(tmp_path: Path) -> None:
    """Doctor work must not alter the bridge's read-only default contract."""
    env = dict(os.environ)
    env.pop("BRIDGE_READ_ONLY", None)
    previous = os.environ.get("BRIDGE_READ_ONLY")
    os.environ.pop("BRIDGE_READ_ONLY", None)
    try:
        ws = Workspace(root=tmp_path, write_allow=("app",))
    finally:
        if previous is not None:
            os.environ["BRIDGE_READ_ONLY"] = previous
    assert ws.read_only is True
    assert ws.policy()["read_only"] is True
