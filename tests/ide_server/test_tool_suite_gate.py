"""IDE-side write gate, audit trail and security tests for bridge MCP tools."""

from __future__ import annotations

import json

import pytest

from conftest import REPO_ROOT, unlock
from ide_server.actions import (
    READ_ONLY_MODULAR_TOOLS,
    TOOL_MANIFEST_PATH,
    TOOL_TIERS,
    WRITE_MODULAR_TOOLS,
    authorize_tool_call,
)
from ide_server.audit import AuditLog
from ide_server.bridge import ALLOWED_TOOLS, MCPBridge, READ_ONLY_TOOLS, WRITE_TOOLS
from ide_server.db import Database
from ide_server.errors import PolicyError
from ide_server.security import is_allowed_local_ip, ssrf_host_allowed


def test_tool_tiers_come_from_the_shared_bridge_manifest():
    manifest_path = REPO_ROOT / "tim-mcp-bridge/src/bridge/tools/manifest.json"
    assert TOOL_MANIFEST_PATH == manifest_path
    entries = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(entries) == 64
    assert TOOL_TIERS == {entry["name"]: entry["tier"] for entry in entries}


def test_every_bridge_tool_is_in_the_ide_allowlist_and_tiered():
    assert TOOL_TIERS
    assert WRITE_MODULAR_TOOLS == {name for name, tier in TOOL_TIERS.items() if tier in {"write", "exec"}}
    assert READ_ONLY_MODULAR_TOOLS == {name for name, tier in TOOL_TIERS.items() if tier == "read"}
    assert ALLOWED_TOOLS == set(TOOL_TIERS)
    assert READ_ONLY_TOOLS == READ_ONLY_MODULAR_TOOLS
    assert WRITE_TOOLS == WRITE_MODULAR_TOOLS
    for name in READ_ONLY_MODULAR_TOOLS:
        assert name in ALLOWED_TOOLS
        assert name not in WRITE_TOOLS
    for name in WRITE_MODULAR_TOOLS:
        assert name in ALLOWED_TOOLS
        assert name not in READ_ONLY_TOOLS


def test_authorize_tool_call_blocks_write_and_exec_in_read_only():
    for name in WRITE_MODULAR_TOOLS:
        with pytest.raises(PolicyError) as excinfo:
            authorize_tool_call(tool=name, read_only=True, kill_switch=False)
        assert excinfo.value.code == "READ_ONLY"
        assert excinfo.value.status == 423
        assert authorize_tool_call(tool=name, read_only=False, kill_switch=False) == TOOL_TIERS[name]
    for name in READ_ONLY_MODULAR_TOOLS:
        assert authorize_tool_call(tool=name, read_only=True, kill_switch=False) == "read"
    with pytest.raises(PolicyError) as killed:
        authorize_tool_call(tool="bridge_health", read_only=False, kill_switch=True)
    assert killed.value.code == "KILL_SWITCH"


def test_ide_mcp_call_blocks_write_tool_when_read_only(client):
    response = client.post(
        "/api/mcp/call",
        json={"tool": "bridge_health", "arguments": {}},
    )
    # bridge_health is read-tier, so it passes the gate and tries the real bridge.
    assert response.status_code != 423

    for tool_name in sorted(WRITE_MODULAR_TOOLS):
        blocked = client.post("/api/mcp/call", json={"tool": tool_name, "arguments": {}})
        assert blocked.status_code == 423, blocked.text
        body = blocked.json()
        assert body["error"]["code"] == "READ_ONLY"

    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    actions = {event["action"]: event for event in events}
    assert "mcp.ide_write_file" in actions
    details = json.loads(actions["mcp.ide_write_file"]["details"])
    assert details["code"] == "READ_ONLY"
    assert details["tier"] == "write"
    assert json.loads(actions["mcp.ide_run_task"]["details"])["tier"] == "exec"


