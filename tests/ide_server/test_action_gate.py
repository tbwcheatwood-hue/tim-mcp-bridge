"""Controlled action gate tests."""

from __future__ import annotations

import sqlite3

from conftest import FAKE_GOOGLE_KEY, unlock

ACTION = "speak_approved_text"
ARGS = {"text": "Road Dog service health verified."}


def _mint(client, args=None):
    return client.post("/api/actions/token", json={"action": ACTION, "arguments": args or ARGS})


def test_token_executes_once(client):
    unlock(client)
    minted = _mint(client)
    assert minted.status_code == 200, minted.text
    token = minted.json()["token"]
    assert minted.json()["one_time_use"] is True
    assert minted.json()["executable"] is True

    first = client.post(
        "/api/actions/execute", json={"token": token, "action": ACTION, "arguments": ARGS}
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["allowed"] is True
    assert body["simulated"] is True
    assert body["side_effects"] == 0

    replay = client.post(
        "/api/actions/execute", json={"token": token, "action": ACTION, "arguments": ARGS}
    )
    assert replay.status_code == 403
    assert replay.json()["error"]["code"] == "TOKEN_REPLAY"


def test_altered_arguments_denied(client):
    unlock(client)
    token = _mint(client).json()["token"]
    response = client.post(
        "/api/actions/execute",
        json={"token": token, "action": ACTION, "arguments": {"text": "tampered payload"}},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ARGS_MISMATCH"

    # The token was not consumed by the denial, so the bound arguments still work.
    ok = client.post(
        "/api/actions/execute", json={"token": token, "action": ACTION, "arguments": ARGS}
    )
    assert ok.status_code == 200, ok.text


def test_expired_token_denied_without_side_effects(client):
    unlock(client)
    response = client.post(
        "/api/actions/selftest",
        json={"case": "expired", "action": ACTION, "arguments": ARGS},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["allowed"] is False
    assert body["executed"] is False
    assert body["code"] == "TOKEN_EXPIRED"
    assert body["side_effects"] == 0


def test_replay_and_altered_selftests(client):
    unlock(client)
    for case, expected in (("replay", "TOKEN_REPLAY"), ("altered", "ARGS_MISMATCH")):
        response = client.post(
            "/api/actions/selftest", json={"case": case, "action": ACTION, "arguments": ARGS}
        )
        assert response.status_code == 200, response.text
        assert response.json()["allowed"] is False
        assert response.json()["code"] == expected


def test_unknown_token_denied(client):
    unlock(client)
    response = client.post(
        "/api/actions/execute",
        json={"token": "tok_not_a_real_token", "action": ACTION, "arguments": ARGS},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TOKEN_NOT_FOUND"


def test_read_only_and_kill_switch_deny_execution(client):
    minted = _mint(client).json()["token"]
    read_only = client.post(
        "/api/actions/execute", json={"token": minted, "action": ACTION, "arguments": ARGS}
    )
    assert read_only.status_code == 423
    assert read_only.json()["error"]["code"] == "READ_ONLY"

    unlock(client)
    client.post("/api/state", json={"kill_switch": True})
    killed = client.post(
        "/api/actions/execute", json={"token": minted, "action": ACTION, "arguments": ARGS}
    )
    assert killed.status_code == 423
    assert killed.json()["error"]["code"] == "KILL_SWITCH"

    client.post("/api/state", json={"kill_switch": False})
    allowed = client.post(
        "/api/actions/execute", json={"token": minted, "action": ACTION, "arguments": ARGS}
    )
    assert allowed.status_code == 200, allowed.text


def test_token_is_never_stored_in_plaintext(client, settings):
    unlock(client)
    token = _mint(client).json()["token"]
    with sqlite3.connect(str(settings.db_path)) as conn:
        rows = conn.execute("SELECT token_hash FROM action_tokens").fetchall()
    stored = {row[0] for row in rows}
    assert token not in stored
    assert len(stored) == 1
    assert len(next(iter(stored))) == 64


def test_every_attempt_is_audited_redacted(client):
    unlock(client)
    token = _mint(client).json()["token"]
    client.post(
        "/api/actions/execute",
        json={"token": token, "action": ACTION, "arguments": {"text": "leak " + FAKE_GOOGLE_KEY}},
    )
    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    gate_events = [e for e in events if e["action"].startswith("action_gate:")]
    assert gate_events, events
    assert gate_events[0]["details"].find("AIza") == -1
    assert token not in gate_events[0]["details"]


def test_revoke_retires_token(client):
    unlock(client)
    token = _mint(client).json()["token"]
    revoked = client.post("/api/actions/revoke", json={"token": token, "action": ACTION})
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] is True
    response = client.post(
        "/api/actions/execute", json={"token": token, "action": ACTION, "arguments": ARGS}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TOKEN_REPLAY"


def test_action_allowlist_enforced(client):
    response = client.post(
        "/api/actions/token", json={"action": "rm -rf /", "arguments": {}}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "ACTION_NOT_ALLOWED"
