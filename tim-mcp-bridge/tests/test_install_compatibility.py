"""Install compatibility, per-user launcher and v0.1.0 state migration tests.

All legacy state is created in temporary directories. The live v0.1.0 install
is never read or migrated by these tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tim-mcp-bridge" / "src"))

from bridge.install import (  # noqa: E402
    InstallError,
    install_launcher,
    migrate_legacy_state,
    rollback_migration,
    state_status,
    uninstall_launcher,
    update_launcher,
)

# Exact v0.1.0 schema from bridge.memory._MIGRATION_V1.
_V010_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_records (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_records_active_ns_key
ON memory_records(namespace, key)
WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_memory_records_ns
ON memory_records(namespace, deleted_at);

CREATE TABLE IF NOT EXISTS memory_proposals (
    proposal_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    operation TEXT NOT NULL,
    record_id TEXT,
    key TEXT NOT NULL,
    value TEXT,
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    proposed_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_proposals_status
ON memory_proposals(status, namespace);
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_v010_state(directory: Path, *, marker: str) -> dict[str, str]:
    """Create representative v0.1.0 memory.db + audit.jsonl in a temp directory."""
    directory.mkdir(parents=True, exist_ok=True)
    db = directory / "memory.db"
    connection = sqlite3.connect(str(db))
    try:
        connection.executescript(_V010_SCHEMA)
        connection.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
            ("2026-12-05T23:00:00+00:00",),
        )
        connection.executemany(
            "INSERT INTO memory_records (id, namespace, key, value, source, version,"
            " created_at, updated_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"mem_{marker}_active",
                    "lab",
                    f"{marker}_fact",
                    f"approved value for {marker}",
                    "agent-1",
                    1,
                    "2026-12-05T23:01:00+00:00",
                    "2026-12-05T23:01:00+00:00",
                    None,
                ),
                (
                    f"mem_{marker}_deleted",
                    "lab",
                    f"{marker}_old",
                    "deleted value",
                    "agent-1",
                    2,
                    "2026-12-05T23:02:00+00:00",
                    "2026-12-05T23:03:00+00:00",
                    "2026-12-05T23:03:00+00:00",
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO memory_proposals (proposal_id, namespace, operation, record_id,"
            " key, value, source, reason, status, proposed_at, decided_at, decided_by,"
            " decision_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"prop_{marker}_pending",
                    "lab",
                    "create",
                    None,
                    f"{marker}_future",
                    "queued value",
                    "agent-1",
                    "needs review",
                    "pending",
                    "2026-12-05T23:04:00+00:00",
                    None,
                    None,
                    None,
                ),
                (
                    f"prop_{marker}_approved",
                    "lab",
                    "update",
                    f"mem_{marker}_active",
                    f"{marker}_fact",
                    f"approved value for {marker}",
                    "tim",
                    "accepted",
                    "approved",
                    "2026-12-05T23:05:00+00:00",
                    "2026-12-05T23:06:00+00:00",
                    "tim",
                    "looks good",
                ),
                (
                    f"prop_{marker}_rejected",
                    "lab",
                    "delete",
                    f"mem_{marker}_active",
                    f"{marker}_fact",
                    None,
                    "agent-1",
                    "rejected delete",
                    "rejected",
                    "2026-12-05T23:07:00+00:00",
                    "2026-12-05T23:08:00+00:00",
                    "tim",
                    "keep it",
                ),
            ],
        )
        connection.commit()
    finally:
        connection.close()
    audit = directory / "audit.jsonl"
    lines = [
        json.dumps(
            {
                "timestamp": "2026-12-05T23:00:00+00:00",
                "event_type": "mcp.server.start",
                "outcome": "ok",
                "actor": "system",
                "details": {"version": "0.1.0", "marker": marker},
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "timestamp": "2026-12-05T23:01:00+00:00",
                "event_type": "memory.propose",
                "outcome": "pending",
                "actor": "agent-1",
                "details": {"proposal_id": f"prop_{marker}_pending", "marker": marker},
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    ]
    audit.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "memory.db": _sha256(db),
        "audit.jsonl": _sha256(audit),
    }


def _read_db_snapshot(path: Path) -> dict[str, list[list[object]]]:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        result: dict[str, list[list[object]]] = {}
        for table, order_by in (
            ("schema_migrations", "version"),
            ("memory_records", "id"),
            ("memory_proposals", "proposal_id"),
        ):
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            rows = connection.execute(f"SELECT * FROM {table} ORDER BY {order_by}").fetchall()
            result[table] = [[row[i] for i in range(len(columns))] for row in rows]
        return result
    finally:
        connection.close()


def _assert_hashes(directory: Path, expected: dict[str, str]) -> None:
    for name, digest in expected.items():
        assert _sha256(directory / name) == digest, f"{name} changed in {directory}"


def _clean_env(tmp_path: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHON": sys.executable,
    }
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    return env


def test_migrate_preserves_source_and_target_and_rollback_restores_prior(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "legacy v0.1.0 state"
    target = tmp_path / "per user data"
    legacy_hashes = _create_v010_state(legacy, marker="legacy")
    target_hashes = _create_v010_state(target, marker="target")

    legacy_snapshot = _read_db_snapshot(legacy / "memory.db")
    target_snapshot = _read_db_snapshot(target / "memory.db")

    report = migrate_legacy_state(legacy, target)
    assert report["ok"] is True
    assert set(report["existed_before"]) >= {"memory.db", "audit.jsonl"}
    assert report["counts"]["memory_records"] == 2
    assert report["counts"]["active_records"] == 1
    assert report["counts"]["memory_proposals"] == 3
    assert report["counts"]["proposal_statuses"] == {
        "pending": 1,
        "approved": 1,
        "rejected": 1,
    }
    assert report["schema_version"] == 1

    # The source v0.1.0 copy must be byte-for-byte untouched.
    _assert_hashes(legacy, legacy_hashes)
    # The migrated copy has identical records, proposals and audit bytes.
    assert _read_db_snapshot(target / "memory.db") == legacy_snapshot
    assert (target / "audit.jsonl").read_bytes() == (legacy / "audit.jsonl").read_bytes()
    # Pre-existing target state was snapshotted before migration.
    backup_dir = Path(report["backup_dir"])
    assert backup_dir.is_dir()
    assert _sha256(backup_dir / "memory.db") == target_hashes["memory.db"]
    assert _sha256(backup_dir / "audit.jsonl") == target_hashes["audit.jsonl"]

    rolled = rollback_migration(target)
    assert rolled["ok"] is True
    assert rolled["status"] == "rolled_back"
    assert set(rolled["restored_files"]) >= {"memory.db", "audit.jsonl"}
    # Rollback restores the pre-migration target exactly and keeps migrated files.
    assert _sha256(target / "memory.db") == target_hashes["memory.db"]
    assert _sha256(target / "audit.jsonl") == target_hashes["audit.jsonl"]
    assert _read_db_snapshot(target / "memory.db") == target_snapshot
    archive = Path(rolled["archive_dir"])
    assert (archive / "memory.db").is_file()
    assert (archive / "audit.jsonl").is_file()
    # The legacy source is still untouched after rollback.
    _assert_hashes(legacy, legacy_hashes)
    status = state_status(target)
    assert status["exists"] is True
    assert status["migrations"][-1]["status"] == "rolled_back"


def test_migrate_into_empty_target_and_rollback_removes_active_state(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "legacy copy"
    target = tmp_path / "fresh data dir"
    legacy_hashes = _create_v010_state(legacy, marker="copy")
    report = migrate_legacy_state(legacy, target)
    assert (target / "memory.db").is_file()
    assert (target / "audit.jsonl").is_file()
    assert report["existed_before"] == []
    rolled = rollback_migration(target)
    assert not (target / "memory.db").exists()
    assert not (target / "audit.jsonl").exists()
    assert rolled["archived_migrated_files"] == ["memory.db", "audit.jsonl"]
    archive = Path(rolled["archive_dir"])
    assert (archive / "memory.db").is_file()
    _assert_hashes(legacy, legacy_hashes)


def test_invalid_legacy_state_refused_without_mutating_target(tmp_path: Path) -> None:
    legacy = tmp_path / "bad legacy"
    legacy.mkdir()
    (legacy / "memory.db").write_bytes(b"not a sqlite database")
    (legacy / "audit.jsonl").write_text("{}\n", encoding="utf-8")
    legacy_hashes = {
        "memory.db": _sha256(legacy / "memory.db"),
        "audit.jsonl": _sha256(legacy / "audit.jsonl"),
    }
    target = tmp_path / "existing data"
    target_hashes = _create_v010_state(target, marker="existing")

    with pytest.raises(InstallError):
        migrate_legacy_state(legacy, target)
    _assert_hashes(legacy, legacy_hashes)
    _assert_hashes(target, target_hashes)


def _copy_repo_with_spaces(tmp_path: Path) -> Path:
    """Copy the minimum checkout into a temp path containing spaces."""
    repo_copy = tmp_path / "repo with spaces"
    scripts = repo_copy / "scripts"
    scripts.mkdir(parents=True)
    for name in ("run_bridge.sh", "install_bridge.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts / name)
        assert os.access(scripts / name, os.X_OK)
    shutil.copytree(REPO_ROOT / "tim-mcp-bridge" / "src", repo_copy / "tim-mcp-bridge" / "src")
    venv_root = Path(sys.prefix).resolve()
    os.symlink(venv_root, repo_copy / "tim-mcp-bridge" / ".venv")
    return repo_copy


def test_install_cli_launcher_works_from_other_cwd_and_paths_with_spaces(
    tmp_path: Path,
) -> None:
    repo_copy = _copy_repo_with_spaces(tmp_path)
    bin_dir = tmp_path / "bin dir with spaces"
    data_dir = tmp_path / "data dir with spaces"
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    other_cwd = tmp_path / "other cwd"
    other_cwd.mkdir()
    env = _clean_env(tmp_path)

    result = subprocess.run(
        [
            str(repo_copy / "scripts" / "install_bridge.sh"),
            "install",
            "--bin-dir",
            str(bin_dir),
            "--data-dir",
            str(data_dir),
            "--workspace",
            str(workspace),
        ],
        cwd=str(other_cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    launcher = Path(report["launcher"])
    assert launcher == bin_dir / "tim-mcp-bridge"
    assert launcher.is_file() and os.access(launcher, os.X_OK)
    content = launcher.read_text(encoding="utf-8")
    assert str(data_dir.resolve()) in content
    assert str(workspace.resolve()) in content
    assert (data_dir / ".install_state.json").is_file()

    # Prove the generated launcher routes state to the per-user data dir, not
    # the source checkout, and still keeps read-only as the default.
    shutil.rmtree(data_dir)
    selftest = subprocess.run(
        [str(launcher), "--selftest"],
        cwd=str(other_cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert selftest.returncode == 0, selftest.stderr
    payload = json.loads(selftest.stdout)
    assert payload["policy"]["read_only"] is True
    assert len(payload["tools"]) == 64
    assert "bridge_capabilities" in payload["tools"]
    assert "ide_write_file" in payload["tools"]
    assert "job_start" in payload["tools"]
    assert "ide_retrieve" in payload["tools"]
    assert payload["workspace_root"] == str(workspace.resolve())
    assert data_dir.is_dir()
    assert not (data_dir / "bridge_audit.jsonl").exists()
    assert not (repo_copy / "data").exists()
    assert not (repo_copy / "tim-mcp-bridge" / "data").exists()

    # An explicit BRIDGE_DATA_DIR at runtime must not be overwritten.
    override = tmp_path / "override data dir"
    override_env = dict(env, BRIDGE_DATA_DIR=str(override))
    shutil.rmtree(data_dir)
    override_run = subprocess.run(
        [str(launcher), "--selftest"],
        cwd=str(other_cwd),
        env=override_env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert override_run.returncode == 0, override_run.stderr
    assert override.is_dir()
    assert not data_dir.exists()


def test_install_cli_migrate_rollback_and_status(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy cli state"
    target = tmp_path / "cli data dir"
    legacy_hashes = _create_v010_state(legacy, marker="cli")
    env = _clean_env(tmp_path)
    script = REPO_ROOT / "scripts" / "install_bridge.sh"
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()

    migrated = subprocess.run(
        [
            str(script),
            "migrate",
            "--legacy-data",
            str(legacy),
            "--data-dir",
            str(target),
        ],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert migrated.returncode == 0, migrated.stderr
    payload = json.loads(migrated.stdout)
    assert payload["ok"] is True
    assert (target / "memory.db").is_file()
    assert (target / "audit.jsonl").read_bytes() == (legacy / "audit.jsonl").read_bytes()

    status = subprocess.run(
        [str(script), "status", "--data-dir", str(target)],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert status.returncode == 0, status.stderr
    status_payload = json.loads(status.stdout)
    assert status_payload["exists"] is True
    assert "memory.db" in status_payload["files"]
    assert status_payload["migrations"][-1]["status"] == "active"

    rolled = subprocess.run(
        [str(script), "rollback", "--data-dir", str(target)],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert rolled.returncode == 0, rolled.stderr
    rolled_payload = json.loads(rolled.stdout)
    assert rolled_payload["status"] == "rolled_back"
    assert not (target / "memory.db").exists()
    assert not (target / "audit.jsonl").exists()
    _assert_hashes(legacy, legacy_hashes)


def test_update_launcher_refreshes_metadata_and_preserves_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "update data"
    data_hashes = _create_v010_state(data_dir, marker="update")
    bin_dir = tmp_path / "update bin"
    workspace = tmp_path / "update workspace"
    workspace.mkdir()
    initial = install_launcher(
        repo_root=REPO_ROOT,
        bin_dir=bin_dir,
        data_dir=data_dir,
        workspace=workspace,
    )
    state_before = json.loads((data_dir / ".install_state.json").read_text(encoding="utf-8"))
    installed_at = state_before["install"]["installed_at"]
    repo_copy = _copy_repo_with_spaces(tmp_path)

    updated = update_launcher(repo_root=repo_copy, data_dir=data_dir)
    assert updated["ok"] is True
    assert updated["updated"] is True
    assert updated["status"] == "updated"
    assert updated["launcher"] == initial["launcher"]
    assert updated["repo_root"] == str(repo_copy.resolve())
    assert updated["previous_repo_root"] == str(REPO_ROOT.resolve())
    assert updated["installed_at"] == installed_at
    assert updated["updated_at"]
    assert updated["workspace"] == str(workspace.resolve())
    content = Path(updated["launcher"]).read_text(encoding="utf-8")
    assert str(repo_copy.resolve() / "scripts" / "run_bridge.sh") in content
    state_after = json.loads((data_dir / ".install_state.json").read_text(encoding="utf-8"))
    assert state_after["install"]["installed_at"] == installed_at
    assert state_after["install"]["updated_at"] == updated["updated_at"]
    assert state_after["migrations"] == state_before["migrations"]
    _assert_hashes(data_dir, data_hashes)

    missing = tmp_path / "never installed"
    with pytest.raises(InstallError):
        update_launcher(data_dir=missing)
    assert not missing.exists()


def test_install_cli_update_refreshes_existing_launcher(tmp_path: Path) -> None:
    repo_copy = _copy_repo_with_spaces(tmp_path)
    bin_dir = tmp_path / "cli update bin"
    data_dir = tmp_path / "cli update data"
    workspace = tmp_path / "cli update workspace"
    workspace.mkdir()
    other = tmp_path / "new workspace"
    other.mkdir()
    env = _clean_env(tmp_path)
    script = repo_copy / "scripts" / "install_bridge.sh"
    installed = subprocess.run(
        [
            str(script),
            "install",
            "--bin-dir",
            str(bin_dir),
            "--data-dir",
            str(data_dir),
            "--workspace",
            str(workspace),
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert installed.returncode == 0, installed.stderr
    audit = data_dir / "audit.jsonl"
    audit.write_text('{"keep":true}\n', encoding="utf-8")
    audit_hash = _sha256(audit)
    updated = subprocess.run(
        [
            str(script),
            "update",
            "--bin-dir",
            str(bin_dir),
            "--data-dir",
            str(data_dir),
            "--workspace",
            str(other),
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert updated.returncode == 0, updated.stderr
    payload = json.loads(updated.stdout)
    assert payload["status"] == "updated"
    assert payload["workspace"] == str(other.resolve())
    assert _sha256(audit) == audit_hash
    assert str(other.resolve()) in Path(payload["launcher"]).read_text(encoding="utf-8")

    failed = subprocess.run(
        [str(script), "update", "--data-dir", str(tmp_path / "missing update data")],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert failed.returncode == 1
    assert "no existing per-user install" in failed.stderr


def test_install_cli_desktop_entries_update_status_and_uninstall(tmp_path: Path) -> None:
    repo_copy = _copy_repo_with_spaces(tmp_path)
    bin_dir = tmp_path / "bin dir with spaces"
    data_dir = tmp_path / "data dir"
    workspace = tmp_path / "workspace dir"
    workspace.mkdir()
    desktop_dir = tmp_path / "desktop dir"
    applications_dir = tmp_path / "applications dir"
    env = _clean_env(tmp_path)
    script = repo_copy / "scripts" / "install_bridge.sh"

    installed = subprocess.run(
        [
            str(script),
            "install",
            "--bin-dir",
            str(bin_dir),
            "--data-dir",
            str(data_dir),
            "--workspace",
            str(workspace),
            "--desktop",
            "--desktop-dir",
            str(desktop_dir),
            "--applications-dir",
            str(applications_dir),
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert installed.returncode == 0, installed.stderr
    payload = json.loads(installed.stdout)
    launcher = Path(payload["launcher"]).resolve()
    desktop_file = desktop_dir / "TIM-MCP-Bridge.desktop"
    applications_file = applications_dir / "tim-mcp-bridge.desktop"
    assert desktop_file.is_file() and os.access(desktop_file, os.X_OK)
    assert applications_file.is_file() and os.access(applications_file, os.X_OK)
    content = desktop_file.read_text(encoding="utf-8")
    assert f'"{launcher}"' in content
    assert "--doctor" in content
    assert "Categories=Development;" in content
    state = json.loads((data_dir / ".install_state.json").read_text(encoding="utf-8"))
    assert state["install"]["desktop"]["desktop_file"] == str(desktop_file.resolve())
    assert state["install"]["desktop"]["applications_file"] == str(applications_file.resolve())

    status = subprocess.run(
        [str(script), "status", "--data-dir", str(data_dir)],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert status.returncode == 0, status.stderr
    status_payload = json.loads(status.stdout)
    assert status_payload["desktop"]["desktop_exists"] is True
    assert status_payload["desktop"]["applications_exists"] is True

    desktop_file.write_text("stale\n", encoding="utf-8")
    updated = subprocess.run(
        [str(script), "update", "--data-dir", str(data_dir)],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert updated.returncode == 0, updated.stderr
    updated_payload = json.loads(updated.stdout)
    assert f'"{Path(updated_payload["launcher"]).resolve()}"' in desktop_file.read_text(encoding="utf-8")
    assert updated_payload["desktop"]["desktop_file"] == str(desktop_file.resolve())

    audit = data_dir / "audit.jsonl"
    audit.write_text('{"keep":true}\n', encoding="utf-8")
    uninstalled = subprocess.run(
        [str(script), "uninstall", "--data-dir", str(data_dir)],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert uninstalled.returncode == 0, uninstalled.stderr
    uninstalled_payload = json.loads(uninstalled.stdout)
    assert uninstalled_payload["ok"] is True
    assert uninstalled_payload["uninstalled"] is True
    assert not launcher.exists()
    assert not desktop_file.exists()
    assert not applications_file.exists()
    assert audit.is_file()
    state_after = json.loads((data_dir / ".install_state.json").read_text(encoding="utf-8"))
    assert state_after["install"] is None


def test_uninstall_purge_data_removes_state_directory(tmp_path: Path) -> None:
    data_dir = tmp_path / "purge data"
    bin_dir = tmp_path / "purge bin"
    workspace = tmp_path / "purge workspace"
    workspace.mkdir()
    install_launcher(
        repo_root=REPO_ROOT,
        bin_dir=bin_dir,
        data_dir=data_dir,
        workspace=workspace,
    )
    marker = data_dir / "memory.db"
    marker.write_bytes(b"state")
    report = uninstall_launcher(data_dir=data_dir, purge_data=True)
    assert report["ok"] is True
    assert report["data_removed"] is True
    assert not data_dir.exists()
    assert not (bin_dir / "tim-mcp-bridge").exists()


def test_install_function_with_legacy_data_installs_and_migrates(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "legacy for install"
    legacy_hashes = _create_v010_state(legacy, marker="install")
    bin_dir = tmp_path / "install bin"
    data_dir = tmp_path / "install data"
    workspace = tmp_path / "install workspace"
    workspace.mkdir()
    report = install_launcher(
        repo_root=REPO_ROOT,
        bin_dir=bin_dir,
        data_dir=data_dir,
        workspace=workspace,
        legacy_data=legacy,
    )
    assert report["ok"] is True
    assert report["migration"]["ok"] is True
    assert (Path(report["launcher"])).is_file()
    assert _read_db_snapshot(data_dir / "memory.db") == _read_db_snapshot(legacy / "memory.db")
    _assert_hashes(legacy, legacy_hashes)


def test_migrate_v010_wal_state_without_touching_source(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy wal state"
    _create_v010_state(legacy, marker="wal")
    # v0.1.0 uses WAL mode; keep a writer open so the copy includes sidecars.
    connection = sqlite3.connect(str(legacy / "memory.db"))
    try:
        connection.execute("PRAGMA journal_mode = WAL;")
        connection.execute(
            "INSERT INTO memory_records (id, namespace, key, value, source, version,"
            " created_at, updated_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "mem_wal_extra",
                "lab",
                "wal_extra",
                "stored only in wal",
                "agent-2",
                1,
                "2026-12-05T23:09:00+00:00",
                "2026-12-05T23:09:00+00:00",
                None,
            ),
        )
        connection.commit()
        assert (legacy / "memory.db-wal").is_file()
        watched = [
            name
            for name in ("memory.db", "memory.db-wal", "memory.db-shm", "audit.jsonl")
            if (legacy / name).is_file()
        ]
        source_hashes = {name: _sha256(legacy / name) for name in watched}
        target = tmp_path / "wal target"
        report = migrate_legacy_state(legacy, target)
        assert report["counts"]["memory_records"] == 3
        assert report["counts"]["active_records"] == 2
        _assert_hashes(legacy, source_hashes)
        migrated = _read_db_snapshot(target / "memory.db")
        assert [row[0] for row in migrated["memory_records"]] == [
            "mem_wal_active",
            "mem_wal_deleted",
            "mem_wal_extra",
        ]
        assert not (target / "memory.db-wal").exists()
        assert not (target / "memory.db-shm").exists()
        _assert_hashes(legacy, source_hashes)
    finally:
        connection.close()
