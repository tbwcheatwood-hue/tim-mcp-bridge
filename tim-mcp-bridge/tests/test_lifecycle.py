"""Lifecycle tests: toolchain plans, deterministic scaffolds and dependency gating."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.lifecycle import LifecycleService, SCAFFOLD_KINDS  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("BRIDGE_DATA_DIR", "BRIDGE_SANDBOX", "BRIDGE_READ_ONLY", "BRIDGE_ALLOWED_OPERATIONS"):
        monkeypatch.delenv(key, raising=False)


def make_service(
    tmp_path: Path,
    *,
    read_only: bool = False,
    allow: tuple[str, ...] = ("app",),
) -> tuple[Path, Workspace, LifecycleService]:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "other").mkdir(parents=True)
    ws = Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=allow)
    ws.data = root / "bridge-data"
    ws.data.mkdir(parents=True, exist_ok=True)
    return root, ws, LifecycleService(ws)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_toolchain_report_is_honest_and_only_plans_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, ws, service = make_service(tmp_path)
    app = root / "app"
    (app / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    # Hide PATH executables so optional tools are reported missing on any host.
    monkeypatch.setenv("PATH", "/nonexistent-toolchain-path")
    report = service.toolchain_report("app")
    assert report["project"] == "app"
    assert report["observed_at"]
    assert report["toolchains"]
    names = {item["name"] for item in report["toolchains"]}
    assert "python" in names
    assert any(item["installed"] for item in report["toolchains"])
    assert set(report["verification"]) == {
        "verified",
        "implemented_unverified",
        "missing_toolchain",
        "not_implemented",
    }
    missing = set(report["missing_toolchains"])
    assert missing
    planned_tools = {plan["tool"] for plan in report["installation_plans"]}
    assert missing == planned_tools
    for plan in report["installation_plans"]:
        assert plan["executed"] is False
        assert "effects" in plan and plan["effects"]
        assert "source" in plan and isinstance(plan["source"], dict)
        assert "destination" in plan and plan["destination"]
        assert isinstance(plan["requires_admin"], bool)
        assert isinstance(plan["requires_network"], bool)
        assert isinstance(plan["packages"], list)
    assert report["installation_note"].startswith("Installation plans are proposals only")
    assert any(entry["id"] == "python" for entry in report["adapters"])

    with pytest.raises(BridgeError) as missing_dir:
        service.toolchain_report("no-such-project")
    assert missing_dir.value.code == "NOT_A_DIRECTORY"


def test_scaffold_list_reports_honest_statuses(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    ws = Workspace(root=root, read_only=True, kill_switch=False, write_allow=())
    ws.data = root / "data"
    service = LifecycleService(ws)
    listed = service.list_scaffolds()
    assert set(listed["supported"]) == set(SCAFFOLD_KINDS)
    by_kind = {item["kind"]: item for item in listed["kinds"]}
    for kind in SCAFFOLD_KINDS:
        assert by_kind[kind]["verification"] in {
            "verified",
            "implemented_unverified",
            "missing_toolchain",
        }
        assert isinstance(by_kind[kind]["required_toolchains"], list)


def test_scaffold_plan_hashes_refuses_overwrite_and_apply(tmp_path: Path) -> None:
    root, ws, service = make_service(tmp_path)
    first = service.scaffold_plan("python-cli", "app/demo", "Demo App")
    second = service.scaffold_plan("python-cli", "app/demo", "Demo App")
    assert first["plan_id"] != second["plan_id"]
    assert first["approval_required"] is True
    assert first["destination"] == "app/demo"
    assert first["expected_files"] == second["expected_files"]
    assert first["expected_files"]
    assert not (root / "app" / "demo").exists()
    for item in first["expected_files"]:
        later = service.scaffold_plan("python-cli", f"app/check-{item['path'].replace('/', '-').replace('.', '-')}", "Demo App")
        match = next(entry for entry in later["expected_files"] if entry["path"] == item["path"])
        assert match["sha256"] == item["sha256"]
        assert len(match["sha256"]) == 64
        assert match["bytes"] > 0
    plan_file = ws.data / "scaffold_plans" / f"{first['plan_id']}.json"
    assert plan_file.is_file()
    assert stat.S_IMODE(plan_file.stat().st_mode) == 0o600

    # Missing approval does not write anything.
    with pytest.raises(BridgeError) as no_approval:
        service.scaffold_apply(first["plan_id"], approve=False)
    assert no_approval.value.code == "APPROVAL_REQUIRED"
    assert not (root / "app" / "demo").exists()

    applied = service.scaffold_apply(first["plan_id"], approve=True)
    assert applied["status"] == "applied"
    assert applied["created_count"] == len(first["expected_files"])
    for item in applied["files"]:
        path = root / item["path"]
        assert path.is_file()
        assert _sha(path.read_bytes()) == item["sha256"]
        assert item["bytes"] == path.stat().st_size
    assert (root / "app" / "demo" / "pyproject.toml").is_file()
    with pytest.raises(BridgeError) as reuse:
        service.scaffold_apply(first["plan_id"], approve=True)
    assert reuse.value.code == "PLAN_ALREADY_USED"

    # An existing non-empty destination is rejected before any write.
    with pytest.raises(BridgeError) as exists:
        service.scaffold_plan("python-cli", "app/demo", "Again")
    assert exists.value.code == "PATH_EXISTS"
    # Unsupported kinds and escapes are refused.
    with pytest.raises(BridgeError) as unsupported:
        service.scaffold_plan("cobol-mainframe", "app/x", "x")
    assert unsupported.value.code == "UNSUPPORTED_SCAFFOLD"
    with pytest.raises(BridgeError) as escape:
        service.scaffold_plan("python-cli", "../outside", "x")
    assert escape.value.code == "PATH_DENIED"
    with pytest.raises(BridgeError) as root_denied:
        service.scaffold_plan("python-cli", ".", "x")
    assert root_denied.value.code == "PATH_DENIED"


@pytest.mark.parametrize("kind", ["python-cli", "python-lib", "react-ts", "rust-bin", "cmake-c"])
def test_scaffold_supported_kinds_apply_deterministically(tmp_path: Path, kind: str) -> None:
    root, ws, service = make_service(tmp_path)
    plan = service.scaffold_plan(kind, f"app/{kind}", "Demo")
    assert plan["kind"] == kind
    assert plan["verification"]["status"] in {
        "verified",
        "implemented_unverified",
        "missing_toolchain",
    }
    result = service.scaffold_apply(plan["plan_id"], approve=True)
    assert result["created_count"] == len(plan["expected_files"])
    for item in plan["expected_files"]:
        created = root / "app" / kind / item["path"]
        assert created.is_file()
        assert _sha(created.read_bytes()) == item["sha256"]


def test_scaffold_refuses_read_only_out_of_scope_and_unapproved(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "other").mkdir(parents=True)
    ro_ws = Workspace(root=root, read_only=True, kill_switch=False, write_allow=("app",))
    ro_ws.data = root / "ro-data"
    ro_service = LifecycleService(ro_ws)
    plan = ro_service.scaffold_plan("python-cli", "app/ro", "Ro")
    assert plan["write_scope_ok"] is False
    with pytest.raises(BridgeError) as readonly:
        ro_service.scaffold_apply(plan["plan_id"], approve=True)
    assert readonly.value.code == "READ_ONLY"
    assert not (root / "app" / "ro").exists()

    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    ws.data = root / "data"
    service = LifecycleService(ws)
    out_of_scope = service.scaffold_plan("python-cli", "other/nope", "Nope")
    with pytest.raises(BridgeError) as scope:
        service.scaffold_apply(out_of_scope["plan_id"], approve=True)
    assert scope.value.code == "WRITE_SCOPE"
    assert not (root / "other" / "nope").exists()


def test_dependency_plan_separates_network_and_offline_steps(tmp_path: Path) -> None:
    root, ws, service = make_service(tmp_path)
    app = root / "app"
    (app / "requirements.txt").write_text("some-package==1.0\n", encoding="utf-8")
    plan = service.dependency_plan("app", "python")
    assert plan["ecosystem"] == "python"
    assert plan["requires_network"] is True
    assert plan["download_steps"]
    assert all(step["uses_network"] for step in plan["download_steps"])
    assert plan["offline_steps"]
    assert all(step["uses_network"] is False for step in plan["offline_steps"])
    assert plan["lockfiles"][0]["path"] == "app/requirements.txt"
    assert plan["lockfiles"][0]["sha256"] == _sha((app / "requirements.txt").read_bytes())
    assert plan["lockfiles"][0]["preserve"] is True
    assert plan["network_authorization_required"] is True
    assert plan["network_authorized"] is False
    assert plan["steps"]
    for step in plan["steps"]:
        assert isinstance(step["argv"], list) and step["argv"]
        assert isinstance(step["uses_network"], bool)
    assert (ws.data / "dependency_plans" / f"{plan['plan_id']}.json").is_file()


def test_dependency_plan_rejects_unknown_or_missing_ecosystem(tmp_path: Path) -> None:
    root, ws, service = make_service(tmp_path)
    (root / "app" / "requirements.txt").write_text("", encoding="utf-8")
    with pytest.raises(BridgeError) as unknown:
        service.dependency_plan("app", "quantum-build")
    assert unknown.value.code == "INVALID_ARGUMENT"
    with pytest.raises(BridgeError) as missing:
        service.dependency_plan("other")
    assert missing.value.code == "ECOSYSTEM_NOT_FOUND"


def test_prepare_dependencies_refuses_network_without_authorization_and_policy(
    tmp_path: Path,
) -> None:
    root, ws, service = make_service(tmp_path)
    app = root / "app"
    (app / "requirements.txt").write_text("some-package==1.0\n", encoding="utf-8")
    plan = service.dependency_plan("app", "python")
    with pytest.raises(BridgeError) as no_approval:
        service.prepare_dependencies(plan["plan_id"], approve=False, authorize_network=True)
    assert no_approval.value.code == "APPROVAL_REQUIRED"
    with pytest.raises(BridgeError) as no_network:
        service.prepare_dependencies(plan["plan_id"], approve=True, authorize_network=False)
    assert no_network.value.code == "NETWORK_NOT_AUTHORIZED"
    # The refused run did not consume or execute the plan.
    assert not list((root / "app").glob("*.log"))

    ro_ws = Workspace(root=root, read_only=True, kill_switch=False, write_allow=("app",))
    ro_ws.data = ws.data
    ro_service = LifecycleService(ro_ws)
    with pytest.raises(BridgeError) as readonly:
        ro_service.prepare_dependencies(plan["plan_id"], approve=True, authorize_network=True)
    assert readonly.value.code == "READ_ONLY"

    out_scope = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("other",))
    out_scope.data = ws.data
    out_service = LifecycleService(out_scope)
    with pytest.raises(BridgeError) as scope:
        out_service.prepare_dependencies(plan["plan_id"], approve=True, authorize_network=True)
    assert scope.value.code == "WRITE_SCOPE"


def test_prepare_dependencies_runs_offline_project_check(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("offline npm sandbox test is POSIX-only")
    root, ws, service = make_service(tmp_path)
    app = root / "app"
    (app / "package.json").write_text('{"name":"offline-app","version":"1.0.0"}\n', encoding="utf-8")
    (app / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "offline-app",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {"": {"name": "offline-app", "version": "1.0.0"}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    lock_before = (app / "package-lock.json").read_bytes()
    plan = service.dependency_plan("app", "node")
    assert plan["requires_network"] is False
    assert all(not step["uses_network"] for step in plan["steps"])
    result = service.prepare_dependencies(plan["plan_id"], approve=True)
    assert result["status"] == "completed", result
    assert result["ok"] is True
    step = result["steps"][0]
    assert step["exit_code"] == 0
    assert step["cwd"] == "app"
    assert step["sandbox"]["isolated"] is True
    assert step["sandbox"]["network"] == "disabled"
    assert (app / "package-lock.json").read_bytes() == lock_before
    assert result["lockfiles"][0]["changed"] is False
    assert result["executed_commands"][0]["exit_code"] == 0
    # Replaying the same plan is refused.
    with pytest.raises(BridgeError) as reuse:
        service.prepare_dependencies(plan["plan_id"], approve=True)
    assert reuse.value.code == "PLAN_ALREADY_USED"
