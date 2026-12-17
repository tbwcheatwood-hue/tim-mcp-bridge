"""Shared memory and human approval queue tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import unlock
from ide_server.app import create_app
from ide_server.config import ConfigError, Settings, load_settings


def _propose(client: TestClient, **overrides):
    payload = {
        "operation": "create",
        "namespace": "decisions",
        "key": "road_dog_scope",
        "value": "Road Dog adapter is read-only /health.",
        "source": "pytest",
    }
    payload.update(overrides)
    return client.post("/api/memory/propose", json=payload)


def _memory_snapshot(db_path: Path):
    """Return the stored memory records and proposals, excluding audit events."""
    if not db_path.is_file():
        return (), ()
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        records = tuple(
            conn.execute(
                "SELECT id, namespace, key, value, version, source, created_at, updated_at "
                "FROM memory_records ORDER BY id"
            ).fetchall()
        )
        proposals = tuple(
            conn.execute(
                "SELECT id, operation, namespace, key, value, target_id, source, reason, "
                "status, created_at, decided_at, decided_by "
                "FROM memory_proposals ORDER BY id"
            ).fetchall()
        )
        return records, proposals
    finally:
        conn.close()


def test_propose_blocked_while_read_only(client, settings):
    before = _memory_snapshot(settings.db_path)
    response = _propose(client)
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "READ_ONLY"
    assert client.get("/api/memory/proposals").json()["count"] == 0
    assert _memory_snapshot(settings.db_path) == before


def test_propose_disabled_without_explicit_opt_in(client, settings):
    unlock(client)
    before = _memory_snapshot(settings.db_path)
    response = _propose(client)
    assert response.status_code == 423
    body = response.json()
    assert body["error"]["code"] == "MEMORY_PROPOSE_DISABLED"
    assert "BRIDGE_MEMORY_PROPOSE_ENABLED" in body["error"]["message"]
    assert _memory_snapshot(settings.db_path) == before
    assert client.get("/api/memory/proposals").json()["count"] == 0
    assert client.get("/api/memory/search").json()["count"] == 0

    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    assert any(
        event["action"] == "memory.propose"
        and "MEMORY_PROPOSE_DISABLED" in event["details"]
        for event in events
    )


def test_existing_proposals_survive_denials_and_reads_stay_available_in_read_only(
    client, opt_in_client, settings
):
    unlock(opt_in_client)
    created = _propose(opt_in_client)
    assert created.status_code == 200, created.text
    proposal_id = created.json()["proposal_id"]
    assert _memory_snapshot(settings.db_path)[1][0][0] == proposal_id

    # Default read-only client can read proposals and search records.
    pending = client.get("/api/memory/proposals").json()
    assert pending["count"] == 1
    assert pending["proposals"][0]["id"] == proposal_id
    assert pending["proposals"][0]["status"] == "pending"
    assert client.get("/api/memory/search").json()["count"] == 0

    before = _memory_snapshot(settings.db_path)
    denied_read_only = _propose(client)
    assert denied_read_only.status_code == 423
    assert denied_read_only.json()["error"]["code"] == "READ_ONLY"
    assert _memory_snapshot(settings.db_path) == before

    # Writable mode without the separate opt-in still denies and preserves proposals.
    unlock(client)
    denied_opt_in = _propose(client, key="other_key", value="must not queue")
    assert denied_opt_in.status_code == 423
    assert denied_opt_in.json()["error"]["code"] == "MEMORY_PROPOSE_DISABLED"
    assert _memory_snapshot(settings.db_path) == before
    assert client.get("/api/memory/proposals").json()["count"] == 1


def test_create_proposal_is_queued_not_committed(opt_in_client, settings):
    unlock(opt_in_client)
    before = _memory_snapshot(settings.db_path)
    response = _propose(opt_in_client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["committed"] is False
    assert body["status"] == "queued_for_human_approval"
    proposal_id = body["proposal_id"]

    assert opt_in_client.get("/api/memory/search").json()["count"] == 0
    pending = opt_in_client.get("/api/memory/proposals").json()
    assert pending["count"] == 1
    assert pending["proposals"][0]["id"] == proposal_id
    assert pending["proposals"][0]["status"] == "pending"
    records, proposals = _memory_snapshot(settings.db_path)
    assert records == before[0]
    assert len(proposals) == 1


def test_default_opt_in_is_false_and_env_parses(repo, monkeypatch):
    assert Settings(repo_root=repo).memory_propose_enabled is False

    monkeypatch.setenv("IDE_REPO_ROOT", str(repo))
    monkeypatch.delenv("IDE_READ_ONLY", raising=False)
    monkeypatch.delenv("IDE_KILL_SWITCH", raising=False)
    monkeypatch.delenv("BRIDGE_MEMORY_PROPOSE_ENABLED", raising=False)
    assert load_settings().memory_propose_enabled is False

    monkeypatch.setenv("BRIDGE_MEMORY_PROPOSE_ENABLED", "true")
    assert load_settings().memory_propose_enabled is True

    monkeypatch.setenv("BRIDGE_MEMORY_PROPOSE_ENABLED", "0")
    assert load_settings().memory_propose_enabled is False

    monkeypatch.setenv("BRIDGE_MEMORY_PROPOSE_ENABLED", "not-a-bool")
    try:
        load_settings()
    except ConfigError:
        pass
    else:  # pragma: no cover - explicit failure message
        raise AssertionError("invalid opt-in value must be rejected")


def test_opt_in_is_reported_in_policy_health_and_status(client, opt_in_client):
    default_policy = client.get("/api/health").json()["policy"]
    assert default_policy["memory_propose_enabled"] is False
    assert client.get("/api/state").json()["memory_propose_enabled"] is False
    assert client.get("/api/status").json()["memory_propose_enabled"] is False

    enabled_health = opt_in_client.get("/api/health").json()
    assert enabled_health["policy"]["memory_propose_enabled"] is True
    assert enabled_health["features"]["memory_propose"] is True
    assert opt_in_client.get("/api/state").json()["memory_propose_enabled"] is True
    assert opt_in_client.get("/api/status").json()["memory_propose_enabled"] is True


def test_approve_commits_and_persists(opt_in_client, settings):
    unlock(opt_in_client)
    proposal_id = _propose(opt_in_client).json()["proposal_id"]
    approved = opt_in_client.post(
        f"/api/memory/proposals/{proposal_id}/approve", json={"actor": "tim"}
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["committed"] is True
    record = body["record"]
    assert record["value"].startswith("Road Dog")
    assert record["version"] == 1

    search = opt_in_client.get("/api/memory/search", params={"q": "Road Dog"}).json()
    assert search["count"] == 1
    assert search["untrusted_data"] is True

    second_app = create_app(settings)
    with TestClient(second_app, base_url="http://127.0.0.1:8787") as fresh:
        assert fresh.get("/api/memory/search").json()["count"] == 1


def test_reject_never_mutates_records(opt_in_client):
    unlock(opt_in_client)
    proposal_id = _propose(opt_in_client).json()["proposal_id"]
    rejected = opt_in_client.post(
        f"/api/memory/proposals/{proposal_id}/reject", json={"actor": "tim"}
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["committed"] is False
    assert rejected.json()["proposal"]["status"] == "rejected"
    assert opt_in_client.get("/api/memory/search").json()["count"] == 0
    assert opt_in_client.get("/api/memory/proposals").json()["count"] == 0
    assert (
        opt_in_client.get("/api/memory/proposals", params={"status": "rejected"}).json()[
            "count"
        ]
        == 1
    )


def test_update_requires_approval_and_bumps_version(opt_in_client):
    unlock(opt_in_client)
    create_id = _propose(opt_in_client).json()["proposal_id"]
    record = opt_in_client.post(
        f"/api/memory/proposals/{create_id}/approve", json={}
    ).json()["record"]

    proposal_id = _propose(
        opt_in_client,
        operation="update",
        value="Road Dog adapter scope expanded to /health and /version.",
        target_id=record["id"],
    ).json()["proposal_id"]

    stored = opt_in_client.get("/api/memory/search").json()["records"][0]
    assert stored["value"].startswith("Road Dog adapter is read-only")

    approved = opt_in_client.post(f"/api/memory/proposals/{proposal_id}/approve", json={})
    assert approved.status_code == 200, approved.text
    updated = approved.json()["record"]
    assert updated["version"] == 2
    assert "/version" in updated["value"]


def test_rejected_update_leaves_record_untouched(opt_in_client):
    unlock(opt_in_client)
    create_id = _propose(opt_in_client).json()["proposal_id"]
    record = opt_in_client.post(
        f"/api/memory/proposals/{create_id}/approve", json={}
    ).json()["record"]

    proposal_id = _propose(
        opt_in_client, operation="update", value="malicious replacement", target_id=record["id"]
    ).json()["proposal_id"]
    opt_in_client.post(f"/api/memory/proposals/{proposal_id}/reject", json={})

    stored = opt_in_client.get("/api/memory/get", params={"id": record["id"]}).json()["record"]
    assert stored["value"] == record["value"]
    assert stored["version"] == 1


def test_approved_delete_removes_record(opt_in_client):
    unlock(opt_in_client)
    create_id = _propose(opt_in_client).json()["proposal_id"]
    record = opt_in_client.post(
        f"/api/memory/proposals/{create_id}/approve", json={}
    ).json()["record"]

    delete_id = _propose(
        opt_in_client, operation="delete", value=None, target_id=record["id"]
    ).json()["proposal_id"]
    approved = opt_in_client.post(f"/api/memory/proposals/{delete_id}/approve", json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["record"] is None
    assert opt_in_client.get("/api/memory/search").json()["count"] == 0
    missing = opt_in_client.get("/api/memory/get", params={"id": record["id"]})
    assert missing.status_code == 404


def test_invalid_namespace_rejected(opt_in_client):
    unlock(opt_in_client)
    response = _propose(opt_in_client, namespace="../etc")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_NAMESPACE"


def test_duplicate_create_conflicts_without_mutation(opt_in_client):
    unlock(opt_in_client)
    first = _propose(opt_in_client).json()["proposal_id"]
    opt_in_client.post(f"/api/memory/proposals/{first}/approve", json={})
    duplicate = _propose(opt_in_client)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "RECORD_EXISTS"
    assert opt_in_client.get("/api/memory/search").json()["count"] == 1


def test_rejected_proposal_cannot_be_approved_later(opt_in_client):
    unlock(opt_in_client)
    proposal_id = _propose(opt_in_client).json()["proposal_id"]
    opt_in_client.post(f"/api/memory/proposals/{proposal_id}/reject", json={})
    response = opt_in_client.post(f"/api/memory/proposals/{proposal_id}/approve", json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PROPOSAL_ALREADY_DECIDED"
    assert opt_in_client.get("/api/memory/search").json()["count"] == 0
