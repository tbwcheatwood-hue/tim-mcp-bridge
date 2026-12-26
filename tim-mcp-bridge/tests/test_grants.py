"""Scoped operator grant tests (real files, real CLI subprocesses)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.grants import (  # noqa: E402
    GrantError,
    GrantManager,
    permission_for_tool,
    validate_grant_shape,
)
from bridge.workspace import Workspace  # noqa: E402

CLI = Path(__file__).resolve().parents[2] / "scripts" / "bridge_grants.py"


@pytest.fixture(autouse=True)
def _data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "state"
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(data))
    return data


@pytest.fixture()
def ws(tmp_path: Path) -> Workspace:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "other").mkdir()
    (root / "app" / "main.py").write_text("print(1)\n", encoding="utf-8")
    return Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))


def _create(manager: GrantManager, **overrides):
    grant = {
        "project": "app",
        "permissions": ["patch"],
        "allowed_tools": ["ide_patch_apply"],
        "max_uses": 5,
    }
    grant.update(overrides)
    return manager.create(grant, operator=True)


def _iso(delta_minutes: int) -> str:
    return (datetime.now(UTC) + timedelta(minutes=delta_minutes)).isoformat(timespec="seconds")


def test_create_requires_operator_and_writes_private_file(ws: Workspace, _data_dir: Path):
    manager = GrantManager(ws)
    with pytest.raises(GrantError):
        manager.create(
            {"project": "app", "permissions": ["patch"], "allowed_tools": ["ide_patch_apply"]},
            operator=False,
        )
    created = _create(manager)
    assert created["canonical_workspace_root"] == str(ws.root.resolve())
    path = _data_dir / "grants.json"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["grants"][0]["grant_id"] == created["grant_id"]


def test_grants_are_project_and_tool_scoped(ws: Workspace):
    manager = GrantManager(ws)
    grant = _create(manager)
    allowed = manager.check("ide_patch_apply", "app/main.py")
    assert allowed["allowed"] is True
    assert allowed["grant_id"] == grant["grant_id"]
    assert manager.check("ide_patch_apply", "other/main.py")["code"] == "GRANT_SCOPE"
    assert manager.check("ide_write_file", "app/main.py")["code"] == "GRANT_SCOPE"


def test_permissions_are_separate(ws: Workspace):
    manager = GrantManager(ws)
    _create(
        manager,
        permissions=["patch"],
        allowed_tools=["ide_patch_apply", "build_run"],
    )
    assert manager.check("ide_patch_apply", "app/main.py")["allowed"] is True
    denied = manager.check("build_run", "app", permission="execute", operation="test")
    assert denied["allowed"] is False
    assert denied["code"] == "GRANT_PERMISSION"
    assert permission_for_tool("build_run") == "execute"
    assert permission_for_tool("ide_patch_apply") == "patch"


def test_group_grants_and_operation_filter(ws: Workspace):
    manager = GrantManager(ws)
    _create(
        manager,
        permissions=["execute"],
        allowed_tools=[],
        allowed_groups=["build"],
        allowed_operations=["test"],
    )
    assert manager.check("build_run", "app", operation="test")["allowed"] is True
    assert manager.check("build_run", "app", operation="build")["code"] == "GRANT_PERMISSION"
    assert manager.check("ide_run_task", "app", operation="test")["code"] == "GRANT_SCOPE"


def test_expiry_and_revocation_fail_closed(ws: Workspace):
    manager = GrantManager(ws)
    expired = _create(manager, expires_at=_iso(-1))
    assert manager.check("ide_patch_apply", "app/main.py")["code"] == "GRANT_EXPIRED"
    manager.revoke(expired["grant_id"])
    assert manager.check("ide_patch_apply", "app/main.py")["code"] == "GRANT_REVOKED"

    active = _create(manager, expires_at=_iso(30))
    assert manager.check("ide_patch_apply", "app/main.py")["allowed"] is True
    manager.revoke(active["grant_id"])
    denied = manager.check("ide_patch_apply", "app/main.py")
    assert denied["allowed"] is False
    assert denied["code"] in {"GRANT_REVOKED", "GRANT_EXPIRED"}


def test_use_and_time_limits_are_enforced(ws: Workspace):
    manager = GrantManager(ws)
    grant = _create(manager, max_uses=2, max_seconds=10.0)
    for _ in range(2):
        result = manager.authorize_or_error("ide_patch_apply", "app/main.py")
        assert result["allowed"] is True
    denied = manager.authorize_or_error("ide_patch_apply", "app/main.py")
    assert denied["allowed"] is False
    assert denied["code"] == "GRANT_USES_EXCEEDED"
    # Persistent accounting is visible to a fresh manager.
    fresh = GrantManager(ws)
    status = fresh.load()
    stored = next(item for item in status["grants"] if item["grant_id"] == grant["grant_id"])
    assert stored["uses"] == 2

    timed = _create(manager, max_uses=None, max_seconds=1.0)
    assert manager.check("ide_patch_apply", "app/main.py", required_seconds=2.0)["code"] == "GRANT_TIME_EXCEEDED"
    assert manager.consume(timed["grant_id"], seconds=0.75)["ok"] is True
    assert manager.consume(timed["grant_id"], seconds=0.5)["ok"] is False
    assert manager.check("ide_patch_apply", "app/main.py", required_seconds=0.5)["code"] == "GRANT_TIME_EXCEEDED"
    assert manager.consume(timed["grant_id"], seconds=0.25)["ok"] is True
    assert manager.check("ide_patch_apply", "app/main.py")["code"] == "GRANT_TIME_EXCEEDED"


def test_plan_and_patch_bindings_are_exact(ws: Workspace):
    manager = GrantManager(ws)
    plan_grant = _create(
        manager,
        permissions=["execute"],
        allowed_tools=["build_run"],
        plan_id="plan-123",
        plan_fingerprint="a" * 64,
    )
    assert manager.check(
        "build_run", "app", permission="execute", plan_id="plan-123", plan_fingerprint="a" * 64
    )["allowed"] is True
    assert manager.check(
        "build_run", "app", permission="execute", plan_id="plan-other", plan_fingerprint="a" * 64
    )["code"] == "GRANT_SCOPE"
    assert manager.check(
        "build_run", "app", permission="execute", plan_id="plan-123", plan_fingerprint="b" * 64
    )["code"] == "GRANT_SCOPE"
    assert plan_grant["plan_id"] == "plan-123"

    patch_grant = _create(manager, patch_id="patch-1")
    assert manager.check("ide_patch_apply", "app/main.py", patch_id="patch-1")["allowed"] is True
    assert manager.check("ide_patch_apply", "app/main.py", patch_id="patch-2")["code"] == "GRANT_SCOPE"
    assert patch_grant["patch_id"] == "patch-1"


def test_wrong_workspace_root_is_rejected(ws: Workspace, tmp_path: Path):
    manager = GrantManager(ws)
    _create(manager, canonical_workspace_root=str(tmp_path / "other-root"))
    # create() always pins the actual root, so simulate an operator-edited file.
    path = manager.path
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["grants"][0]["canonical_workspace_root"] = str(tmp_path / "other-root")
    path.write_text(json.dumps(payload), encoding="utf-8")
    denied = manager.check("ide_patch_apply", "app/main.py")
    assert denied["allowed"] is False
    assert denied["code"] == "GRANT_SCOPE"


def test_malformed_grant_file_fails_closed(ws: Workspace, _data_dir: Path):
    _data_dir.mkdir(parents=True, exist_ok=True)
    path = _data_dir / "grants.json"
    path.write_text("{not json", encoding="utf-8")
    manager = GrantManager(ws)
    denied = manager.check("ide_patch_apply", "app/main.py")
    assert denied["allowed"] is False
    assert denied["code"] == "GRANT_MALFORMED"
    assert manager.load()["ok"] is False
    with pytest.raises(GrantError):
        manager.create(
            {"project": "app", "permissions": ["patch"], "allowed_tools": ["ide_patch_apply"]},
            operator=True,
        )

    path.write_text(json.dumps({"grants": [{"grant_id": "bad"}]}), encoding="utf-8")
    denied_shape = manager.check("ide_patch_apply", "app/main.py")
    assert denied_shape["allowed"] is False
    assert denied_shape["code"] == "GRANT_MALFORMED"
    assert manager.load()["invalid"]


def test_project_and_target_escape_and_symlink_rejected(ws: Workspace, tmp_path: Path):
    manager = GrantManager(ws)
    with pytest.raises(GrantError):
        _create(manager, project="../outside")
    with pytest.raises(GrantError):
        _create(manager, project="app/../../outside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws.root / "escape").symlink_to(outside)
    with pytest.raises(GrantError):
        _create(manager, project="escape")
    _create(manager, project="app", permissions=["read"], allowed_tools=["ide_read_file"])
    denied = manager.check("ide_read_file", "escape/secret.txt")
    assert denied["allowed"] is False
    assert denied["code"] == "GRANT_SCOPE"
    assert manager.check("ide_read_file", "../outside/x").get("allowed") is False


def test_specificity_prefers_bound_grant(ws: Workspace):
    manager = GrantManager(ws)
    broad = _create(manager, allowed_tools=["ide_patch_apply"], max_uses=10)
    bound = _create(
        manager,
        allowed_tools=["ide_patch_apply"],
        patch_id="patch-42",
        max_uses=1,
    )
    result = manager.authorize_or_error("ide_patch_apply", "app/main.py", patch_id="patch-42")
    assert result["allowed"] is True
    assert result["grant_id"] == bound["grant_id"]
    other = manager.check("ide_patch_apply", "app/main.py", patch_id="patch-7")
    assert other["grant_id"] == broad["grant_id"]


def test_concurrent_consumption_does_not_overspend(ws: Workspace):
    GrantManager(ws).create(
        {
            "project": "app",
            "permissions": ["patch"],
            "allowed_tools": ["ide_patch_apply"],
            "max_uses": 5,
        },
        operator=True,
    )
    grant_id = GrantManager(ws).list_grants()[0]["grant_id"]
    successes: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        result = GrantManager(ws).consume(grant_id, uses=1)
        with lock:
            successes.append(bool(result.get("ok")))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(successes) == 5
    stored = GrantManager(ws).list_grants()[0]
    assert stored["uses"] == 5


def test_cross_process_consumption_is_serialized(ws: Workspace):
    GrantManager(ws).create(
        {
            "project": "app",
            "permissions": ["patch"],
            "allowed_tools": ["ide_patch_apply"],
            "max_uses": 3,
        },
        operator=True,
    )
    grant_id = GrantManager(ws).list_grants()[0]["grant_id"]
    code = (
        "import sys, json; sys.path.insert(0, sys.argv[1]);"
        "from pathlib import Path;"
        "from bridge.grants import GrantManager;"
        "from bridge.workspace import Workspace;"
        "root = Path(sys.argv[2]);"
        "ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=('app',));"
        "print(json.dumps(GrantManager(ws).consume(sys.argv[3], uses=1)))"
    )
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["BRIDGE_DATA_DIR"] = str(GrantManager(ws).data_dir)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, src, str(ws.root), grant_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(8)
    ]
    outcomes = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stderr
        outcomes.append(json.loads(stdout.strip().splitlines()[-1]))
    assert sum(1 for item in outcomes if item.get("ok")) == 3
    assert GrantManager(ws).list_grants()[0]["uses"] == 3


def test_operator_cli_create_list_revoke_roundtrip(ws: Workspace, _data_dir: Path):
    env = dict(os.environ)
    env["BRIDGE_DATA_DIR"] = str(_data_dir)
    base = [sys.executable, str(CLI), "--workspace", str(ws.root), "--data-dir", str(_data_dir)]

    denied = subprocess.run(
        base
        + [
            "create",
            "--project",
            "app",
            "--group",
            "edit",
            "--permissions",
            "patch",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert denied.returncode != 0
    assert "operator" in (denied.stderr + denied.stdout).lower()

    created = subprocess.run(
        base
        + [
            "create",
            "--operator",
            "--project",
            "app",
            "--group",
            "edit",
            "--permissions",
            "patch",
            "--max-uses",
            "2",
            "--expires-minutes",
            "30",
            "--reason",
            "cli test",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert created.returncode == 0, created.stderr
    grant = json.loads(created.stdout)["grant"]
    assert grant["permissions"] == ["patch"]
    assert "edit" in grant["allowed_groups"]
    assert grant["reason"] == "cli test"

    listed = subprocess.run(base + ["list"], capture_output=True, text=True, env=env, timeout=30)
    assert listed.returncode == 0, listed.stderr
    payload = json.loads(listed.stdout)
    assert payload["ok"] is True
    assert [item["grant_id"] for item in payload["grants"]] == [grant["grant_id"]]

    status = subprocess.run(base + ["status"], capture_output=True, text=True, env=env, timeout=30)
    assert status.returncode == 0
    assert json.loads(status.stdout)["active"] == 1

    revoked = subprocess.run(
        base + ["revoke", "--operator", "--grant-id", grant["grant_id"]],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert revoked.returncode == 0, revoked.stderr
    assert json.loads(revoked.stdout)["revoked"]["revoked"] is True

    manager = GrantManager(ws)
    result = manager.check("ide_patch_apply", "app/main.py")
    assert result["allowed"] is False
    assert result["code"] == "GRANT_REVOKED"


def test_tool_wildcards_groups_and_top_level_project_shape(ws: Workspace):
    manager = GrantManager(ws)
    wildcard = _create(manager, allowed_tools=["ide_patch_*"])
    assert manager.check("ide_patch_apply", "app/main.py")["grant_id"] == wildcard["grant_id"]
    assert manager.check("ide_patch_undo", "app/main.py")["allowed"] is True
    assert manager.check("ide_write_file", "app/main.py")["code"] == "GRANT_SCOPE"

    # Group names must exist, and project scopes must be a top-level project or '.'.
    with pytest.raises(GrantError):
        _create(manager, allowed_tools=[], allowed_groups=["typo"])
    with pytest.raises(GrantError):
        _create(manager, project="app/nested")

    read_grant = _create(
        manager,
        permissions=["read"],
        allowed_tools=[],
        allowed_groups=["read"],
        project=".",
    )
    for tool in ("ide_read_file", "artifact_list", "native_inspect", "job_output"):
        result = manager.check(tool, "app/main.py")
        assert result["allowed"] is True, (tool, result)
        assert result["grant_id"] == read_grant["grant_id"]
    denied = manager.check("native_launch", "app/dist/app", permission="execute")
    assert denied["allowed"] is False
    assert denied["code"] in {"GRANT_SCOPE", "GRANT_PERMISSION"}


def test_validate_grant_shape_rejects_bad_permissions_and_root(ws: Workspace):
    base = {
        "grant_id": "grant-1",
        "canonical_workspace_root": str(ws.root.resolve()),
        "project": "app",
        "permissions": ["patch"],
        "allowed_tools": ["ide_patch_apply"],
    }
    assert validate_grant_shape(base, ws.root.resolve()) is None
    assert validate_grant_shape({**base, "permissions": ["root"]}, ws.root.resolve())
    assert validate_grant_shape({**base, "project": "../x"}, ws.root.resolve())
    assert validate_grant_shape({**base, "allowed_tools": []}, ws.root.resolve())
    assert validate_grant_shape({**base, "allowed_tools": [], "allowed_groups": ["edit"]}, ws.root.resolve()) is None
