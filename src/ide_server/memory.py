"""SQLite-backed shared memory with a mandatory human approval queue.

Proposals never mutate stored records. Only ``approve`` commits, atomically,
and only after the API layer has confirmed Read-Only is off and the Kill Switch
is disarmed.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from datetime import UTC, datetime
from typing import Any

from .db import Database
from .errors import ConflictError, NotFoundError, ValidationError

NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
OPERATIONS = frozenset({"create", "update", "delete"})
MAX_VALUE_CHARS = 8192


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def validate_namespace(namespace: Any) -> str:
    if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace.strip()):
        raise ValidationError(
            "namespace must match ^[a-z0-9][a-z0-9_-]{0,63}$", "INVALID_NAMESPACE"
        )
    return namespace.strip()


def validate_key(key: Any) -> str:
    if not isinstance(key, str) or not KEY_RE.fullmatch(key.strip()):
        raise ValidationError(
            "key must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", "INVALID_KEY"
        )
    return key.strip()


def validate_value(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("value must be a non-empty string", "INVALID_VALUE")
    if len(value) > MAX_VALUE_CHARS:
        raise ValidationError(f"value exceeds {MAX_VALUE_CHARS} characters", "VALUE_TOO_LARGE")
    return value


def _record_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "namespace": row["namespace"],
        "key": row["key"],
        "value": row["value"],
        "version": int(row["version"]),
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _proposal_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "operation": row["operation"],
        "namespace": row["namespace"],
        "key": row["key"],
        "value": row["value"],
        "target_id": row["target_id"],
        "source": row["source"],
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
        "decided_by": row["decided_by"],
    }


class MemoryStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def search(
        self, *, query: str = "", namespace: str = "all", limit: int = 50
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 200))
        sql = "SELECT * FROM memory_records"
        clauses: list[str] = []
        params: list[Any] = []
        if namespace and namespace != "all":
            clauses.append("namespace = ?")
            params.append(validate_namespace(namespace))
        text = (query or "").strip()
        if text:
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("(key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\')")
            params.extend([f"%{escaped}%", f"%{escaped}%"])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(bounded)
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_record_dict(row) for row in rows]

    def get(self, *, record_id: str, namespace: str | None = None) -> dict[str, Any]:
        if not record_id or not isinstance(record_id, str):
            raise ValidationError("record id is required", "INVALID_RECORD_ID")
        sql = "SELECT * FROM memory_records WHERE id = ?"
        params: list[Any] = [record_id.strip()]
        if namespace and namespace != "all":
            sql += " AND namespace = ?"
            params.append(validate_namespace(namespace))
        with self.db.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"memory record {record_id!r} was not found", "RECORD_NOT_FOUND")
        return _record_dict(row)

    def propose(
        self,
        *,
        operation: str,
        namespace: str,
        key: str,
        value: str | None = None,
        target_id: str | None = None,
        source: str = "operator",
        reason: str = "",
    ) -> dict[str, Any]:
        op = (operation or "").strip().lower()
        if op == "edit":
            op = "update"
        if op not in OPERATIONS:
            raise ValidationError("operation must be create, update or delete", "INVALID_OPERATION")
        ns = validate_namespace(namespace)
        clean_key = validate_key(key)
        clean_value: str | None = None
        clean_target: str | None = None
        if op in {"update", "delete"}:
            if not isinstance(target_id, str) or not target_id.strip():
                raise ValidationError("target_id is required for update/delete", "INVALID_TARGET")
            clean_target = target_id.strip()
            with self.db.connect() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM memory_records WHERE id = ? AND namespace = ?",
                    (clean_target, ns),
                ).fetchone()
            if exists is None:
                raise NotFoundError(
                    f"target record {clean_target!r} does not exist in {ns}", "RECORD_NOT_FOUND"
                )
        if op in {"create", "update"}:
            clean_value = validate_value(value)

        if op == "create":
            with self.db.connect() as conn:
                clash = conn.execute(
                    "SELECT 1 FROM memory_records WHERE namespace = ? AND key = ?", (ns, clean_key)
                ).fetchone()
            if clash is not None:
                raise ConflictError(
                    f"{ns}/{clean_key} already exists; propose an update instead", "RECORD_EXISTS"
                )

        proposal_id = f"prop-{secrets.token_hex(5)}"
        clean_source = (source or "operator").strip()[:120] or "operator"
        clean_reason = (reason or "").strip()[:500]
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO memory_proposals (id, operation, namespace, key, value, target_id,"
                " source, reason, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    proposal_id,
                    op,
                    ns,
                    clean_key,
                    clean_value,
                    clean_target,
                    clean_source,
                    clean_reason,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        return _proposal_dict(row)

    def list_proposals(self, *, status: str = "pending", limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 200))
        sql = "SELECT * FROM memory_proposals"
        params: list[Any] = []
        if status and status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(bounded)
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_proposal_dict(row) for row in rows]

    def get_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"proposal {proposal_id!r} was not found", "PROPOSAL_NOT_FOUND")
        return _proposal_dict(row)

    def approve(self, *, proposal_id: str, actor: str = "operator") -> tuple[dict[str, Any], dict]:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        f"proposal {proposal_id!r} was not found", "PROPOSAL_NOT_FOUND"
                    )
                if row["status"] != "pending":
                    raise ConflictError(
                        f"proposal {proposal_id!r} is already {row['status']}",
                        "PROPOSAL_ALREADY_DECIDED",
                    )
                op = row["operation"]
                ns = row["namespace"]
                key = row["key"]
                value = row["value"]
                target = row["target_id"]
                committed: dict[str, Any] | None = None

                if op == "create":
                    record_id = f"mem-{secrets.token_hex(6)}"
                    try:
                        conn.execute(
                            "INSERT INTO memory_records (id, namespace, key, value, version,"
                            " source, created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                            (record_id, ns, key, value, row["source"], now, now),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ConflictError(
                            f"{ns}/{key} already exists; nothing was written", "RECORD_EXISTS"
                        ) from exc
                elif op == "update":
                    existing = conn.execute(
                        "SELECT * FROM memory_records WHERE id = ? AND namespace = ?",
                        (target, ns),
                    ).fetchone()
                    if existing is None:
                        raise NotFoundError(
                            f"target record {target!r} no longer exists", "RECORD_NOT_FOUND"
                        )
                    conn.execute(
                        "UPDATE memory_records SET value = ?, key = ?, version = version + 1,"
                        " source = ?, updated_at = ? WHERE id = ?",
                        (value, key, row["source"], now, target),
                    )
                    record_id = target
                else:  # delete
                    existing = conn.execute(
                        "SELECT * FROM memory_records WHERE id = ? AND namespace = ?",
                        (target, ns),
                    ).fetchone()
                    if existing is None:
                        raise NotFoundError(
                            f"target record {target!r} no longer exists", "RECORD_NOT_FOUND"
                        )
                    conn.execute("DELETE FROM memory_records WHERE id = ?", (target,))
                    record_id = target

                conn.execute(
                    "UPDATE memory_proposals SET status = 'approved', decided_at = ?, decided_by = ?"
                    " WHERE id = ?",
                    (now, (actor or "operator")[:120], proposal_id),
                )
                if op != "delete":
                    record_row = conn.execute(
                        "SELECT * FROM memory_records WHERE id = ?", (record_id,)
                    ).fetchone()
                    committed = _record_dict(record_row) if record_row is not None else None
                proposal_row = conn.execute(
                    "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return _proposal_dict(proposal_row), committed

    def reject(self, *, proposal_id: str, actor: str = "operator") -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        f"proposal {proposal_id!r} was not found", "PROPOSAL_NOT_FOUND"
                    )
                if row["status"] == "approved":
                    raise ConflictError(
                        "an approved proposal cannot be rejected", "PROPOSAL_ALREADY_APPROVED"
                    )
                conn.execute(
                    "UPDATE memory_proposals SET status = 'rejected', decided_at = ?, decided_by = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (now, (actor or "operator")[:120], proposal_id),
                )
                proposal_row = conn.execute(
                    "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return _proposal_dict(proposal_row)

    def count_records(self) -> int:
        with self.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM memory_records").fetchone()
        return int(row["n"]) if row else 0

    def count_pending(self) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM memory_proposals WHERE status = 'pending'"
            ).fetchone()
        return int(row["n"]) if row else 0
