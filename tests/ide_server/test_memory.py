"""Shared memory and human approval queue tests."""

from __future__ import annotations

from fastapi.testclient import TestClient

from conftest import unlock
from ide_server.app import create_app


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


def test_propose_blocked_while_read_only(client):
    response = _propose(client)
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "READ_ONLY"
    assert client.get("/api/memory/proposals").json()["count"] == 0


def test_create_proposal_is_queued_not_committed(client):
    unlock(client)
    response = _propose(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["committed"] is False
    assert body["status"] == "queued_for_human_approval"
    proposal_id = body["proposal_id"]

    assert client.get("/api/memory/search").json()["count"] == 0
    pending = client.get("/api/memory/proposals").json()
    assert pending["count"] == 1
    assert pending["proposals"][0]["id"] == proposal_id
    assert pending["proposals"][0]["status"] == "pending"


def test_approve_commits_and_persists(client, settings):
    unlock(client)
    proposal_id = _propose(client).json()["proposal_id"]
    approved = client.post(f"/api/memory/proposals/{proposal_id}/approve", json={"actor": "tim"})
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["committed"] is True
    record = body["record"]
    assert record["value"].startswith("Road Dog")
    assert record["version"] == 1

    search = client.get("/api/memory/search", params={"q": "Road Dog"}).json()
    assert search["count"] == 1
    assert search["untrusted_data"] is True

    second_app = create_app(settings)
    with TestClient(second_app, base_url="http://127.0.0.1:8787") as fresh:
        assert fresh.get("/api/memory/search").json()["count"] == 1


def test_reject_never_mutates_records(client):
    unlock(client)
    proposal_id = _propose(client).json()["proposal_id"]
    rejected = client.post(f"/api/memory/proposals/{proposal_id}/reject", json={"actor": "tim"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["committed"] is False
    assert rejected.json()["proposal"]["status"] == "rejected"
    assert client.get("/api/memory/search").json()["count"] == 0
    assert client.get("/api/memory/proposals").json()["count"] == 0
    assert client.get("/api/memory/proposals", params={"status": "rejected"}).json()["count"] == 1


def test_update_requires_approval_and_bumps_version(client):
    unlock(client)
    create_id = _propose(client).json()["proposal_id"]
    record = client.post(f"/api/memory/proposals/{create_id}/approve", json={}).json()["record"]

    proposal_id = _propose(
        client,
        operation="update",
        value="Road Dog adapter scope expanded to /health and /version.",
        target_id=record["id"],
    ).json()["proposal_id"]

    stored = client.get("/api/memory/search").json()["records"][0]
    assert stored["value"].startswith("Road Dog adapter is read-only")

    approved = client.post(f"/api/memory/proposals/{proposal_id}/approve", json={})
    assert approved.status_code == 200, approved.text
    updated = approved.json()["record"]
    assert updated["version"] == 2
    assert "/version" in updated["value"]


def test_rejected_update_leaves_record_untouched(client):
    unlock(client)
    create_id = _propose(client).json()["proposal_id"]
    record = client.post(f"/api/memory/proposals/{create_id}/approve", json={}).json()["record"]

    proposal_id = _propose(
        client, operation="update", value="malicious replacement", target_id=record["id"]
    ).json()["proposal_id"]
    client.post(f"/api/memory/proposals/{proposal_id}/reject", json={})

    stored = client.get("/api/memory/get", params={"id": record["id"]}).json()["record"]
    assert stored["value"] == record["value"]
    assert stored["version"] == 1


def test_approved_delete_removes_record(client):
    unlock(client)
    create_id = _propose(client).json()["proposal_id"]
    record = client.post(f"/api/memory/proposals/{create_id}/approve", json={}).json()["record"]

    delete_id = _propose(
        client, operation="delete", value=None, target_id=record["id"]
    ).json()["proposal_id"]
    approved = client.post(f"/api/memory/proposals/{delete_id}/approve", json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["record"] is None
    assert client.get("/api/memory/search").json()["count"] == 0
    missing = client.get("/api/memory/get", params={"id": record["id"]})
    assert missing.status_code == 404


def test_invalid_namespace_rejected(client):
    unlock(client)
    response = _propose(client, namespace="../etc")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_NAMESPACE"


def test_duplicate_create_conflicts_without_mutation(client):
    unlock(client)
    first = _propose(client).json()["proposal_id"]
    client.post(f"/api/memory/proposals/{first}/approve", json={})
    duplicate = _propose(client)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "RECORD_EXISTS"
    assert client.get("/api/memory/search").json()["count"] == 1


def test_rejected_proposal_cannot_be_approved_later(client):
    unlock(client)
    proposal_id = _propose(client).json()["proposal_id"]
    client.post(f"/api/memory/proposals/{proposal_id}/reject", json={})
    response = client.post(f"/api/memory/proposals/{proposal_id}/approve", json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PROPOSAL_ALREADY_DECIDED"
    assert client.get("/api/memory/search").json()["count"] == 0
