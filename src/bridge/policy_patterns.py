"""Shared secret-detection patterns used by audit redaction and memory gate."""

from __future__ import annotations

import re

SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|authorization|bearer|cookie|credential|private[_-]?key|hmac)",
    re.IGNORECASE,
)

SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\bBasic[ \t]+[A-Za-z0-9+/=]{8,}"), "Basic [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|passwd)[ \t]*[:=][ \t]*['\"]?[^\s'\",;]{4,}"
        ),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
)


def contains_secret_like_material(text: str) -> bool:
    """Return True if text appears to contain raw credentials or private keys."""
    for pattern, _ in SECRET_VALUE_PATTERNS:
        if pattern.search(text):
            return True
    return False
