"""API surface, loopback guard, and secret-handling tests."""

from __future__ import annotations

from fastapi.testclient import TestClient

from conftest import FAKE_GOOGLE_KEY, REPO_ROOT
from ide_server.app import create_app
from ide_server.config import Settings


def test_health_reports_live_mode(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["mode"] == "LIVE"
    assert body["simulated"] is False
    assert body["policy"]["read_only"] is True
    assert body["policy"]["kill_switch"] is False


def test_index_serves_the_prototype(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "MCP IDE" in response.text


def test_host_guard_rejects_non_loopback(settings):
    app = create_app(settings)
    with TestClient(app, base_url="http://evil.example") as evil:
        response = evil.get("/api/health")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "HOST_NOT_ALLOWED"


def test_cross_origin_mutation_rejected(client):
    response = client.post(
        "/api/state",
        json={"read_only": False},
        headers={"Origin": "https://attacker.example"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CROSS_ORIGIN_BLOCKED"
    assert client.get("/api/state").json()["read_only"] is True


def test_state_toggle_is_audited(client):
    response = client.post("/api/state", json={"read_only": False})
    assert response.status_code == 200
    assert response.json()["read_only"] is False
    events = client.get("/api/audit").json()["events"]
    assert any(event["action"] == "policy.update" for event in events)


def test_gemini_missing_key_returns_400_without_echoing_anything(client):
    response = client.post(
        "/api/chat/gemini",
        json={"model": "gemini-3-flash-preview", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "GEMINI_KEY_MISSING"
    assert FAKE_GOOGLE_KEY not in response.text
    assert "AIza" not in response.text


def test_gemini_rejects_invalid_model_before_network(settings):
    with_key = Settings(
        repo_root=settings.repo_root,
        db_path=settings.db_path,
        bridge_cwd=settings.bridge_cwd,
        gemini_api_key="test-key-not-real",
    )
    app = create_app(with_key)
    with TestClient(app, base_url="http://127.0.0.1:8787") as scoped:
        response = scoped.post(
            "/api/chat/gemini",
            json={"model": "../../etc", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_MODEL"


def test_lm_studio_rejects_non_loopback_base(client):
    response = client.get("/api/chat/lmstudio/models", params={"base": "http://example.com/v1"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "NON_LOOPBACK"


def test_chat_blocked_by_kill_switch(client):
    client.post("/api/state", json={"kill_switch": True})
    response = client.post(
        "/api/chat/gemini",
        json={"model": "gemini-3-flash-preview", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "KILL_SWITCH"


def test_client_audit_append_is_redacted(client):
    secret = FAKE_GOOGLE_KEY
    response = client.post(
        "/api/audit",
        json={
            "actor": "User",
            "action": "sandbox_fault",
            "verdict": "DENY",
            "details": f"injected with key {secret}",
            "simulated": True,
        },
    )
    assert response.status_code == 200
    events = client.get("/api/audit").json()["events"]
    assert events[0]["action"] == "sandbox_fault"
    assert events[0]["mode"] == "SIMULATED"
    assert secret not in events[0]["details"]


def test_mcp_call_rejects_non_allowlisted_tool(client):
    response = client.post("/api/mcp/call", json={"tool": "shell_exec", "arguments": {}})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TOOL_NOT_ALLOWED"


def test_mcp_unavailable_is_reported_not_faked(settings):
    app = create_app(settings)  # fixture repo has only a stub bridge module
    with TestClient(app, base_url="http://127.0.0.1:8787") as scoped:
        response = scoped.get("/api/mcp/capabilities")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "MCP_UNAVAILABLE"
    assert "simulated" in body and body["simulated"] is False


def test_repo_root_matches_workspace():
    assert (REPO_ROOT / "tim_lab_mcp_ide.html").is_file()


def test_workbench_escapes_memory_fields_and_removes_inline_proposal_handlers():
    html = (REPO_ROOT / "tim_lab_mcp_ide.html").read_text(encoding="utf-8")
    assert "${rec.id}" not in html
    assert "${rec.namespace}" not in html
    assert "onclick=\"resolveProposal('${item.id}'" not in html
    assert "escapeHtml(rec.id)" in html
    assert 'data-proposal="${escapeHtml(item.id)}"' in html
