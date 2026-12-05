"""Unit tests for LM Studio adapter (explicit simulated mode and no silent fallback)."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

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


@pytest.mark.asyncio
async def test_inventory_truncation_flag_type_validation_and_redaction() -> None:
    """Regression test for AUD-F13: truncation metadata, int validation, full redaction."""
    models = [
        {
            "id": f"model-{i}",
            "type": "llm",
            "publisher": "pub",
            "arch": "Bearer sk-SecretArchToken1234567890",
            "quantization": "Q4",
            "state": "loaded" if i == 0 else "not-loaded",
            "max_context_length": True if i == 0 else 8192,
            "loaded_context_length": {"nested": "bad"} if i == 0 else 4096,
            "capabilities": ["sk-SecretCapToken1234567890"],
        }
        for i in range(105)
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"data": models}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        adapter = LMStudioAdapter(
            BridgeConfig(mode="live", lm_studio_base_url=f"http://127.0.0.1:{port}")
        )
        inv = await adapter.get_model_inventory()
        assert inv["status"] == "healthy"
        assert inv["total_count"] == 100
        assert inv["raw_total_count"] == 105
        assert inv["truncated"] is True
        first = inv["available_models"][0]
        assert first["max_context_length"] is None
        assert first["loaded_context_length"] is None
        assert "SecretArchToken1234567890" not in first["arch"]
        assert "SecretCapToken1234567890" not in first["capabilities"][0]
    finally:
        srv.shutdown()
        srv.server_close()
