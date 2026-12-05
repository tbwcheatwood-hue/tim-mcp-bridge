"""Local loopback-only read-only observability dashboard for tim-mcp-bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from bridge.adapters.registry import AdapterRegistry, create_default_registry
from bridge.audit import get_audit_logger
from bridge.policy import LOOPBACK_HOSTS, BridgeConfig, PolicyViolationError, utc_now_iso
from bridge.version import get_version

STALE_AFTER_SECONDS = 30.0
_CSP_HEADER = (
    "default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; connect-src 'self'"
)


def build_tool_permissions(
    config: BridgeConfig, registry: AdapterRegistry
) -> list[dict[str, Any]]:
    """Compute effective server-side tool permission entries from config & registry."""
    perms: list[dict[str, Any]] = [
        {"tool": "bridge_capabilities", "scope": "read-only", "enabled": True},
        {"tool": "service_status", "scope": "read-only:allowlist", "enabled": True},
    ]
    if registry.has("lm-studio"):
        perms.append({"tool": "lm_studio_models", "scope": "read-only:lm-studio", "enabled": True})
    perms.extend(
        [
            {"tool": "memory_search", "scope": "read-only:namespace", "enabled": True},
            {"tool": "memory_get", "scope": "read-only:namespace", "enabled": True},
            {
                "tool": "memory_propose",
                "scope": "queue-only:approval-required",
                "enabled": True,
            },
            {
                "tool": "controlled_actions",
                "scope": "disabled-by-default"
                if not config.actions_enabled
                else ("halted-kill-switch" if config.kill_switch else "preview-and-approval"),
                "enabled": bool(
                    config.actions_enabled
                    and not config.read_only_mode
                    and not config.kill_switch
                ),
            },
        ]
    )
    return perms


def is_valid_loopback_host_header(host_header: str | None) -> bool:
    """Validate HTTP Host header against loopback hosts to mitigate DNS rebinding."""
    if host_header is None:
        return True
    candidate = host_header.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    try:
        parsed = urlsplit(f"http://{candidate}")
    except ValueError:
        return False
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    return host in LOOPBACK_HOSTS


def classify_indicator(
    *,
    status: str,
    simulated: bool,
    observed_at: str,
    now: datetime | None = None,
    stale_after_seconds: float = STALE_AFTER_SECONDS,
) -> str:
    """Classify adapter state into live, simulated, stale, or unavailable."""
    if simulated:
        return "simulated"
    if status != "healthy":
        return "unavailable"
    ref_now = now or datetime.now(UTC)
    obs_dt = datetime.fromisoformat(observed_at)
    age = (ref_now - obs_dt).total_seconds()
    if age > stale_after_seconds:
        return "stale"
    return "live"


async def _collect_adapter_status(
    service_id: str, config: BridgeConfig, registry: AdapterRegistry
) -> dict[str, Any]:
    entry = registry.get(service_id)
    if entry is None:
        raise PolicyViolationError(f"Adapter {service_id!r} is not registered")
    adapter = entry.factory(config)
    if hasattr(adapter, "get_model_inventory"):
        health, inventory = await asyncio.gather(
            adapter.check_health(),
            adapter.get_model_inventory(),
        )
    else:
        health = await adapter.check_health()
        inventory = {}

    indicator = classify_indicator(
        status=health["status"],
        simulated=bool(health["simulated"]),
        observed_at=health["observed_at"],
    )
    loaded_names = [m["id"] for m in inventory.get("loaded_models", [])]
    return {
        "service_id": service_id,
        "owner": entry.metadata.get("owner", "unknown"),
        "permission_scope": entry.metadata.get("permission_scope", "read-only"),
        "indicator": indicator,
        "status": health["status"],
        "source": health["source"],
        "observed_at": health["observed_at"],
        "latency_ms": health["latency_ms"],
        "last_error": health["error"] or inventory.get("error"),
        "loaded_models": loaded_names,
        "loaded_count": inventory.get("loaded_count", 0),
        "total_models": inventory.get("total_count", 0),
    }


async def collect_dashboard_status(
    config: BridgeConfig, *, registry: AdapterRegistry | None = None
) -> dict[str, Any]:
    """Gather read-only status across bridge, adapters, permissions, and shared audit log."""
    active_registry = registry if registry is not None else create_default_registry()
    adapters = await asyncio.gather(
        *[
            _collect_adapter_status(sid, config, active_registry)
            for sid in active_registry.service_ids()
        ]
    )
    return {
        "version": get_version(),
        "mode": config.mode,
        "read_only_mode": config.read_only_mode,
        "actions_enabled": config.actions_enabled,
        "kill_switch_active": config.kill_switch,
        "observed_at": utc_now_iso(),
        "adapters": list(adapters),
        "tool_permissions": build_tool_permissions(config, active_registry),
        "audit_events": get_audit_logger().recent_events(
            limit=30, log_path=config.audit_log_path
        ),
    }


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Tim AI Lab — MCP Bridge Dashboard (Read-Only)</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 2rem; background: #0f172a; color: #e2e8f0; }
    h1, h2 { color: #f8fafc; }
    .card { background: #1e293b; border-radius: 8px; padding: 1rem 1.25rem; margin-bottom: 1rem; }
    .badge {
      display: inline-block; padding: 0.2rem 0.6rem; border-radius: 999px;
      font-weight: 600; font-size: 0.85rem;
    }
    .live { background: #14532d; color: #86efac; }
    .simulated { background: #1e3a8a; color: #93c5fd; }
    .stale { background: #78350f; color: #fde68a; }
    .unavailable { background: #7f1d1d; color: #fca5a5; }
    table { width: 100%; border-collapse: collapse; margin-top: 0.5rem; }
    th, td {
      text-align: left; padding: 0.45rem;
      border-bottom: 1px solid #334155; font-size: 0.9rem;
    }
    code { color: #38bdf8; }
  </style>
</head>
<body>
  <h1>Tim AI Lab — MCP Bridge Dashboard</h1>
  <div id="banner" class="card">Loading bridge status...</div>
  <div id="adapters" class="card"><h2>Adapters</h2><div id="adapter-body"></div></div>
  <div id="perms" class="card"><h2>Tool Permissions</h2><div id="perm-body"></div></div>
  <div id="audit" class="card">
    <h2>Recent Redacted Audit Events</h2>
    <div id="audit-body"></div>
  </div>
<script>
let lastObservedMs = 0;
let inFlight = false;
const ESC_MAP = {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ESC_MAP[c]);
}
async function refresh() {
  if (inFlight) return;
  inFlight = true;
  const banner = document.getElementById('banner');
  try {
    const res = await fetch('/api/status', { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    lastObservedMs = Date.now();
    banner.innerHTML = `<strong>Version:</strong> <code>${esc(data.version)}</code> |
      <strong>Mode:</strong> <code>${esc(data.mode)}</code> |
      <strong>Read-Only:</strong> <code>${esc(data.read_only_mode)}</code> |
      <strong>Actions Enabled:</strong> <code>${esc(data.actions_enabled)}</code> |
      <strong>Kill Switch:</strong> <code>${esc(data.kill_switch_active)}</code> |
      <strong>Observed:</strong> <code>${esc(data.observed_at)}</code>`;
    const rows = data.adapters.map(a => {
      const models = (a.loaded_models || []).join(', ') || 'none';
      return `<tr>
        <td><code>${esc(a.service_id)}</code></td>
        <td><span class="badge ${esc(a.indicator)}">${esc(a.indicator)}</span></td>
        <td>${esc(a.status)}</td>
        <td><code>${esc(a.observed_at || 'n/a')}</code></td>
        <td>${esc(a.latency_ms)} ms</td>
        <td>${esc(a.loaded_count)} / ${esc(a.total_models)} (${esc(models)})</td>
        <td>${esc(a.last_error || 'none')}</td>
      </tr>`;
    }).join('');
    document.getElementById('adapter-body').innerHTML =
      '<table><thead><tr><th>Service</th><th>Indicator</th><th>Status</th>' +
      '<th>Observed At</th><th>Latency</th><th>Loaded Models</th><th>Last Error</th></tr></thead>' +
      `<tbody>${rows}</tbody></table>`;
    const perms = data.tool_permissions.map(
      p => `<tr><td><code>${esc(p.tool)}</code></td>` +
        `<td>${esc(p.scope)}</td><td>${esc(p.enabled)}</td></tr>`
    ).join('');
    document.getElementById('perm-body').innerHTML =
      '<table><thead><tr><th>Tool</th><th>Scope</th><th>Enabled</th></tr></thead>' +
      `<tbody>${perms}</tbody></table>`;
    const events = data.audit_events.map(
      e => `<tr><td>${esc(e.timestamp)}</td>` +
        `<td><code>${esc(e.event_type)}</code></td>` +
        `<td>${esc(e.outcome)}</td><td>${esc(e.actor)}</td></tr>`
    ).join('');
    document.getElementById('audit-body').innerHTML =
      '<table><thead><tr><th>Time</th><th>Event</th><th>Outcome</th>' +
      `<th>Actor</th></tr></thead><tbody>${events}</tbody></table>`;
  } catch (err) {
    banner.innerHTML =
      '<span class="badge unavailable">disconnected</span> ' +
      `Reconnecting... (${esc(err.message)})`;
  } finally {
    inFlight = false;
  }
}
setInterval(() => {
  if (lastObservedMs && (Date.now() - lastObservedMs) > 30000) {
    document.querySelectorAll('.badge.live').forEach(el => {
      el.className = 'badge stale';
      el.textContent = 'stale';
    });
  }
}, 5000);
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


def make_handler(
    config: BridgeConfig, *, registry: AdapterRegistry | None = None
) -> type[BaseHTTPRequestHandler]:
    """Create a read-only HTTP request handler bound to config."""

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Keep stdout clean; dashboard HTTP logs are suppressed/handled by AuditLogger.
            return

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            self.send_header("Cache-Control", "no-store")

        def do_GET(self) -> None:  # noqa: N802
            if not is_valid_loopback_host_header(self.headers.get("Host")):
                body = json.dumps({"error": "Forbidden Host header"}).encode("utf-8")
                self.send_response(HTTPStatus.FORBIDDEN)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self._send_security_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            path = self.path.split("?")[0]
            if path == "/":
                body = DASHBOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._send_security_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/status":
                try:
                    payload = asyncio.run(collect_dashboard_status(config, registry=registry))
                    status = HTTPStatus.OK
                except Exception as exc:
                    get_audit_logger().record(
                        "dashboard.status",
                        outcome="error",
                        details={"error": str(exc)},
                    )
                    payload = {
                        "error": "Internal status collection failure",
                        "version": get_version(),
                    }
                    status = HTTPStatus.INTERNAL_SERVER_ERROR
                body = json.dumps(payload, indent=2).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self._send_security_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    return DashboardHandler


class LoopbackHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with larger listen backlog for concurrent status polls."""

    request_queue_size = 32


class LoopbackHTTPServerV6(LoopbackHTTPServer):
    """IPv6 ThreadingHTTPServer for ::1 loopback binding."""

    address_family = socket.AF_INET6


def start_dashboard_server(
    config: BridgeConfig,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    registry: AdapterRegistry | None = None,
) -> ThreadingHTTPServer:
    """Bind the read-only dashboard strictly to a loopback host."""
    if host not in LOOPBACK_HOSTS:
        raise PolicyViolationError(f"Dashboard host must be loopback, got {host!r}")
    server_cls = LoopbackHTTPServerV6 if host == "::1" else LoopbackHTTPServer
    return server_cls((host, port), make_handler(config, registry=registry))


def main(argv: list[str] | None = None) -> int:
    """Run the local loopback read-only dashboard server."""
    parser = argparse.ArgumentParser(description="Tim AI Lab Read-Only Dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    cfg = BridgeConfig.from_env()
    get_audit_logger().set_log_path(cfg.audit_log_path)
    server = start_dashboard_server(cfg, host=args.host, port=args.port)
    get_audit_logger().record(
        "dashboard.start",
        outcome="listening",
        details={"host": args.host, "port": server.server_address[1]},
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
