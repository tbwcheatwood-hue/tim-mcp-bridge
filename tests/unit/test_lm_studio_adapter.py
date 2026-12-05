"""Unit tests for LM Studio adapter (explicit simulated mode and no silent fallback)."""

from __future__ import annotations

import socket

import pytest

from bridge.adapters.lm_studio import LMStudioAdapter
from bridge.policy import BridgeConfig


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.asyncio
async def test_simulated_mode_explicitly_labeled() -> None:
    """Simulated mode must explicitly report simulated=True and simulated source."""
    cfg = BridgeConfig(mode="simulated")
    adapter = LMStudioAdapter(cfg)

    health = await adapter.check_health()
    assert health["simulated"] is True
    assert health["status"] == "healthy"
    assert health["source"] == "simulated:lm-studio"

    inv = await adapter.get_model_inventory()
    assert inv["simulated"] is True
    assert inv["status"] == "healthy"
    assert inv["loaded_count"] == 1
    assert inv["untrusted_data"] is True


@pytest.mark.asyncio
async def test_live_mode_never_falls_back_to_simulated_fixtures() -> None:
    """When live endpoint is down, live mode must return unreachable, never simulated."""
    dead_port = _unused_loopback_port()
    cfg = BridgeConfig(
        mode="live",
        lm_studio_base_url=f"http://127.0.0.1:{dead_port}",
        timeout_seconds=0.5,
    )
    adapter = LMStudioAdapter(cfg)

    health = await adapter.check_health()
    assert health["simulated"] is False
    assert health["status"] == "unreachable"
    assert health["error"] is not None

    inv = await adapter.get_model_inventory()
    assert inv["simulated"] is False
    assert inv["status"] == "unreachable"
    assert inv["loaded_models"] == []
