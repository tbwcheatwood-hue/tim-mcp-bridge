"""Unit tests for server-side policy validation and redacted audit logging."""

from __future__ import annotations

import pytest

from bridge.audit import AuditLogger, redact_text, redact_value
from bridge.policy import (
    BridgeConfig,
    PolicyViolationError,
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
