"""Unit tests for server-side policy validation and redacted audit logging."""

from __future__ import annotations

import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from bridge.adapters.registry import AdapterRegistry
from bridge.audit import AuditLogger
from bridge.policy import (
    BridgeConfig,
    PolicyViolationError,
    bounded_http_get_json,
    validate_loopback_url,
    validate_service_id,
)


def test_validate_service_id_accepts_allowlist_format() -> None:
    assert validate_service_id("lm-studio") == "lm-studio"
    assert validate_service_id("road_dog_1") == "road_dog_1"


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        123,
        "http://127.0.0.1:1234",
        "../etc/passwd",
        "lm-studio;rm -rf",
        "lm studio",
        "a" * 65,
        "-starts-with-dash",
    ],
)
def test_validate_service_id_rejects_unsafe_inputs(bad_id: object) -> None:
    with pytest.raises(PolicyViolationError):
        validate_service_id(bad_id)


@pytest.mark.parametrize(
    "good_url,expected",
    [
        ("http://127.0.0.1:1234/", "http://127.0.0.1:1234"),
        ("http://localhost:1234", "http://localhost:1234"),
        ("http://[::1]:1234", "http://[::1]:1234"),
    ],
)
def test_validate_loopback_url_accepts_loopback(good_url: str, expected: str) -> None:
    assert validate_loopback_url(good_url) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "ftp://127.0.0.1:1234",
        "http://192.168.1.50:1234",
        "http://example.com:1234",
        "http://0.0.0.0:1234",
        "http://user:pass@127.0.0.1:1234",
        "http://127.0.0.1:1234?token=abc",
    ],
)
def test_validate_loopback_url_rejects_non_loopback_or_unsafe(bad_url: str) -> None:
    with pytest.raises(PolicyViolationError):
        validate_loopback_url(bad_url)


def test_bridge_config_validation() -> None:
    with pytest.raises(PolicyViolationError):
        BridgeConfig(mode="auto")
    with pytest.raises(PolicyViolationError):
        BridgeConfig(timeout_seconds=0.01)
    with pytest.raises(PolicyViolationError):
        BridgeConfig(max_bytes=10)


