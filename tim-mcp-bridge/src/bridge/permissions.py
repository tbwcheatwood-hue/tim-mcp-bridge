"""Permission policy helpers for coding mode and isolated child processes.

The bridge keeps read-only mode as the default. Coding mode is opt-in through
``BRIDGE_READ_ONLY=false`` and requires explicit write scope
(``BRIDGE_WRITE_ALLOW``) plus named build operations
(``BRIDGE_ALLOWED_OPERATIONS`` / legacy alias ``BRIDGE_ALLOW_OPERATIONS``).
Tools, client descriptions and imported tool results cannot grant themselves
extra permissions.

This module is standard-library only and avoids importing :mod:`bridge.workspace`
at import time so both modules can depend on it without a cycle.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from .contracts import Operation

SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")

_SECRET_MARKERS = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "COOKIE",
    "AUTH",
    "SESSION",
)


def _bridge_error(message: str, code: str) -> Exception:
    from .workspace import BridgeError

    return BridgeError(message, code)


def valid_operations() -> list[str]:
    """Return the canonical typed build operation names."""
    return [operation.value for operation in Operation]


def is_secret_env_key(key: str) -> bool:
    """True when an environment variable name looks secret-bearing."""
    lowered = str(key).upper()
    if lowered.startswith("BRIDGE_") and lowered not in {
        "BRIDGE_MODE",
        "BRIDGE_READ_ONLY",
        "BRIDGE_KILL_SWITCH",
        "BRIDGE_WORKSPACE",
        "BRIDGE_WRITE_ALLOW",
        "BRIDGE_ALLOWED_OPERATIONS",
        "BRIDGE_ALLOW_OPERATIONS",
    }:
        return True
    return any(marker in lowered for marker in _SECRET_MARKERS)


def allowed_operations(
    env: Mapping[str, str] | None = None,
    ws: Any | None = None,
) -> list[str]:
    """Return the explicit named build operations allowed by policy.

    ``BRIDGE_ALLOWED_OPERATIONS`` is canonical; ``BRIDGE_ALLOW_OPERATIONS`` is
    accepted as an alias. Invalid names are ignored and reported only through
    the effective list (unknown operations are refused at execution time).
    """
    if ws is not None and hasattr(ws, "allowed_operations"):
        raw_values = list(getattr(ws, "allowed_operations") or [])
    else:
        source = os.environ if env is None else env
        raw = str(
            source.get("BRIDGE_ALLOWED_OPERATIONS")
            or source.get("BRIDGE_ALLOW_OPERATIONS")
            or ""
        )
        raw_values = [part.strip().lower() for part in raw.split(",") if part.strip()]
    valid = set(valid_operations())
    result: list[str] = []
    for item in raw_values:
        name = str(item).strip().lower()
        if name in valid and name not in result:
            result.append(name)
    return result


def require_operation(
    ws: Any,
    operation: str,
    *,
    approve: bool,
    tool: str = "build_run",
) -> str:
    """Enforce coding-mode write scope, named operation allowlist and approval."""
    name = str(operation).strip().lower()
    if name not in set(valid_operations()):
        ws._audit(tool, "DENY", {"code": "INVALID_OPERATION", "operation": name})
        raise _bridge_error(
            f"unknown operation {name!r}; expected one of: "
            + ", ".join(valid_operations()),
            "INVALID_OPERATION",
        )
    ws._require_live(tool, write=True)
    allowed = allowed_operations(ws=ws)
    if not allowed:
        ws._audit(tool, "DENY", {"code": "OPERATION_NOT_ALLOWED", "operation": name})
        raise _bridge_error(
            f"{tool} operation {name!r} is not allowed; set "
            "BRIDGE_ALLOWED_OPERATIONS to the named operations this workspace permits",
            "OPERATION_NOT_ALLOWED",
        )
    if name not in allowed:
        ws._audit(
            tool,
            "DENY",
            {"code": "OPERATION_NOT_ALLOWED", "operation": name, "allowed": allowed},
        )
        raise _bridge_error(
            f"{tool} operation {name!r} is not allowed; allowed operations: "
            + ", ".join(allowed),
            "OPERATION_NOT_ALLOWED",
        )
    if not getattr(ws, "write_allow", ()):
        ws._audit(tool, "DENY", {"code": "WRITE_SCOPE", "operation": name})
        raise _bridge_error(
            "coding mode requires an explicit BRIDGE_WRITE_ALLOW write scope",
            "WRITE_SCOPE",
        )
    ws._require_approval(tool, approve, name)
    return name


def safe_child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a minimal environment without host secrets or host HOME."""
    source = os.environ if base is None else base
    env = {key: str(source[key]) for key in SAFE_ENV_KEYS if key in source}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


def policy_summary(ws: Any) -> dict[str, Any]:
    """Secret-free summary of coding-mode and sandbox policy for responses."""
    from .sandbox import sandbox_status

    allowed = allowed_operations(ws=ws)
    return {
        "coding_mode": not bool(getattr(ws, "read_only", True)),
        "read_only": bool(getattr(ws, "read_only", True)),
        "write_allow": list(getattr(ws, "write_allow", ())),
        "allowed_operations": list(allowed),
        "workspace_root": str(getattr(ws, "root", "")),
        "sandbox": sandbox_status(),
    }


__all__ = [
    "SAFE_ENV_KEYS",
    "allowed_operations",
    "is_secret_env_key",
    "policy_summary",
    "require_operation",
    "safe_child_env",
    "valid_operations",
]
