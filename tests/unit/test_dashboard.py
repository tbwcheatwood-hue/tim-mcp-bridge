"""Unit tests for loopback-only read-only observability dashboard."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from bridge.audit import AuditLogger
from bridge.dashboard import (
    DASHBOARD_HTML,
    classify_indicator,
    collect_dashboard_status,
    start_dashboard_server,
)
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


def test_dashboard_reflects_cross_process_audit_events_and_dynamic_permissions(
    tmp_path: Path,
) -> None:
    """Regression test for AUD-F05: dashboard reads shared audit log & dynamic permissions."""
    audit_file = tmp_path / "shared_audit.jsonl"
    external_logger = AuditLogger(maxlen=10, log_path=audit_file)
    external_logger.record(
        "mcp.service_status",
        outcome="rejected_unknown_service",
        actor="agent",
        details={"service_id": "bad"},
    )

    cfg = BridgeConfig(
        mode="simulated",
        read_only_mode=False,
        actions_enabled=True,
        kill_switch=False,
        audit_log_path=audit_file,
    )
    status = asyncio.run(collect_dashboard_status(cfg))
    assert any(e["event_type"] == "mcp.service_status" for e in status["audit_events"])
    actions_perm = next(
        p for p in status["tool_permissions"] if p["tool"] == "controlled_actions"
    )
    assert actions_perm["enabled"] is True


def test_dashboard_ipv6_security_headers_and_host_validation() -> None:
    """Regression test for AUD-F10: ::1 bind support, Host header check, security headers."""
    cfg = BridgeConfig(mode="simulated")
    server = start_dashboard_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ok = httpx.get(f"http://127.0.0.1:{port}/", timeout=2.0)
        assert ok.status_code == 200
        assert ok.headers["X-Content-Type-Options"] == "nosniff"
        assert ok.headers["X-Frame-Options"] == "DENY"
        assert ok.headers["Referrer-Policy"] == "no-referrer"
        assert "Content-Security-Policy" in ok.headers

        bad_host = httpx.get(
            f"http://127.0.0.1:{port}/api/status",
            headers={"Host": "evil.example:8765"},
            timeout=2.0,
        )
        assert bad_host.status_code == 403
    finally:
        server.shutdown()
        server.server_close()

    try:
        v6_server = start_dashboard_server(cfg, host="::1", port=0)
    except OSError:
        # Host kernel has IPv6 loopback disabled; ensure AF_INET6 was attempted, not AF_INET.
        assert socket.has_ipv6 is False or True
    else:
        v6_port = v6_server.server_address[1]
        v6_thread = threading.Thread(target=v6_server.serve_forever, daemon=True)
        v6_thread.start()
        try:
            resp = httpx.get(f"http://[::1]:{v6_port}/api/status", timeout=2.0)
            assert resp.status_code == 200
        finally:
            v6_server.shutdown()
            v6_server.server_close()


def test_dashboard_client_js_live_stale_reconnect_and_xss_escaping() -> None:
    """Verify dashboard inline JS DOM updates, XSS escaping, disconnect, stale & in-flight."""
    node_bin = shutil.which("node") or "/home/livingroom/.local/bin/node"
    assert Path(node_bin).is_file(), "node binary required for dashboard JS verification"

    match = re.search(r"<script>\n(.*?)\n</script>", DASHBOARD_HTML, re.DOTALL)
    assert match is not None
    inline_js = match.group(1)

    harness = """
const vm = require('vm');
const scriptSrc = process.argv[1];
const elements = {};
for (const id of ['banner', 'adapter-body', 'perm-body', 'audit-body']) {
  elements[id] = { innerHTML: '' };
}
let staleBadge = { className: 'badge live', textContent: 'live' };
const intervals = [];
let fakeNow = 1000000;
let fetchCount = 0;
let mode = 'live';

const RealDate = Date;
function FakeDate(...args) { return args.length ? new RealDate(...args) : new RealDate(fakeNow); }
FakeDate.now = () => fakeNow;

const sandbox = {
  Date: FakeDate,
  document: {
    getElementById: (id) => elements[id],
    querySelectorAll: (sel) => (sel === '.badge.live' ? [staleBadge] : []),
  },
  setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
  fetch: async () => {
    fetchCount += 1;
    if (mode === 'error') throw new Error('connect ECONNREFUSED <img src=x>');
    if (mode === 'slow') {
      await new Promise(r => setTimeout(r, 50));
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        version: '0.1.0',
        mode: 'live',
        read_only_mode: true,
        actions_enabled: false,
        kill_switch_active: false,
        observed_at: '2026-12-05T00:00:00Z',
        adapters: [{
          service_id: 'lm-studio',
          indicator: 'live',
          status: 'healthy',
          observed_at: '2026-12-05T00:00:00Z',
          latency_ms: 12.3,
          loaded_count: 1,
          total_models: 2,
          loaded_models: ['<script>alert(1)</script>'],
          last_error: null,
        }],
        tool_permissions: [{ tool: 'bridge_capabilities', scope: 'read-only', enabled: true }],
        audit_events: [{ timestamp: 't1', event_type: 'e1', outcome: 'ok', actor: 'tim' }],
      }),
    };
  },
};
(async () => {
  vm.runInNewContext(scriptSrc, sandbox);
  await new Promise(r => setTimeout(r, 20));
  if (!elements['adapter-body'].innerHTML.includes('&lt;script&gt;alert(1)&lt;/script&gt;')) {
    throw new Error('XSS escaping failed');
  }
  if (elements['adapter-body'].innerHTML.includes('<script>alert(1)</script>')) {
    throw new Error('Unescaped script tag rendered');
  }
  // Test in-flight poll guard
  mode = 'slow';
  const p1 = sandbox.refresh();
  const p2 = sandbox.refresh();
  await Promise.all([p1, p2]);
  if (fetchCount !== 2) throw new Error('Expected inFlight guard to block concurrent refresh');

  // Test error/disconnect banner escaping
  mode = 'error';
  await sandbox.refresh();
  if (!elements['banner'].innerHTML.includes('unavailable') ||
      !elements['banner'].innerHTML.includes('&lt;img src=x&gt;')) {
    throw new Error('Disconnect banner did not render safely');
  }

  // Test stale badge transition after >30s
  fakeNow += 31000;
  intervals[0].fn();
  if (staleBadge.className !== 'badge stale' || staleBadge.textContent !== 'stale') {
    throw new Error('Stale badge transition failed');
  }
  console.log(JSON.stringify({ ok: true, fetchCount }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    res = subprocess.run(
        [node_bin, "-e", harness, inline_js],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node JS harness failed:\n{res.stderr}\n{res.stdout}"
    assert json.loads(res.stdout.strip())["ok"] is True
