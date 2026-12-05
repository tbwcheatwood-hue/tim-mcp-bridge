"""Disabled-by-default controlled actions with preview, HMAC approval, and idempotency."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from bridge.audit import get_audit_logger
from bridge.policy import BridgeConfig, PolicyViolationError
from bridge.policy_patterns import contains_secret_like_material

LABEL_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
IDEMPOTENCY_RE = re.compile(r"^[a-zA-Z0-9._:-]{4,64}$")
MAX_PREVIEW_TEXT_LEN = 256
DEFAULT_QUOTA_PER_HOUR = 20

_ACTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS action_approvals (
    approval_id TEXT PRIMARY KEY,
    action_name TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    canonical_args TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    nonce TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    consumed_at TEXT
);

CREATE TABLE IF NOT EXISTS action_executions (
    idempotency_key TEXT PRIMARY KEY,
    approval_id TEXT NOT NULL,
    action_name TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    args_hash TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL,
    executed_at TEXT NOT NULL
);
"""


class ActionDeniedError(PermissionError):
    """Raised when a controlled action is denied by server policy or approval checks."""


def _canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _validate_preview_args(args: dict[str, Any]) -> dict[str, str]:
    if not isinstance(args, dict):
        raise PolicyViolationError("args must be an object")
    unknown = set(args.keys()) - {"text", "label"}
    if unknown:
        raise PolicyViolationError(f"Unsupported action arguments: {sorted(unknown)}")
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise PolicyViolationError("text must be a non-empty string")
    if len(text) > MAX_PREVIEW_TEXT_LEN:
        raise PolicyViolationError(f"text exceeds {MAX_PREVIEW_TEXT_LEN} chars")
    if any(ord(ch) < 32 and ch not in {"\n", "\t"} for ch in text):
        raise PolicyViolationError("text contains prohibited control characters")
    if contains_secret_like_material(text):
        raise PolicyViolationError("Secret-like content prohibited in action args")
    label = str(args.get("label", "preview")).strip() or "preview"
    if not LABEL_RE.fullmatch(label):
        raise PolicyViolationError("label must match ^[a-z0-9_-]{1,32}$")
    return {"text": text, "label": label}


