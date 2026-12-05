"""Unit tests for loopback-only read-only observability dashboard."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from bridge.dashboard import classify_indicator, start_dashboard_server
from bridge.policy import BridgeConfig, PolicyViolationError
from bridge.version import get_version


def test_dashboard_rejects_non_loopback_bind() -> None:
    with pytest.raises(PolicyViolationError):
        start_dashboard_server(
            BridgeConfig(mode="simulated"), host="0.0.0.0", port=0  # noqa: S104
        )


def test_classify_indicator_states() -> None:
    now = datetime.now(UTC)
    fresh = now.isoformat()
    old = (now - timedelta(seconds=45)).isoformat()
    assert (
        classify_indicator(status="healthy", simulated=False, observed_at=fresh, now=now)
        == "live"
    )
    assert (
        classify_indicator(status="healthy", simulated=True, observed_at=fresh, now=now)
        == "simulated"
    )
    assert (
        classify_indicator(status="healthy", simulated=False, observed_at=old, now=now)
        == "stale"
    )
    assert (
        classify_indicator(status="unreachable", simulated=False, observed_at=fresh, now=now)
        == "unavailable"
    )


def test_dashboard_serves_html_and_status_json() -> None:
    cfg = BridgeConfig(mode="simulated")
    server = start_dashboard_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        html_resp = httpx.get(f"http://127.0.0.1:{port}/", timeout=2.0)
        assert html_resp.status_code == 200
        assert "Tim AI Lab" in html_resp.text

        api_resp = httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=2.0)
        assert api_resp.status_code == 200
        data = api_resp.json()
        assert data["version"] == get_version()
        assert data["read_only_mode"] is True
        assert data["actions_enabled"] is False
        assert data["adapters"][0]["indicator"] == "simulated"
        assert data["tool_permissions"][-1]["enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