def test_audit_redacts_secrets_and_logs_only_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bridge.audit import redact_text, redact_value

    logger = AuditLogger(maxlen=10)
    secret_tok = "sk-" + "A1b2C3d4E5f6G7h8I9j0"
    entry = logger.record(
        "test.event",
        outcome="ok",
        details={
            "authorization": f"Bearer {secret_tok}",
            "nested": {"api_key": "supersecretvalue", "note": f"token={secret_tok}"},
        },
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert secret_tok not in captured.err
    assert "supersecretvalue" not in captured.err
    assert entry["details"]["authorization"] == "[REDACTED]"
    assert entry["details"]["nested"]["api_key"] == "[REDACTED]"
    assert secret_tok not in redact_text(f"Bearer {secret_tok}")
    assert redact_value({"password": "123"})["password"] == "[REDACTED]"  # noqa: S105


def test_server_handles_invalid_env_config_without_unhandled_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for F-002: invalid env vars return structured policy errors."""
    from bridge.server import bridge_capabilities

    monkeypatch.setenv("BRIDGE_MODE", "bogus")
    res = bridge_capabilities()
    assert res["status"] == "invalid_config"
    assert "Invalid bridge mode" in res["error"]


@pytest.mark.asyncio
async def test_bounded_http_ignores_env_http_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression test for AUD-F03: HTTP_PROXY cannot hijack loopback requests."""

    class ProxyHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            body = b'{"data":[{"id":"proxy-hijacked"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), ProxyHandler)
    proxy_port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        dead_port = int(s.getsockname()[1])

    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
    try:
        res = await bounded_http_get_json(
            f"http://127.0.0.1:{dead_port}/v1/models", timeout_seconds=0.5
        )
        assert res.status == "unreachable"
        assert res.payload is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_base_url_rejects_path_prefix_and_default_db_outside_site_packages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression test for AUD-F09: base URLs reject paths and non-editable uses XDG data."""
    with pytest.raises(PolicyViolationError, match="path prefix"):
        validate_loopback_url("http://127.0.0.1:1234/arbitrary/path", allow_path=False)
    with pytest.raises(PolicyViolationError, match="\\.\\."):
        validate_loopback_url("http://127.0.0.1:1234/../etc", allow_path=True)

    xdg_dir = tmp_path / "xdg-audit-test"
    monkeypatch.delenv("BRIDGE_MEMORY_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))
    monkeypatch.setattr("bridge.policy.Path.is_file", lambda _self: False)
    cfg = BridgeConfig.from_env()
    assert cfg.memory_db_path == xdg_dir / "tim-mcp-bridge" / "memory.db"


@pytest.mark.asyncio
async def test_tool_errors_are_redacted_audited_and_schema_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression test for AUD-F08: error strings redacted and lm_studio_models schema complete."""
    from bridge.server import bridge_capabilities, lm_studio_models, memory_propose

    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setenv("BRIDGE_AUDIT_LOG", str(audit_file))
    monkeypatch.setenv("BRIDGE_MEMORY_DB", str(tmp_path / "mem.db"))
    monkeypatch.setenv("BRIDGE_MODE", "Bearer sk-SecretTokenValue1234567890")

    caps = bridge_capabilities()
    assert caps["status"] == "invalid_config"
    assert "SecretTokenValue1234567890" not in caps["error"]

    models_err = await lm_studio_models()
    assert models_err["status"] == "rejected"
    assert models_err["loaded_models"] == []
    assert models_err["available_models"] == []
    assert models_err["truncated"] is False
    assert "SecretTokenValue1234567890" not in models_err["error"]

    monkeypatch.setenv("BRIDGE_MODE", "simulated")
    rejected_mem = memory_propose(
        namespace="Bad Namespace!", operation="create", key="k", value="v"
    )
    assert rejected_mem["status"] == "rejected"
    assert audit_file.is_file()
    log_text = audit_file.read_text(encoding="utf-8")
    assert "mcp.lm_studio_models" in log_text
    assert "mcp.memory_propose" in log_text
    assert "SecretTokenValue1234567890" not in log_text


@pytest.mark.asyncio
async def test_bridge_starts_cleanly_with_zero_registered_adapters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression test for AUD-F11: bridge & dashboard work with zero adapters."""
    from bridge import server
    from bridge.dashboard import collect_dashboard_status

    monkeypatch.setenv("BRIDGE_MODE", "simulated")
    monkeypatch.setenv("BRIDGE_MEMORY_DB", str(tmp_path / "mem.db"))
    empty_registry = AdapterRegistry()
    monkeypatch.setattr(server, "_REGISTRY", empty_registry)

    caps = server.bridge_capabilities()
    assert caps["allowlisted_services"] == []
    assert caps["adapters"] == []
    assert "lm_studio_models" not in caps["supported_tools"]

    svc_res = await server.service_status("lm-studio")
    assert svc_res["status"] == "rejected"

    mod_res = await server.lm_studio_models()
    assert mod_res["status"] == "rejected"

    dash = await collect_dashboard_status(
        BridgeConfig(mode="simulated"), registry=empty_registry
    )
    assert dash["adapters"] == []
    assert all(p["tool"] != "lm_studio_models" for p in dash["tool_permissions"])


def test_audit_logger_survives_stderr_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression test for AUD-F14: stderr OSError must not crash AuditLogger.record()."""
    logger = AuditLogger(maxlen=5)

    def _broken_write(_msg: str) -> int:
        raise OSError(122, "Disk quota exceeded")

    monkeypatch.setattr(sys.stderr, "write", _broken_write)
    entry = logger.record("test.stderr_fail", outcome="ok", details={"k": "v"})
    assert entry["event_type"] == "test.stderr_fail"
    assert len(logger.recent_events()) == 1