class ControlledActionController:
    """Server-enforced preview, argument-bound approval, quota, and idempotency controller."""

    SUPPORTED_ACTIONS = frozenset({"bounded_text_preview"})

    def __init__(
        self,
        db_path: Path,
        *,
        config: BridgeConfig | None = None,
        hmac_secret: bytes | None = None,
        quota_per_hour: int = DEFAULT_QUOTA_PER_HOUR,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._config = config or BridgeConfig()
        self._secret = hmac_secret or secrets.token_bytes(32)
        self._quota_per_hour = max(1, quota_per_hour)
        self._audit = get_audit_logger()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA journal_mode = WAL;")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_ACTION_SCHEMA)
            approval_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(action_approvals)").fetchall()
            }
            if "approved_by" not in approval_cols:
                conn.execute("ALTER TABLE action_approvals ADD COLUMN approved_by TEXT")
            if "approved_at" not in approval_cols:
                conn.execute("ALTER TABLE action_approvals ADD COLUMN approved_at TEXT")

            exec_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(action_executions)").fetchall()
            }
            if "args_hash" not in exec_cols:
                conn.execute(
                    "ALTER TABLE action_executions ADD COLUMN args_hash TEXT NOT NULL DEFAULT ''"
                )

    def _sign_token(
        self,
        *,
        approval_id: str,
        action_name: str,
        args_hash: str,
        actor_id: str,
        expires_at: str,
        nonce: str,
    ) -> str:
        msg = "|".join(
            [approval_id, action_name, args_hash, actor_id, expires_at, nonce]
        ).encode("utf-8")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def preview(
        self,
        *,
        action_name: str,
        args: dict[str, Any],
        actor_id: str,
        ttl_seconds: int = 120,
    ) -> dict[str, Any]:
        """Generate a side-effect-free preview and queue a pending approval request."""
        if action_name not in self.SUPPORTED_ACTIONS:
            raise PolicyViolationError(f"Unsupported action: {action_name!r}")
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PolicyViolationError("actor_id is required")
        actor = actor_id.strip()[:64]
        validated_args = _validate_preview_args(args)
        canonical = _canonical_json(validated_args)
        args_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        bounded_ttl = max(5, min(int(ttl_seconds), 900))
        now_dt = datetime.now(UTC)
        expires_dt = now_dt + timedelta(seconds=bounded_ttl)
        created_at = now_dt.isoformat()
        expires_at = expires_dt.isoformat()
        approval_id = f"apr_{uuid.uuid4().hex[:16]}"
        nonce = secrets.token_hex(12)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO action_approvals (
                        approval_id, action_name, args_hash, canonical_args,
                        actor_id, nonce, status, created_at, expires_at,
                        approved_by, approved_at, consumed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL, NULL, NULL)
                    """,
                    (
                        approval_id,
                        action_name,
                        args_hash,
                        canonical,
                        actor,
                        nonce,
                        created_at,
                        expires_at,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        self._audit.record(
            "action.preview",
            outcome="pending_approval",
            actor=actor,
            details={"approval_id": approval_id, "action_name": action_name},
        )
        return {
            "approval_id": approval_id,
            "action_name": action_name,
            "args": validated_args,
            "actor_id": actor,
            "expires_at": expires_at,
            "status": "pending",
            "requires_human_approval": True,
            "side_effects": False,
        }

    def approve(self, approval_id: str, *, approved_by: str) -> dict[str, Any]:
        """Operator-only approval minting a one-time argument-bound execution token."""
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise PolicyViolationError("approved_by is required")
        approver = approved_by.strip()[:64]
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT * FROM action_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                if row is None:
                    raise ActionDeniedError(f"Approval {approval_id!r} not found")
                if row["status"] != "pending":
                    raise ActionDeniedError(f"Approval {approval_id!r} is already {row['status']}")
                if datetime.fromisoformat(row["expires_at"]) <= now_dt:
                    conn.execute(
                        "UPDATE action_approvals SET status = 'expired' WHERE approval_id = ?",
                        (approval_id,),
                    )
                    conn.execute("COMMIT;")
                    raise ActionDeniedError("Approval request has expired")

                token = self._sign_token(
                    approval_id=approval_id,
                    action_name=row["action_name"],
                    args_hash=row["args_hash"],
                    actor_id=row["actor_id"],
                    expires_at=row["expires_at"],
                    nonce=row["nonce"],
                )
                conn.execute(
                    """
                    UPDATE action_approvals
                    SET status = 'approved', approved_by = ?, approved_at = ?
                    WHERE approval_id = ?
                    """,
                    (approver, now_iso, approval_id),
                )
                conn.execute("COMMIT;")
            except ActionDeniedError:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

        self._audit.record(
            "action.approve",
            outcome="approved",
            actor=approver,
            details={
                "approval_id": approval_id,
                "actor_id": row["actor_id"],
                "action_name": row["action_name"],
            },
        )
        return {
            "approval_id": approval_id,
            "status": "approved",
            "approved_by": approver,
            "approved_at": now_iso,
            "expires_at": row["expires_at"],
            "token": token,
        }

    def cancel(self, approval_id: str, *, actor_id: str) -> dict[str, Any]:
        """Cancel a pending or approved request so it cannot be executed later."""
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PolicyViolationError("actor_id is required")
        actor = actor_id.strip()[:64]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT status, actor_id FROM action_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                if row is None:
                    raise ActionDeniedError(f"Approval {approval_id!r} not found")
                if row["actor_id"] != actor:
                    raise ActionDeniedError("Actor mismatch on cancellation")
                if row["status"] not in {"pending", "approved"}:
                    raise ActionDeniedError(f"Approval already {row['status']}")
                conn.execute(
                    "UPDATE action_approvals SET status = 'cancelled' WHERE approval_id = ?",
                    (approval_id,),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        self._audit.record(
            "action.cancel",
            outcome="cancelled",
            actor=actor,
            details={"approval_id": approval_id},
        )
        return {"approval_id": approval_id, "status": "cancelled"}

    def reject(self, approval_id: str, *, actor_id: str) -> dict[str, Any]:
        """Explicitly reject a pending or approved request."""
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PolicyViolationError("actor_id is required")
        actor = actor_id.strip()[:64]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT status FROM action_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                if row is None:
                    raise ActionDeniedError(f"Approval {approval_id!r} not found")
                if row["status"] not in {"pending", "approved"}:
                    raise ActionDeniedError(f"Approval already {row['status']}")
                conn.execute(
                    "UPDATE action_approvals SET status = 'rejected' WHERE approval_id = ?",
                    (approval_id,),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        self._audit.record(
            "action.reject",
            outcome="rejected",
            actor=actor,
            details={"approval_id": approval_id},
        )
        return {"approval_id": approval_id, "status": "rejected"}

    def execute(
        self,
        *,
        approval_id: str,
        token: str,
        action_name: str,
        args: dict[str, Any],
        actor_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Execute an approved action only if all server-side safety gates pass."""
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_RE.fullmatch(idempotency_key):
            raise PolicyViolationError("Invalid idempotency_key format")
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise PolicyViolationError("actor_id is required")
        actor = actor_id.strip()[:64]

        if self._config.kill_switch:
            self._audit.record(
                "action.execute",
                outcome="denied_kill_switch",
                actor=actor,
                details={"approval_id": approval_id},
            )
            raise ActionDeniedError("Kill switch is active; all actions are halted")

        if self._config.read_only_mode:
            self._audit.record(
                "action.execute",
                outcome="denied_read_only",
                actor=actor,
                details={"approval_id": approval_id},
            )
            raise ActionDeniedError("Bridge is in read-only mode")

        if not self._config.actions_enabled:
            self._audit.record(
                "action.execute",
                outcome="denied_disabled",
                actor=actor,
                details={"approval_id": approval_id},
            )
            raise ActionDeniedError("Controlled actions are disabled by default")

        validated_args = _validate_preview_args(args)
        args_hash = hashlib.sha256(_canonical_json(validated_args).encode("utf-8")).hexdigest()
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        one_hour_ago = (now_dt - timedelta(hours=1)).isoformat()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                apr = conn.execute(
                    "SELECT * FROM action_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                if apr is None:
                    raise ActionDeniedError(f"Approval {approval_id!r} not found")
                if apr["actor_id"] != actor:
                    raise ActionDeniedError("Approval actor mismatch")
                if apr["action_name"] != action_name:
                    raise ActionDeniedError("Approval action mismatch")
                if apr["args_hash"] != args_hash:
                    raise ActionDeniedError("Approval arguments do not match approved digest")

                expected = self._sign_token(
                    approval_id=approval_id,
                    action_name=action_name,
                    args_hash=args_hash,
                    actor_id=actor,
                    expires_at=apr["expires_at"],
                    nonce=apr["nonce"],
                )
                if not hmac.compare_digest(expected, token or ""):
                    raise ActionDeniedError("Invalid approval signature")

                existing_exec = conn.execute(
                    """
                    SELECT approval_id, action_name, actor_id, args_hash, result_json
                    FROM action_executions
                    WHERE idempotency_key = ?
                    """,
                    (idempotency_key,),
                ).fetchone()
                if existing_exec is not None:
                    if (
                        existing_exec["approval_id"] != approval_id
                        or existing_exec["actor_id"] != actor
                        or existing_exec["action_name"] != action_name
                        or (existing_exec["args_hash"] and existing_exec["args_hash"] != args_hash)
                    ):
                        raise ActionDeniedError("Idempotency key mismatch with original execution")
                    conn.execute("COMMIT;")
                    cached = json.loads(existing_exec["result_json"])
                    cached["idempotent_replay"] = True
                    self._audit.record(
                        "action.execute",
                        outcome="idempotent_replay",
                        actor=actor,
                        details={"approval_id": approval_id, "idempotency_key": idempotency_key},
                    )
                    return cached

                if apr["status"] == "pending":
                    raise ActionDeniedError("Approval has not been approved by an operator")
                if apr["status"] != "approved":
                    raise ActionDeniedError(
                        f"Approval {approval_id!r} is {apr['status']} and cannot be replayed"
                    )
                if datetime.fromisoformat(apr["expires_at"]) <= now_dt:
                    conn.execute(
                        "UPDATE action_approvals SET status = 'expired' WHERE approval_id = ?",
                        (approval_id,),
                    )
                    conn.execute("COMMIT;")
                    raise ActionDeniedError("Approval token has expired")

                quota_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM action_executions WHERE executed_at >= ?",
                    (one_hour_ago,),
                ).fetchone()
                if quota_row and int(quota_row["cnt"]) >= self._quota_per_hour:
                    raise ActionDeniedError("Hourly action quota exceeded")

                result = {
                    "executed": True,
                    "approval_id": approval_id,
                    "action_name": action_name,
                    "label": validated_args["label"],
                    "preview_length": len(validated_args["text"]),
                    "executed_at": now_iso,
                    "idempotency_key": idempotency_key,
                    "idempotent_replay": False,
                }
                conn.execute(
                    """
                    UPDATE action_approvals
                    SET status = 'consumed', consumed_at = ?
                    WHERE approval_id = ?
                    """,
                    (now_iso, approval_id),
                )
                conn.execute(
                    """
                    INSERT INTO action_executions (
                        idempotency_key, approval_id, action_name,
                        actor_id, args_hash, result_json, executed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        approval_id,
                        action_name,
                        actor,
                        args_hash,
                        _canonical_json(result),
                        now_iso,
                    ),
                )
                conn.execute("COMMIT;")
            except ActionDeniedError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                self._audit.record(
                    "action.execute",
                    outcome="denied",
                    actor=actor,
                    details={"approval_id": approval_id, "reason": str(exc)},
                )
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

        self._audit.record(
            "action.execute",
            outcome="executed",
            actor=actor,
            details={"approval_id": approval_id, "action_name": action_name},
        )
        return result

    def execution_count(self) -> int:
        """Return total executed actions recorded in SQLite."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM action_executions").fetchone()
            return int(row["cnt"]) if row else 0
