"""Redacted structured audit logging to stderr, optional shared JSONL, and ring buffer."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bridge.policy_patterns import SECRET_KEY_RE, SECRET_VALUE_PATTERNS

MAX_AUDIT_EVENTS = 200
MAX_AUDIT_LOG_BYTES = 2 * 1024 * 1024  # 2 MiB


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
    """Thread-safe redacted audit logger writing JSON lines to stderr and optional shared log."""

    def __init__(
        self,
        maxlen: int = MAX_AUDIT_EVENTS,
        *,
        log_path: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._log_path: Path | None = Path(log_path) if log_path is not None else None

    def set_log_path(self, log_path: Path | None) -> None:
        """Set or clear the shared redacted JSONL file path."""
        with self._lock:
            self._log_path = Path(log_path) if log_path is not None else None

    def _append_log_file(self, line: str) -> None:
        if self._log_path is None:
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            if self._log_path.is_file() and self._log_path.stat().st_size > MAX_AUDIT_LOG_BYTES:
                tail = self._log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                kept = tail[-MAX_AUDIT_EVENTS:]
                self._log_path.write_text(
                    ("\n".join(kept) + "\n") if kept else "",
                    encoding="utf-8",
                )
            created = not self._log_path.exists()
            with self._log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if created:
                os.chmod(self._log_path, 0o600)
        except OSError:
            pass

    def record(
        self,
        event_type: str,
        *,
        outcome: str,
        actor: str = "system",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an audit event, redact sensitive fields, and write to stderr/shared log."""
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
            try:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            except OSError:
                pass
            self._append_log_file(line)
        return entry

    def recent_events(
        self, limit: int = 50, *, log_path: Path | None = None
    ) -> list[dict[str, Any]]:
        """Return newest-first redacted audit events up to limit."""
        bounded = max(1, min(limit, MAX_AUDIT_EVENTS))
        with self._lock:
            target_path = Path(log_path) if log_path is not None else self._log_path
            fallback = list(self._events)

        if target_path is not None and target_path.is_file():
            try:
                lines = target_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                parsed: list[dict[str, Any]] = []
                for raw in lines[-bounded * 2 :]:
                    if not raw.strip():
                        continue
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            parsed.append(obj)
                    except json.JSONDecodeError:
                        continue
                if parsed:
                    return list(reversed(parsed[-bounded:]))
            except OSError:
                pass

        return list(reversed(fallback[-bounded:]))

    def clear(self) -> None:
        """Clear in-memory ring buffer (intended for isolated tests)."""
        with self._lock:
            self._events.clear()


_DEFAULT_LOGGER = AuditLogger()


def get_audit_logger() -> AuditLogger:
    """Return the process-wide redacted audit logger."""
    return _DEFAULT_LOGGER
