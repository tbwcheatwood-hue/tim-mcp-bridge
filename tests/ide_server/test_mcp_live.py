"""Real local stdio MCP handshake (LIVE, no mocks).

Skipped only when the bridge interpreter or server module is absent; the skip
reason names the exact missing path.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ide_server.bridge import MCPBridge
from ide_server.config import Settings
from ide_server.errors import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = REPO_ROOT / "tim-mcp-bridge"
BRIDGE_PYTHON = BRIDGE_DIR / ".venv" / "bin" / "python"
BRIDGE_SERVER = BRIDGE_DIR / "src" / "bridge" / "server.py"

pytestmark = pytest.mark.skipif(
    not BRIDGE_PYTHON.is_file() or not BRIDGE_SERVER.is_file(),
    reason=f"local bridge not installed: expected {BRIDGE_PYTHON} and {BRIDGE_SERVER}",
)


def _bridge() -> MCPBridge:
    settings = Settings(
        repo_root=REPO_ROOT,
        db_path=REPO_ROOT / "data" / "pytest_bridge_memory.db",
        bridge_cwd=BRIDGE_DIR,
    )
    return MCPBridge(settings)


def test_availability_reports_real_bridge():
    status = _bridge().availability()
    assert status["available"] is True, status
    assert status["transport"] == "stdio"
    assert status["reason"] is None


def test_stdio_handshake_and_capabilities():
    bridge = _bridge()
    result = asyncio.run(
        bridge.call("bridge_capabilities", {}, read_only=True, kill_switch=False)
    )
    assert result["mode"] == "LIVE"
    assert result["simulated"] is False
    assert result["transport"] == "stdio"
    payload = result["result"]
    assert payload["transport"] == "stdio"
    assert isinstance(payload["version"], str) and payload["version"]
    assert payload["read_only_mode"] is True
    assert "supported_tools" in payload
    assert "bridge_capabilities" in payload["supported_tools"]


def test_live_policy_rejection_does_not_hit_network():
    bridge = _bridge()
    result = asyncio.run(
        bridge.call(
            "service_status",
            {"service_id": "http://169.254.169.254/latest/meta-data"},
            read_only=True,
            kill_switch=False,
        )
    )
    payload = result["result"]
    assert payload["status"] == "rejected"
    assert payload["source"] == "policy"


def test_unknown_tool_is_refused_before_spawn():
    bridge = _bridge()
    with pytest.raises(ValidationError) as excinfo:
        asyncio.run(bridge.call("shell_exec", {"cmd": "id"}, read_only=True, kill_switch=False))
    assert excinfo.value.code == "TOOL_NOT_ALLOWED"


def test_child_env_forwards_project_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BRIDGE_PROJECT_CONFIG", "/tmp/chess-project.json")
    monkeypatch.setenv("BRIDGE_WORKSPACE", "/tmp/chess-parent")
    env = _bridge()._child_env(read_only=False, kill_switch=False)
    assert env["BRIDGE_PROJECT_CONFIG"] == "/tmp/chess-project.json"
    assert env["BRIDGE_WORKSPACE"] == "/tmp/chess-parent"
