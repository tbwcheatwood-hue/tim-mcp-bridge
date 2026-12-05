"""Fault-injection tests against a local ephemeral loopback HTTP sandbox."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from bridge.adapters.lm_studio import LMStudioAdapter
from bridge.policy import BridgeConfig


class _SandboxState:
    def __init__(self) -> None:
        self.behavior = "healthy"


class _SandboxServer(ThreadingHTTPServer):
    request_queue_size = 32


def _start_sandbox(state: _SandboxState) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            mode = state.behavior
            if mode == "slow":
                time.sleep(0.9)
            if mode == "unauthorized":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                self.end_headers()
                return
            if mode == "bad_json":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{not-valid-json")
                return
            if mode == "oversized":
                payload = b'{"data":[{"id":"' + (b"x" * 4096) + b'"}]}'
                self.send_response(200)
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path == "/v1/models":
                body = json.dumps({"object": "list", "data": [{"id": "sandbox-model"}]}).encode()
            else:
                body = json.dumps(
                    {
                        "data": [
                            {"id": "sandbox-model", "type": "llm", "state": "loaded"}
                        ]
                    }
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _SandboxServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


@pytest.mark.asyncio
async def test_fault_modes_and_concurrency() -> None:
    state = _SandboxState()
    server, port = _start_sandbox(state)
    cfg = BridgeConfig(
        mode="live",
        lm_studio_base_url=f"http://127.0.0.1:{port}",
        timeout_seconds=0.5,
        max_bytes=1024,
    )
    adapter = LMStudioAdapter(cfg)
    try:
        # Healthy + concurrent calls
        results = await asyncio.gather(
            *[adapter.check_health() for _ in range(5)],
            *[adapter.get_model_inventory() for _ in range(5)],
        )
        assert all(r["status"] == "healthy" and r["simulated"] is False for r in results)

        # Unauthorized (401)
        state.behavior = "unauthorized"
        unauth = await adapter.check_health()
        assert unauth["status"] == "unauthorized"

        # Redirect disallowed -> malformed
        state.behavior = "redirect"
        redir = await adapter.check_health()
        assert redir["status"] == "malformed"

        # Invalid JSON -> malformed
        state.behavior = "bad_json"
        bad = await adapter.check_health()
        assert bad["status"] == "malformed"

        # Oversized payload -> malformed
        state.behavior = "oversized"
        big = await adapter.get_model_inventory()
        assert big["status"] == "malformed"
        assert "max_bytes" in (big["error"] or "")

        # Timeout -> unreachable
        state.behavior = "slow"
        slow = await adapter.check_health()
        assert slow["status"] == "unreachable"
        assert "timed out" in (slow["error"] or "")
    finally:
        server.shutdown()
        server.server_close()

    # Stopped sandbox -> honest unreachable
    stopped = await adapter.check_health()
    assert stopped["status"] == "unreachable"
    assert stopped["simulated"] is False
