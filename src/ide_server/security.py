"""Server-side path scoping and secret redaction.

Every filesystem request goes through :func:`resolve_repo_path`. Symlinks are
resolved with ``realpath`` so a link inside the repo that points outside cannot
be used to read or write host files.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from pathlib import Path, PurePosixPath
from typing import Any

PROTECTED_DIRS = frozenset({".git", ".secrets"})
PROTECTED_FILE_NAMES = frozenset({".env", "bridge_oauth.json", "bridge-http.env"})
ENV_TEMPLATE_SUFFIXES = frozenset({"example", "sample", "template"})
PATH_TRAVERSAL_RE = re.compile(r"(^|[\\/])\.\.([\\/]|$)")


class PathPolicyError(ValueError):
    """Raised when a path violates repository scoping rules."""

    def __init__(self, message: str, code: str = "PATH_DENIED") -> None:
        super().__init__(message)
        self.code = code


SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|apikey|authorization|bearer|token|secret|password|passwd|"
    r"credential|session[_-]?cookie|x-goog-api-key|x-gemini-api-key|"
    r"prompt|content|value|replacement|text|diff|patch|query|sql|cmd|command|"
    r"stdout|stderr|python_script|script|new_body|raw_text|expression|"
    r"observations|payload|snippet)",
    re.IGNORECASE,
)
SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_GOOGLE_API_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)([?&](?:key|api_key|apikey|token|access_token)=)[^&\s]+"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)\b(x-goog-api-key|x-gemini-api-key|x-lm-api-key)\s*[:=]\s*\S+"),
        r"\1: [REDACTED]",
    ),
)


def redact_text(text: str) -> str:
    """Redact common credential shapes from arbitrary text."""
    redacted = text
    for pattern, replacement in SECRET_VALUE_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_value(value: Any, *, key_hint: str | None = None) -> Any:
    """Recursively redact sensitive keys and secret-like string values."""
    if key_hint and SECRET_KEY_RE.search(key_hint):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): redact_value(v, key_hint=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def is_protected(parts: tuple[str, ...] | list[str]) -> bool:
    """Return True for .git trees and .env files (templates stay editable)."""
    lowered = [str(part).lower() for part in parts]
    if any(part in PROTECTED_DIRS for part in lowered):
        return True
    if not lowered:
        return False
    name = lowered[-1]
    if name in PROTECTED_FILE_NAMES:
        return True
    if name.startswith(".env."):
        suffix = name.rsplit(".", 1)[-1]
        return suffix not in ENV_TEMPLATE_SUFFIXES
    return False


def resolve_repo_path(root: Path, raw: str) -> Path:
    """Resolve ``raw`` to a real path strictly inside ``root``.

    Rejects absolute paths, drive letters, NUL bytes, ``..`` segments, protected
    files and any path whose real (symlink-resolved) location escapes the root.
    """
    if not isinstance(raw, str):
        raise PathPolicyError("path must be a string", "PATH_INVALID")
    candidate_text = raw.strip()
    if not candidate_text:
        raise PathPolicyError("path must not be empty", "PATH_EMPTY")
    if "\x00" in candidate_text:
        raise PathPolicyError("path must not contain NUL bytes", "PATH_INVALID")
    if "\\" in candidate_text:
        candidate_text = candidate_text.replace("\\", "/")

    if candidate_text.startswith("/") or re.match(r"^[A-Za-z]:", candidate_text):
        raise PathPolicyError("absolute paths are not allowed", "PATH_ABSOLUTE")
    if PATH_TRAVERSAL_RE.search(candidate_text):
        raise PathPolicyError("path traversal ('..') is not allowed", "PATH_TRAVERSAL")

    pure = PurePosixPath(candidate_text)
    parts = tuple(part for part in pure.parts if part not in {"", "."})
    if not parts:
        raise PathPolicyError("path must name a file or directory", "PATH_EMPTY")
    if is_protected(parts):
        raise PathPolicyError(
            "access to .git or .env files is blocked by server policy", "PATH_PROTECTED"
        )

    root_real = Path(os.path.realpath(root))
    target = root_real.joinpath(*parts)
    resolved = Path(os.path.realpath(target))
    if not resolved.is_relative_to(root_real):
        raise PathPolicyError(
            "resolved path escapes the repository root (symlink denied)", "PATH_OUTSIDE_ROOT"
        )
    return resolved


def is_allowed_local_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow loopback, RFC1918 private ranges and Tailscale CGNAT only."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if (
        address.is_unspecified
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
    ):
        return False
    if address.is_loopback:
        return True
    if isinstance(address, ipaddress.IPv4Address):
        networks = (
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
            ipaddress.ip_network("100.64.0.0/10"),
        )
        return any(address in network for network in networks)
    return address in ipaddress.ip_network("fc00::/7")


def ssrf_host_allowed(host: str) -> bool:
    """Return True only when ``host`` resolves exclusively to allowed local ranges."""
    text = (host or "").strip().strip("[]").lower()
    if not text:
        return False
    try:
        return is_allowed_local_ip(ipaddress.ip_address(text))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(text, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            resolved.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except ValueError:
            continue
    return bool(resolved) and all(is_allowed_local_ip(item) for item in resolved)


def loopback_hostname(host_header: str) -> str | None:
    """Extract the hostname from a Host header, tolerating IPv6 brackets."""
    if not host_header:
        return None
    value = host_header.strip()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end].lower() if end > 0 else None
    return value.rsplit(":", 1)[0].lower() if ":" in value else value.lower()
