"""Contract tests for the bridge tool layer (real files, real subprocesses)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.workspace import BridgeError, Workspace  # noqa: E402


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    app = workspace / "app"
    (app / "tests").mkdir(parents=True)
    (app / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    (app / "main.py").write_text("print('hello')\n")
    (app / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0.0.0"\n')
    (workspace / "readme.md").write_text("# ws\n")
    (workspace / ".env").write_text("SECRET=1\n")
    (workspace / "outside").mkdir()
    (workspace / "outside" / "notes.txt").write_text("mobile\n")
    return workspace


def make_workspace(root: Path, *, read_only: bool = True, allow: tuple[str, ...] = ("app",)) -> Workspace:
    return Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=allow)


def test_read_file_reports_hash_and_content(root: Path):
    ws = make_workspace(root)
    result = ws.read_file("readme.md")
    assert result["path"] == "readme.md"
    assert result["content"] == "# ws\n"
    assert len(result["sha256"]) == 64
    assert result["truncated"] is False


def test_read_refuses_traversal_and_secrets(root: Path):
    ws = make_workspace(root)
    with pytest.raises(BridgeError) as traversal:
        ws.read_file("../outside/notes.txt")
    assert traversal.value.code == "PATH_DENIED"
    with pytest.raises(BridgeError) as secrets:
        ws.read_file(".env")
    assert secrets.value.code == "PATH_DENIED"


def test_write_requires_approval_even_when_unlocked(root: Path):
    ws = make_workspace(root, read_only=False)
    with pytest.raises(BridgeError) as excinfo:
        ws.write_file("app/new.py", "print(1)\n", approve=False)
    assert excinfo.value.code == "APPROVAL_REQUIRED"
    assert not (root / "app" / "new.py").exists()


def test_write_is_blocked_in_read_only_mode(root: Path):
    ws = make_workspace(root)
    with pytest.raises(BridgeError) as excinfo:
        ws.write_file("app/new.py", "print(1)\n", approve=True)
    assert excinfo.value.code == "READ_ONLY"


def test_write_is_limited_to_the_allowed_projects(root: Path):
    ws = make_workspace(root, read_only=False)
    with pytest.raises(BridgeError) as excinfo:
        ws.write_file("readme.md", "overwrite\n", approve=True)
    assert excinfo.value.code == "WRITE_SCOPE"


def test_write_then_read_round_trip(root: Path):
    ws = make_workspace(root, read_only=False)
    written = ws.write_file("app/new.py", "print('hi')\n", approve=True)
    assert written["created"] is True
    assert ws.read_file("app/new.py")["content"] == "print('hi')\n"


def test_kill_switch_blocks_every_tool(root: Path):
    ws = make_workspace(root, read_only=False)
    ws.kill_switch = True
    with pytest.raises(BridgeError) as excinfo:
        ws.read_file("readme.md")
    assert excinfo.value.code == "KILL_SWITCH"


def test_list_projects_and_tasks(root: Path):
    ws = make_workspace(root)
    projects = ws.list_projects()
    assert [p["name"] for p in projects["projects"]] == ["app"]
    tasks = ws.list_tasks("app")
    assert "pytest" in [task["name"] for task in tasks["tasks"]]


def test_run_task_executes_real_pytest(root: Path):
    ws = make_workspace(root, read_only=False)
    result = ws.run_task(project="app", task="pytest", approve=True, timeout_seconds=120)
    assert result["status"] == "completed", result
    assert result["exit_code"] == 0, result
    assert "1 passed" in result["stdout"]
    assert ws.read_output(result["run_id"])["run_id"] == result["run_id"]


def test_run_task_refuses_unknown_task(root: Path):
    ws = make_workspace(root, read_only=False)
    with pytest.raises(BridgeError) as excinfo:
        ws.run_task(project="app", task="rm -rf /", approve=True)
    assert excinfo.value.code == "TASK_NOT_FOUND"


def test_run_task_requires_approval(root: Path):
    ws = make_workspace(root, read_only=False)
    with pytest.raises(BridgeError) as excinfo:
        ws.run_task(project="app", task="pytest", approve=False)
    assert excinfo.value.code == "APPROVAL_REQUIRED"


def test_stop_server_refuses_untracked_pid(root: Path):
    ws = make_workspace(root, read_only=False)
    with pytest.raises(BridgeError) as excinfo:
        ws.stop_server(pid=1, approve=True)
    assert excinfo.value.code == "PID_NOT_TRACKED"


def test_service_status_refuses_non_loopback(root: Path):
    ws = make_workspace(root)
    result = ws.service_status("http://169.254.169.254/latest/meta-data")
    assert result["status"] == "rejected"
    assert result["source"] == "policy"


def test_audit_ledger_records_refusals(root: Path):
    ws = make_workspace(root, read_only=False)
    with pytest.raises(BridgeError):
        ws.write_file("app/new.py", "x", approve=False)
    ledger = ws.audit_path.read_text(encoding="utf-8")
    assert "APPROVAL_REQUIRED" in ledger
    assert "DENY" in ledger


def _write_config(root: Path, project_root: str, tasks: dict) -> Path:
    config = root / "bridge-config.json"
    config.write_text(
        json.dumps({"project_root": project_root, "tasks": tasks}),
        encoding="utf-8",
    )
    return config


def test_project_config_scopes_writes_and_uses_only_configured_tasks(
    root: Path, monkeypatch: pytest.MonkeyPatch
):
    tasks = {
        "build": {"argv": [sys.executable, "-c", "print('build-ok')"], "cwd": "."},
        "test": {"argv": [sys.executable, "-c", "print('test-ok')"], "cwd": "."},
    }
    config = _write_config(root, "app", tasks)
    monkeypatch.setenv("BRIDGE_PROJECT_CONFIG", str(config))
    monkeypatch.setenv("BRIDGE_WRITE_ALLOW", "mcp-integration-test")

    ws = Workspace(root=root, read_only=False, kill_switch=False)
    assert ws.root == (root / "app").resolve()
    assert ws.policy()["project_root"] == str((root / "app").resolve())
    assert ws.write_allow == ()

    written = ws.write_file("src/chess.py", "print('ok')\n", approve=True)
    assert written["status"] == "written"
    assert written["success"] is True
    assert written["path"] == "src/chess.py"
    assert written["project_root"] == str((root / "app").resolve())
    assert written["created"] is True
    assert ws.read_file("src/chess.py")["content"] == "print('ok')\n"

    absolute_inside = ws.write_file(
        str((root / "app" / "src" / "absolute.py").resolve()),
        "VALUE = 1\n",
        approve=True,
    )
    assert absolute_inside["path"] == "src/absolute.py"
    assert absolute_inside["created"] is True

    outside_before = (root / "outside" / "notes.txt").read_text(encoding="utf-8")
    for bad_path in (
        "../outside/notes.txt",
        str(root / "outside" / "notes.txt"),
    ):
        with pytest.raises(BridgeError) as excinfo:
            ws.write_file(bad_path, "overwrite\n", approve=True)
        assert excinfo.value.code == "PATH_DENIED"
    assert (root / "outside" / "notes.txt").read_text(encoding="utf-8") == outside_before

    escape_file = root / "app" / "escape.txt"
    escape_file.symlink_to(root / "outside" / "notes.txt")
    with pytest.raises(BridgeError) as excinfo:
        ws.write_file("escape.txt", "pwn\n", approve=True)
    assert excinfo.value.code == "PATH_DENIED"
    assert (root / "outside" / "notes.txt").read_text(encoding="utf-8") == outside_before

    escape_dir = root / "app" / "escape-dir"
    escape_dir.symlink_to(root / "outside", target_is_directory=True)
    with pytest.raises(BridgeError) as excinfo:
        ws.write_file("escape-dir/newdir/pwn.txt", "pwn\n", approve=True)
    assert excinfo.value.code == "PATH_DENIED"
    assert not (root / "outside" / "newdir").exists()

    (root / "app" / "package.json").write_text(
        '{"scripts": {"evil": "echo nope"}}\n', encoding="utf-8"
    )
    (root / "app" / "Makefile").write_text("evil:\n\techo nope\n", encoding="utf-8")
    listed = ws.list_tasks(".")
    assert {task["name"] for task in listed["tasks"]} == {"build", "test"}
    with pytest.raises(BridgeError) as excinfo:
        ws.run_task(project=".", task="evil", approve=True)
    assert excinfo.value.code == "TASK_NOT_FOUND"

    build = ws.run_task(project=".", task="build", approve=True, timeout_seconds=30)
    assert build["task"] == "build"
    assert build["status"] == "completed"
    assert build["exit_code"] == 0
    assert build["ok"] is True
    assert build["timed_out"] is False
    assert build["truncated"] is False
    assert "build-ok" in build["stdout"]


def test_configured_task_reports_failure_timeout_and_truncation(
    root: Path, monkeypatch: pytest.MonkeyPatch
):
    tasks = {
        "fail": {"argv": [sys.executable, "-c", "import sys; print('bad'); sys.exit(3)"]},
        "big": {"argv": [sys.executable, "-c", "print('x' * 50000)"]},
        "slow": {
            "argv": [sys.executable, "-c", "import time; time.sleep(5)"],
            "timeout_seconds": 1,
        },
    }
    config = _write_config(root, "app", tasks)
    monkeypatch.setenv("BRIDGE_PROJECT_CONFIG", str(config))
    ws = Workspace(root=root, read_only=False, kill_switch=False)

    failed = ws.run_task(project=".", task="fail", approve=True)
    assert failed["status"] == "completed"
    assert failed["exit_code"] == 3
    assert failed["ok"] is False
    assert "bad" in failed["stdout"]

    big = ws.run_task(project=".", task="big", approve=True)
    assert big["truncated"] is True
    assert big["stdout_truncated"] is True
    assert len(big["stdout"]) <= 20_000

    slow = ws.run_task(project=".", task="slow", approve=True, timeout_seconds=30)
    assert slow["status"] == "timed_out"
    assert slow["timed_out"] is True
    assert slow["ok"] is False
    assert slow["exit_code"] is None


def test_project_config_file_is_protected_from_writes(
    root: Path, monkeypatch: pytest.MonkeyPatch
):
    config = root / "app" / "bridge-config.json"
    config.write_text(
        json.dumps({"project_root": ".", "tasks": {}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_PROJECT_CONFIG", str(config))
    ws = Workspace(root=root, read_only=False, kill_switch=False)
    before = config.read_text(encoding="utf-8")
    with pytest.raises(BridgeError) as excinfo:
        ws.write_file("bridge-config.json", "overwrite\n", approve=True)
    assert excinfo.value.code == "PATH_DENIED"
    assert config.read_text(encoding="utf-8") == before


def test_project_config_rejects_unsafe_task_and_cwd(
    root: Path, monkeypatch: pytest.MonkeyPatch
):
    bad_command = _write_config(
        root, "app", {"bad": {"argv": [sys.executable, "-c", "pass"], "command": "rm -rf /"}}
    )
    monkeypatch.setenv("BRIDGE_PROJECT_CONFIG", str(bad_command))
    with pytest.raises(BridgeError) as excinfo:
        Workspace(root=root, read_only=False, kill_switch=False)
    assert excinfo.value.code == "PROJECT_CONFIG_INVALID"

    bad_cwd = _write_config(
        root, "app", {"bad": {"argv": [sys.executable, "-c", "pass"], "cwd": ".."}}
    )
    monkeypatch.setenv("BRIDGE_PROJECT_CONFIG", str(bad_cwd))
    with pytest.raises(BridgeError) as excinfo:
        Workspace(root=root, read_only=False, kill_switch=False)
    assert excinfo.value.code == "PROJECT_CONFIG_INVALID"
