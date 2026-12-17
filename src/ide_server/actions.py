"""One-time, argument-bound action approval tokens.

Tokens are stored only as SHA-256 digests. Every attempt — allow or deny — is
written to the redacted audit ledger. Denials mutate nothing except the audit
row (and, for a successful one-time execution, the ``used_at`` marker).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .audit import AuditLog
from .db import Database
from .errors import PolicyError, ValidationError

ALLOWED_ACTIONS: dict[str, str] = {
    "speak_approved_text": "Simulated speech preview; no audio device is opened.",
    "bounded_benchmark_smoke_job": "Simulated bounded smoke job; no job is submitted.",
}
MAX_CANONICAL_ARGS = 4096

# Single source of truth for modular bridge tool tiers. Write and exec tools are
# blocked while Read-Only Mode is on (or the Kill Switch is engaged).
def _default_tool_manifest_path() -> Path:
    override = os.environ.get("BRIDGE_TOOL_MANIFEST", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).with_name("tool_manifest.json")


TOOL_MANIFEST_PATH = _default_tool_manifest_path()
_TIER_NAMES = frozenset({"read", "write", "exec"})


def _load_tool_tiers(path: Path | None = None) -> dict[str, str]:
    manifest = path or TOOL_MANIFEST_PATH
    try:
        entries = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot load shared tool manifest {manifest}: {exc}") from exc
    if not isinstance(entries, list) or not entries:
        raise RuntimeError(f"shared tool manifest {manifest} must be a non-empty JSON list")
    tiers: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError(f"invalid shared tool manifest entry: {entry!r}")
        name = str(entry.get("name") or "")
        tier = str(entry.get("tier") or "")
        if not name or name in tiers:
            raise RuntimeError(f"duplicate or empty tool name in shared manifest: {name!r}")
        if tier not in _TIER_NAMES:
            raise RuntimeError(f"invalid tier for {name} in shared manifest: {tier!r}")
        tiers[name] = tier
    return tiers


TOOL_TIERS: dict[str, str] = _load_tool_tiers()
TOOL_PERMISSIONS: dict[str, str] = TOOL_TIERS
WRITE_TIERS = frozenset({"write", "exec"})
LEGACY_WRITE_TOOLS = frozenset(
    {"ide_write_file", "ide_run_task", "ide_start_server", "ide_stop_server"}
)
READ_ONLY_MODULAR_TOOLS = frozenset(
    name for name, tier in TOOL_TIERS.items() if tier == "read"
)
WRITE_MODULAR_TOOLS = frozenset(
    name for name, tier in TOOL_TIERS.items() if tier in WRITE_TIERS
)


def tool_tier(tool: str) -> str | None:
    """Return the permission tier for a modular tool (None for legacy tools)."""
    return TOOL_TIERS.get(tool)


def indirect_target_tool(tool: str, arguments: dict[str, Any] | None) -> str | None:
    """Return the nested target tool name for dispatcher/task-submit calls."""
    if tool not in {"call_discovered_tool", "task_submit"}:
        return None
    if not isinstance(arguments, dict):
        return None
    target = arguments.get("tool_name")
    if isinstance(target, str) and target.strip():
        return target.strip()
    return None


def authorize_tool_call(
    *,
    tool: str,
    read_only: bool,
    kill_switch: bool,
    arguments: dict[str, Any] | None = None,
) -> str:
    """Enforce the tool-tier gate before a bridge call is spawned.

    Returns the tool tier (``read`` for legacy read/write tools that enforce
    their own approval argument). Raises :class:`PolicyError` with 423 for a
    blocked write/exec call and for any call while the Kill Switch is engaged.
    Indirect calls through ``call_discovered_tool`` and ``task_submit`` are
    checked against the nested target tool's tier before spawning.
    """
    if kill_switch:
        raise PolicyError("Kill Switch is engaged; MCP calls are halted", "KILL_SWITCH", 423)
    tier = TOOL_TIERS.get(tool, "write" if tool in LEGACY_WRITE_TOOLS else "read")
    if tier in WRITE_TIERS and read_only:
        raise PolicyError(
            "Read-Only Mode is on; write and execute tools are blocked",
            "READ_ONLY",
            423,
        )
    target = indirect_target_tool(tool, arguments)
    if target is not None:
        target_tier = TOOL_TIERS.get(target)
        if target_tier in WRITE_TIERS and read_only:
            raise PolicyError(
                f"Read-Only Mode is on; {target_tier} tool {target!r} is blocked",
                "READ_ONLY",
                423,
            )
    return tier


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


def _canonical(action: str, arguments: dict[str, Any]) -> str:
    try:
        text = json.dumps(
            {"action": action, "arguments": arguments},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError("arguments must be JSON-serializable", "INVALID_ARGUMENTS") from exc
    if len(text) > MAX_CANONICAL_ARGS:
        raise ValidationError("arguments payload is too large", "ARGUMENTS_TOO_LARGE")
    return text


def arguments_hash(action: str, arguments: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(action, arguments).encode("utf-8")).hexdigest()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ActionGate:
    def __init__(self, db: Database, audit: AuditLog, ttl_seconds: int = 60) -> None:
        self.db = db
        self.audit = audit
        self.ttl_seconds = int(ttl_seconds)

    # -- validation ---------------------------------------------------------
    @staticmethod
    def _validate_action(action: Any) -> str:
        if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
            raise ValidationError(
                "action is not in the allowlist: " + ", ".join(sorted(ALLOWED_ACTIONS)),
                "ACTION_NOT_ALLOWED",
            )
        return action

    @staticmethod
    def _validate_arguments(arguments: Any) -> dict[str, Any]:
        if arguments is None:
            return {}
        if not isinstance(arguments, dict):
            raise ValidationError("arguments must be an object", "INVALID_ARGUMENTS")
        return arguments

    # -- minting ------------------------------------------------------------
    def mint(
        self, *, action: str, arguments: dict[str, Any] | None, read_only: bool, kill_switch: bool
    ) -> dict[str, Any]:
        clean_action = self._validate_action(action)
        clean_args = self._validate_arguments(arguments)
        digest = arguments_hash(clean_action, clean_args)
        token = secrets.token_urlsafe(24)
        now = time.time()
        expires = now + self.ttl_seconds
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO action_tokens (token_hash, action, args_hash, issued_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (token_hash(token), clean_action, digest, now, expires),
            )
        return {
            "token": token,
            "token_ref": token_hash(token)[:12],
            "action": clean_action,
            "arguments": clean_args,
            "args_hash": digest,
            "issued_at": _iso(now),
            "expires_at": _iso(expires),
            "expires_in_seconds": self.ttl_seconds,
            "one_time_use": True,
            "executable": not (read_only or kill_switch),
            "mode": "LIVE",
            "simulated": False,
        }

    # -- denial helper ------------------------------------------------------
    def _deny(
        self,
        *,
        status: int,
        code: str,
        message: str,
        action: str,
        token_digest: str | None,
        actor: str,
        extra: dict[str, Any] | None = None,
    ) -> PolicyError:
        details: dict[str, Any] = {
            "code": code,
            "action": action,
            "token_ref": (token_digest or "")[:12] or None,
            "side_effects": 0,
        }
        if extra:
            details.update(extra)
        self.audit.record(
            actor=actor,
            action=f"action_gate:{action}",
            verdict="DENY",
            details=details,
            mode="LIVE",
            origin="action_gate",
        )
        error = PolicyError(message, code, status)
        return error

    # -- execution ----------------------------------------------------------
    def execute(
        self,
        *,
        token: str,
        action: str,
        arguments: dict[str, Any] | None,
        read_only: bool,
        kill_switch: bool,
        actor: str = "operator",
    ) -> dict[str, Any]:
        clean_action = self._validate_action(action)
        clean_args = self._validate_arguments(arguments)
        digest = arguments_hash(clean_action, clean_args)
        if not isinstance(token, str) or not token.strip():
            raise self._deny(
                status=403,
                code="TOKEN_MISSING",
                message="an approval token is required",
                action=clean_action,
                token_digest=None,
                actor=actor,
            )
        digest_token = token_hash(token.strip())
        now = time.time()

        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_tokens WHERE token_hash = ?", (digest_token,)
            ).fetchone()

        if row is None:
            raise self._deny(
                status=403,
                code="TOKEN_NOT_FOUND",
                message="approval token is unknown or was never issued",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )
        if row["used_at"] is not None:
            raise self._deny(
                status=403,
                code="TOKEN_REPLAY",
                message="approval token has already been used (one-time only)",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )
        if now > float(row["expires_at"]):
            raise self._deny(
                status=403,
                code="TOKEN_EXPIRED",
                message="approval token expired before execution",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )
        if row["action"] != clean_action:
            raise self._deny(
                status=403,
                code="ACTION_MISMATCH",
                message="token is bound to a different action",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )
        if row["args_hash"] != digest:
            raise self._deny(
                status=403,
                code="ARGS_MISMATCH",
                message="argument hash does not match the approved arguments",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )
        if kill_switch:
            raise self._deny(
                status=423,
                code="KILL_SWITCH",
                message="Kill Switch is engaged; the action was not run",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )
        if read_only:
            raise self._deny(
                status=423,
                code="READ_ONLY",
                message="Read-Only Mode is on; the action was not run",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )

        # Atomic one-time consume; also re-checks expiry to close the race.
        with self.db.connect() as conn:
            cursor = conn.execute(
                "UPDATE action_tokens SET used_at = ?, used_by = ?"
                " WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
                (now, actor[:120], digest_token, now),
            )
            consumed = cursor.rowcount == 1

        if not consumed:
            raise self._deny(
                status=403,
                code="TOKEN_REPLAY",
                message="approval token was consumed concurrently or expired",
                action=clean_action,
                token_digest=digest_token,
                actor=actor,
            )

        effect = ALLOWED_ACTIONS[clean_action]
        self.audit.record(
            actor=actor,
            action=f"action_gate:{clean_action}",
            verdict="ALLOW",
            details={
                "code": "EXECUTED_SIMULATED",
                "action": clean_action,
                "token_ref": digest_token[:12],
                "one_time_use": True,
                "side_effects": 0,
                "effect": effect,
            },
            mode="LIVE",
            origin="action_gate",
            simulated=True,
        )
        return {
            "allowed": True,
            "executed": True,
            "simulated": True,
            "mode": "LIVE",
            "action": clean_action,
            "args_hash": digest,
            "token_ref": digest_token[:12],
            "side_effects": 0,
            "effect": effect,
            "observed_at": _iso(now),
        }

    def revoke(self, *, token: str, action: str, actor: str = "operator") -> dict[str, Any]:
        clean_action = self._validate_action(action)
        if not isinstance(token, str) or not token.strip():
            raise ValidationError("token is required", "TOKEN_MISSING")
        digest_token = token_hash(token.strip())
        now = time.time()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_tokens WHERE token_hash = ?", (digest_token,)
            ).fetchone()
            if row is None:
                raise self._deny(
                    status=403,
                    code="TOKEN_NOT_FOUND",
                    message="approval token is unknown",
                    action=clean_action,
                    token_digest=digest_token,
                    actor=actor,
                )
            conn.execute(
                "UPDATE action_tokens SET used_at = COALESCE(used_at, ?), used_by = ?"
                " WHERE token_hash = ?",
                (now, "revoked:" + actor[:80], digest_token),
            )
        self.audit.record(
            actor=actor,
            action=f"action_gate:{clean_action}",
            verdict="DENY",
            details={
                "code": "TOKEN_REVOKED",
                "action": clean_action,
                "token_ref": digest_token[:12],
                "side_effects": 0,
            },
            mode="LIVE",
            origin="action_gate",
        )
        return {
            "revoked": True,
            "code": "TOKEN_REVOKED",
            "token_ref": digest_token[:12],
            "side_effects": 0,
            "mode": "LIVE",
        }

    # -- deterministic denial self-tests ------------------------------------
    def selftest(
        self,
        *,
        case: str,
        action: str = "speak_approved_text",
        arguments: dict[str, Any] | None = None,
        actor: str = "operator",
    ) -> dict[str, Any]:
        clean_action = self._validate_action(action)
        clean_args = self._validate_arguments(arguments) or {"text": "self-test payload"}
        kind = (case or "").strip().lower()

        if kind == "expired":
            token = secrets.token_urlsafe(24)
            digest_token = token_hash(token)
            now = time.time()
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT INTO action_tokens (token_hash, action, args_hash, issued_at, expires_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        digest_token,
                        clean_action,
                        arguments_hash(clean_action, clean_args),
                        now - 10,
                        now - 1,
                    ),
                )
            try:
                self.execute(
                    token=token,
                    action=clean_action,
                    arguments=clean_args,
                    read_only=False,
                    kill_switch=False,
                    actor=actor,
                )
            except PolicyError as exc:
                return self._selftest_result(kind, exc)
            raise AssertionError("expired token unexpectedly executed")

        if kind == "replay":
            minted = self.mint(
                action=clean_action,
                arguments=clean_args,
                read_only=False,
                kill_switch=False,
            )
            self.execute(
                token=minted["token"],
                action=clean_action,
                arguments=clean_args,
                read_only=False,
                kill_switch=False,
                actor=actor,
            )
            try:
                self.execute(
                    token=minted["token"],
                    action=clean_action,
                    arguments=clean_args,
                    read_only=False,
                    kill_switch=False,
                    actor=actor,
                )
            except PolicyError as exc:
                return self._selftest_result(kind, exc)
            raise AssertionError("replayed token unexpectedly executed")

        if kind == "altered":
            minted = self.mint(
                action=clean_action,
                arguments=clean_args,
                read_only=False,
                kill_switch=False,
            )
            tampered = dict(clean_args)
            tampered["text"] = str(tampered.get("text", "")) + " [tampered]"
            try:
                self.execute(
                    token=minted["token"],
                    action=clean_action,
                    arguments=tampered,
                    read_only=False,
                    kill_switch=False,
                    actor=actor,
                )
            except PolicyError as exc:
                return self._selftest_result(kind, exc)
            raise AssertionError("altered-argument token unexpectedly executed")

        raise ValidationError("case must be expired, replay or altered", "INVALID_SELFTEST_CASE")

    def _selftest_result(self, case: str, exc: PolicyError) -> dict[str, Any]:
        return {
            "selftest": case,
            "allowed": False,
            "executed": False,
            "simulated": True,
            "mode": "LIVE",
            "code": exc.code,
            "message": exc.message,
            "side_effects": 0,
        }

    # -- introspection ------------------------------------------------------
    def count_tokens(self) -> int:
        with self.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM action_tokens").fetchone()
        return int(row["n"]) if row else 0


__all__ = [
    "ALLOWED_ACTIONS",
    "ActionGate",
    "TOOL_MANIFEST_PATH",
    "TOOL_PERMISSIONS",
    "TOOL_TIERS",
    "arguments_hash",
    "authorize_tool_call",
    "token_hash",
    "tool_tier",
]