def test_ide_mcp_call_blocks_exec_tool_with_kill_switch(client):
    unlock(client)
    client.post("/api/state", json={"kill_switch": True})
    response = client.post("/api/mcp/call", json={"tool": "build_run", "arguments": {}})
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "KILL_SWITCH"
    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    assert any(event["action"] == "mcp.build_run" for event in events)


def test_ide_mcp_call_unknown_tool_is_denied_and_audited(client):
    response = client.post("/api/mcp/call", json={"tool": "not_a_tool", "arguments": {}})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TOOL_NOT_ALLOWED"
    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    assert any(event["action"] == "mcp.not_a_tool" for event in events)


def test_mcp_bridge_call_refuses_write_before_spawning(settings, monkeypatch):
    bridge = MCPBridge(settings)
    called = {"spawned": False}

    def fail_spawn(*args, **kwargs):
        called["spawned"] = True
        raise AssertionError("bridge should not spawn for a blocked write tool")

    monkeypatch.setattr("ide_server.bridge.stdio_client", fail_spawn)
    import asyncio

    with pytest.raises(PolicyError) as excinfo:
        asyncio.run(
            bridge.call("ide_write_file", {}, read_only=True, kill_switch=False)
        )
    assert excinfo.value.code == "READ_ONLY"
    assert called["spawned"] is False


def test_audit_record_tool_call_redacts_and_includes_tier(tmp_path):
    db = Database(tmp_path / "audit.db")
    audit = AuditLog(db)
    audit.record_tool_call(
        tool="build_run",
        tier="exec",
        verdict="DENY",
        details={
            "arguments": {
                "prompt": "leak AIza" + "X" * 30,
                "content": "full file content",
                "value": "persistent memory value",
                "replacement": "patched lines",
                "text": "raw prompt text",
                "diff_text": "secret diff body",
                "sql": "SELECT secret FROM hidden",
                "query": "private scratchpad query",
                "cmd": "sh -c secretcmd",
                "stdout": "leaked stdout body",
                "stderr": "leaked stderr body",
                "python_script": "secret code mode script",
                "new_body": "secret replacement body",
                "raw_text": '{"secret": "raw payload"}',
                "expression": "secret debug expression",
                "observations": ["secret observation"],
                "payload": {"rows": ["secret widget payload"]},
                "snippet": "secret source snippet",
            }
        },
    )
    events = audit.recent(limit=5)
    assert events[0]["action"] == "mcp.build_run"
    assert events[0]["verdict"] == "DENY"
    assert '"tier":"exec"' in events[0]["details"].replace(" ", "")
    for leaked in (
        "AIza",
        "full file content",
        "persistent memory value",
        "patched lines",
        "raw prompt text",
        "secret diff body",
        "SELECT secret FROM hidden",
        "private scratchpad query",
        "sh -c secretcmd",
        "leaked stdout body",
        "leaked stderr body",
        "secret code mode script",
        "secret replacement body",
        "raw payload",
        "secret debug expression",
        "secret observation",
        "secret widget payload",
        "secret source snippet",
    ):
        assert leaked not in events[0]["details"]


def test_security_ssrf_range_helper():
    import ipaddress

    assert is_allowed_local_ip(ipaddress.ip_address("127.0.0.1"))
    assert is_allowed_local_ip(ipaddress.ip_address("10.1.2.3"))
    assert is_allowed_local_ip(ipaddress.ip_address("172.16.0.5"))
    assert is_allowed_local_ip(ipaddress.ip_address("192.168.1.5"))
    assert is_allowed_local_ip(ipaddress.ip_address("100.64.0.1"))
    assert not is_allowed_local_ip(ipaddress.ip_address("8.8.8.8"))
    assert not is_allowed_local_ip(ipaddress.ip_address("169.254.169.254"))
    assert not is_allowed_local_ip(ipaddress.ip_address("100.128.0.1"))
    assert ssrf_host_allowed("127.0.0.1")
    assert not ssrf_host_allowed("8.8.8.8")
