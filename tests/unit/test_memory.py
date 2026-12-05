"""Unit tests for SQLite shared memory service, approval queue, and backup/restore."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from bridge.memory import MemoryService
from bridge.memory_admin import main as admin_main
from bridge.policy import PolicyViolationError


def test_proposal_requires_approval_and_rejection_leaves_records_untouched(
    tmp_path: Path,
) -> None:
    db = tmp_path / "memory.db"
    mem = MemoryService(db)
    assert mem.schema_version() == 1

    prop1 = mem.propose(
        namespace="alpha",
        operation="create",
        key="host_role",
        value="local lab workbench",
        source="agent-1",
        reason="initial fact",
    )
    assert prop1["status"] == "pending"
    assert mem.search("alpha", "host_role")["count"] == 0

    rej = mem.reject_proposal(prop1["proposal_id"], decided_by="tim", decision_note="no")
    assert rej["status"] == "rejected"
    assert mem.search("alpha", "host_role")["count"] == 0

    prop2 = mem.propose(
        namespace="alpha",
        operation="create",
        key="host_role",
        value="approved lab workbench",
        source="agent-1",
    )
    app = mem.approve_proposal(prop2["proposal_id"], decided_by="tim")
    assert app["status"] == "approved"

    res = mem.search("alpha", "host_role")
    assert res["count"] == 1
    rec = res["records"][0]
    assert rec["value"] == "approved lab workbench"
    assert rec["version"] == 1
    assert rec["untrusted_data"] is True


def test_namespace_isolation_duplicates_and_secret_rejection(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    mem = MemoryService(db)
    p = mem.propose(namespace="proj-a", operation="create", key="lang", value="python")
    app = mem.approve_proposal(p["proposal_id"], decided_by="tim")
    rec_id = app["record_id"]

    assert mem.get("proj-a", rec_id)["found"] is True
    assert mem.get("proj-b", rec_id)["found"] is False
    assert mem.search("proj-b", "python")["count"] == 0

    with pytest.raises(PolicyViolationError):
        mem.propose(namespace="proj-a", operation="create", key="lang", value="duplicate")

    with pytest.raises(PolicyViolationError):
        mem.propose(
            namespace="proj-a",
            operation="create",
            key="note",
            value="secret sk-AbCdEfGhIjKlMnOpQrStUv",
        )
    with pytest.raises(PolicyViolationError):
        mem.propose(namespace="proj-a", operation="create", key="api_key", value="12345")


def test_update_delete_restart_persistence_and_backup_restore(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    backup_file = tmp_path / "backups" / "memory.bak"
    mem = MemoryService(db)

    p1 = mem.propose(namespace="lab", operation="create", key="k1", value="v1")
    rec_id = mem.approve_proposal(p1["proposal_id"], decided_by="tim")["record_id"]

    p_upd = mem.propose(
        namespace="lab", operation="update", key="k1", value="v2", record_id=rec_id
    )
    mem.approve_proposal(p_upd["proposal_id"], decided_by="tim")

    # Backup after v2
    mem.backup_database(backup_file)
    assert backup_file.is_file()

    # Delete record after backup
    p_del = mem.propose(namespace="lab", operation="delete", key="k1", record_id=rec_id)
    mem.approve_proposal(p_del["proposal_id"], decided_by="tim")
    assert mem.get("lab", rec_id)["found"] is False

    # Restore backup and simulate process restart with fresh MemoryService instance
    mem.restore_database(backup_file)
    restarted = MemoryService(db)
    got = restarted.get("lab", rec_id)
    assert got["found"] is True
    assert got["record"]["value"] == "v2"
    assert got["record"]["version"] == 2


def test_memory_admin_cli_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "cli.db"
    bak = tmp_path / "cli.bak"
    mem = MemoryService(db)
    p = mem.propose(namespace="cli", operation="create", key="item", value="val")

    assert admin_main(["--db", str(db), "list-pending"]) == 0
    assert p["proposal_id"] in capsys.readouterr().out

    assert admin_main(["--db", str(db), "approve", p["proposal_id"], "--by", "tim"]) == 0
    assert "approved" in capsys.readouterr().out

    assert admin_main(["--db", str(db), "backup", str(bak)]) == 0
    assert admin_main(["--db", str(db), "restore", str(bak)]) == 0


def test_search_escapes_like_wildcards(tmp_path: Path) -> None:
    """Regression test for F-001: % and _ in search queries must match literally."""
    mem = MemoryService(tmp_path / "wild.db")
    p1 = mem.propose(namespace="ns", operation="create", key="plain", value="hello world")
    mem.approve_proposal(p1["proposal_id"], decided_by="tim")
    p2 = mem.propose(namespace="ns", operation="create", key="pct", value="100% done")
    mem.approve_proposal(p2["proposal_id"], decided_by="tim")

    assert mem.search("ns", "%")["count"] == 1
    assert mem.search("ns", "%")["records"][0]["key"] == "pct"
    assert mem.search("ns", "_")["count"] == 0


def test_update_and_delete_reject_mismatched_key_for_record_id(tmp_path: Path) -> None:
    """Regression test for AUD-F04: update/delete proposals cannot spoof record key."""
    mem = MemoryService(tmp_path / "spoof.db")
    p = mem.propose(namespace="lab", operation="create", key="critical_policy", value="keep")
    rid = mem.approve_proposal(p["proposal_id"], decided_by="tim")["record_id"]

    with pytest.raises(PolicyViolationError, match="does not match target record key"):
        mem.propose(
            namespace="lab",
            operation="delete",
            key="harmless_temp",
            record_id=rid,
        )
    with pytest.raises(PolicyViolationError, match="does not match target record key"):
        mem.propose(
            namespace="lab",
            operation="update",
            key="harmless_temp",
            value="mutated",
            record_id=rid,
        )
    assert mem.get("lab", rid)["found"] is True


def test_source_rejects_secrets_restore_validates_schema_and_special_char_paths(
    tmp_path: Path,
) -> None:
    """Regression test for AUD-F07: secret source rejection, schema-checked restore, # URI."""
    special_dir = tmp_path / "dir#with?percent%1"
    special_dir.mkdir()
    db = special_dir / "mem#1.db"
    mem = MemoryService(db)

    with pytest.raises(PolicyViolationError, match="source"):
        mem.propose(
            namespace="lab",
            operation="create",
            key="k1",
            value="harmless",
            source="sk-AbCdEfGhIjKlMnOpQrStUv",
        )

    p = mem.propose(namespace="lab", operation="create", key="k1", value="ok", source="tim")
    mem.approve_proposal(p["proposal_id"], decided_by="tim")
    assert mem.search("lab", "k1")["count"] == 1

    empty_db = tmp_path / "empty.db"
    sqlite3.connect(str(empty_db)).close()
    with pytest.raises(PolicyViolationError, match="missing required memory schema"):
        mem.restore_database(empty_db)
    assert mem.search("lab", "k1")["count"] == 1


def test_readonly_queries_avoid_repeated_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for AUD-F14: already-migrated MemoryService skips _migrate()."""
    db = tmp_path / "ro_dir" / "memory.db"
    mem = MemoryService(db)
    p = mem.propose(namespace="lab", operation="create", key="k1", value="v1")
    rid = mem.approve_proposal(p["proposal_id"], decided_by="tim")["record_id"]

    def _fail_migrate(self: MemoryService) -> None:
        raise AssertionError("_migrate() should not run on an already-migrated DB")

    monkeypatch.setattr(MemoryService, "_migrate", _fail_migrate)
    ro_mem = MemoryService(db)
    assert ro_mem.search("lab", "k1")["count"] == 1
    assert ro_mem.get("lab", rid)["found"] is True
