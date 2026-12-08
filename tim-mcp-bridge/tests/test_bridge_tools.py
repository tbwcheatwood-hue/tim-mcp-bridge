"""Contract tests for the bridge tool layer (real files, real subprocesses)."""

from __future__ import annotations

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
