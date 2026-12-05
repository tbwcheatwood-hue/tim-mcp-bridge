"""Redacted structured audit logging to stderr and bounded ring buffer."""

from __future__ import annotations

import json
import sys
import threading
from collections import deque
from datetime import UTC, datetime
from typing import Any

from bridge.policy_patterns import SECRET_KEY_RE, SECRET_VALUE_PATTERNS

MAX_AUDIT_EVENTS = 200


def redact_text(text: str) -> str:
    """Redact common secret/token substrings from text."""
    redacted = text
    for pattern, replacement in SECRET_VALUE_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_value(value: Any, *, key_hint: str | None = None) -> Any:
    """Recursively redact sensitive keys and secret-like values."""
    if key_hint and SECRET_KEY_RE.search(key_hint):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): redact_value(v, key_hint=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


class AuditLogger:
    """Thread-safe redacted audit logger writing JSON lines to stderr only."""

    def __init__(self, maxlen: int = MAX_AUDIT_EVENTS) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)

    def record(
        self,
        event_type: str,
        *,
        outcome: str,
        actor: str = "system",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an audit event, redact sensitive fields, and write to stderr."""
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "event_type": redact_text(event_type),
            "outcome": redact_text(outcome),
            "actor": redact_text(actor),
            "details": redact_value(details or {}),
        }
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._events.append(entry)
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        return entry

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return newest-first redacted audit events up to limit."""
        bounded = max(1, min(limit, MAX_AUDIT_EVENTS))
        with self._lock:
            items = list(self._events)
        return list(reversed(items[-bounded:]))

    def clear(self) -> None:
        """Clear in-memory ring buffer (intended for isolated tests)."""
        with self._lock:
            self._events.clear()


_DEFAULT_LOGGER = AuditLogger()


def get_audit_logger() -> AuditLogger:
    """Return the process-wide redacted audit logger."""
    return _DEFAULT_LOGGER
