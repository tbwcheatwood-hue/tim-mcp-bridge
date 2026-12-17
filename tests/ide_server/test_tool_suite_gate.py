"""IDE-side write gate, audit trail and security tests for modular MCP tools."""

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
    manifest_path = REPO_ROOT / "src" / "ide_server" / "tool_manifest.json"
    assert TOOL_MANIFEST_PATH == manifest_path
    entries = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert TOOL_TIERS == {entry["name"]: entry["tier"] for entry in entries}


def test_every_modular_tool_is_in_the_ide_allowlist_and_tiered():
    assert TOOL_TIERS
    assert WRITE_MODULAR_TOOLS == {name for name, tier in TOOL_TIERS.items() if tier in {"write", "exec"}}
    assert READ_ONLY_MODULAR_TOOLS == {name for name, tier in TOOL_TIERS.items() if tier == "read"}
    for name in READ_ONLY_MODULAR_TOOLS:
        assert name in READ_ONLY_TOOLS
        assert name in ALLOWED_TOOLS
        assert name not in WRITE_TOOLS
    for name in WRITE_MODULAR_TOOLS:
        assert name in WRITE_TOOLS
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
        authorize_tool_call(tool="git_status", read_only=False, kill_switch=True)
    assert killed.value.code == "KILL_SWITCH"


def test_ide_mcp_call_blocks_write_tool_when_read_only(client):
    response = client.post(
        "/api/mcp/call",
        json={"tool": "git_status", "arguments": {}},
    )
    # git_status is read-tier, so it passes the gate and tries the real bridge.
    assert response.status_code != 423

    for tool_name in (
        "patch_file",
        "run_allowlisted_cmd",
        "git_stage_and_commit",
        "memory_upsert",
        "apply_unified_diff",
        "start_background_process",
        "scratchpad_upsert",
        "run_tests",
        "git_stash_or_restore",
        "browser_screenshot",
        "browser_console_and_network_audit",
        "mcp_search_and_call",
        "doc_index_build",
        "service_restart_allowlisted",
        "remote_workspace_sync",
    ):
        blocked = client.post("/api/mcp/call", json={"tool": tool_name, "arguments": {}})
        assert blocked.status_code == 423, blocked.text
        body = blocked.json()
        assert body["error"]["code"] == "READ_ONLY"

    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    actions = {event["action"]: event for event in events}
    assert "mcp.patch_file" in actions
    details = json.loads(actions["mcp.patch_file"]["details"])
    assert details["code"] == "READ_ONLY"
    assert details["tier"] == "write"
    assert json.loads(actions["mcp.run_allowlisted_cmd"]["details"])["tier"] == "exec"


def test_ide_mcp_call_blocks_exec_tool_with_kill_switch(client):
    unlock(client)
    client.post("/api/state", json={"kill_switch": True})
    response = client.post("/api/mcp/call", json={"tool": "delegate_to_worker", "arguments": {}})
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "KILL_SWITCH"
    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    assert any(event["action"] == "mcp.delegate_to_worker" for event in events)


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
            bridge.call("patch_file", {}, read_only=True, kill_switch=False)
        )
    assert excinfo.value.code == "READ_ONLY"
    assert called["spawned"] is False


def test_audit_record_tool_call_redacts_and_includes_tier(tmp_path):
    db = Database(tmp_path / "audit.db")
    audit = AuditLog(db)
    audit.record_tool_call(
        tool="delegate_to_worker",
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
    assert events[0]["action"] == "mcp.delegate_to_worker"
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


def test_authorize_indirect_dispatchers_checks_nested_target_tier():
    with pytest.raises(PolicyError) as blocked:
        authorize_tool_call(
            tool="call_discovered_tool",
            read_only=True,
            kill_switch=False,
            arguments={"tool_name": "patch_file", "arguments": {}},
        )
    assert blocked.value.code == "READ_ONLY"
    with pytest.raises(PolicyError) as queued:
        authorize_tool_call(
            tool="task_submit",
            read_only=True,
            kill_switch=False,
            arguments={"tool_name": "run_allowlisted_cmd"},
        )
    assert queued.value.code == "READ_ONLY"
    assert (
        authorize_tool_call(
            tool="call_discovered_tool",
            read_only=True,
            kill_switch=False,
            arguments={"tool_name": "json_repair"},
        )
        == "read"
    )


def test_ide_indirect_dispatch_blocks_nested_write_and_audits(client):
    for tool, target in (
        ("call_discovered_tool", "create_or_overwrite_file"),
        ("task_submit", "run_allowlisted_cmd"),
        ("call_discovered_tool", "graph_add_entity"),
    ):
        response = client.post(
            "/api/mcp/call",
            json={"tool": tool, "arguments": {"tool_name": target, "arguments": {}}},
        )
        assert response.status_code == 423, response.text
        assert response.json()["error"]["code"] == "READ_ONLY"

    events = client.get("/api/audit", params={"verdict": "DENY"}).json()["events"]
    by_action = {event["action"]: event for event in events}
    assert "mcp.call_discovered_tool" in by_action
    details = json.loads(by_action["mcp.call_discovered_tool"]["details"])
    assert details["via"] == "call_discovered_tool"
    assert details["target_tier"] == "write"
    assert "mcp.create_or_overwrite_file" in by_action
    nested = json.loads(by_action["mcp.create_or_overwrite_file"]["details"])
    assert nested["tool"] == "create_or_overwrite_file"
    assert nested["tier"] == "write"
    assert nested["via"] == "call_discovered_tool"
    assert nested["code"] == "READ_ONLY"
    assert "mcp.run_allowlisted_cmd" in by_action
    assert json.loads(by_action["mcp.run_allowlisted_cmd"]["details"])["via"] == "task_submit"
    assert "mcp.graph_add_entity" in by_action


def test_ide_indirect_read_target_passes_gate(client):
    response = client.post(
        "/api/mcp/call",
        json={"tool": "call_discovered_tool", "arguments": {"tool_name": "json_repair"}},
    )
    assert response.status_code != 423
    events = client.get("/api/audit").json()["events"]
    assert any(event["action"].startswith("mcp.call_discovered_tool") for event in events)


def test_ide_indirect_dispatch_blocked_by_kill_switch(client):
    unlock(client)
    client.post("/api/state", json={"kill_switch": True})
    for tool in ("call_discovered_tool", "task_submit"):
        response = client.post(
            "/api/mcp/call",
            json={"tool": tool, "arguments": {"tool_name": "json_repair"}},
        )
        assert response.status_code == 423
        assert response.json()["error"]["code"] == "KILL_SWITCH"


def test_mcp_bridge_refuses_indirect_write_before_spawning(settings, monkeypatch):
    bridge = MCPBridge(settings)
    called = {"spawned": False}

    def fail_spawn(*args, **kwargs):
        called["spawned"] = True
        raise AssertionError("bridge should not spawn for a blocked indirect write")

    monkeypatch.setattr("ide_server.bridge.stdio_client", fail_spawn)
    import asyncio

    with pytest.raises(PolicyError) as excinfo:
        asyncio.run(
            bridge.call(
                "call_discovered_tool",
                {"tool_name": "patch_file", "arguments": {}},
                read_only=True,
                kill_switch=False,
            )
        )
    assert excinfo.value.code == "READ_ONLY"
    assert called["spawned"] is False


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
