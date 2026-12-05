"""Local SQLite shared memory service with approval queue and online backup/restore."""

from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from bridge.audit import get_audit_logger
from bridge.policy import PolicyViolationError, utc_now_iso
from bridge.policy_patterns import SECRET_KEY_RE, contains_secret_like_material

NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KEY_RE = re.compile(r"^[a-zA-Z0-9._:/-]{1,128}$")
VALID_OPERATIONS = frozenset({"create", "update", "delete"})
MAX_VALUE_CHARS = 8192
MAX_REASON_CHARS = 512

_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_records (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_records_active_ns_key
ON memory_records(namespace, key)
WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_memory_records_ns
ON memory_records(namespace, deleted_at);

CREATE TABLE IF NOT EXISTS memory_proposals (
    proposal_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    operation TEXT NOT NULL,
    record_id TEXT,
    key TEXT NOT NULL,
    value TEXT,
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    proposed_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_proposals_status
ON memory_proposals(status, namespace);
"""


def validate_namespace(namespace: str) -> str:
    """Validate project namespace identifier to prevent cross-project leakage."""
    if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace.strip()):
        raise PolicyViolationError(
            "namespace must match ^[a-z0-9][a-z0-9_-]{0,63}$"
        )
    return namespace.strip()


def validate_memory_key(key: str) -> str:
    """Validate memory key and reject secret-bearing key names."""
    if not isinstance(key, str) or not KEY_RE.fullmatch(key.strip()):
        raise PolicyViolationError("key must match ^[a-zA-Z0-9._:/-]{1,128}$")
    cleaned = key.strip()
    if SECRET_KEY_RE.search(cleaned):
        raise PolicyViolationError("Secret-like keys are prohibited in shared memory")
    return cleaned


def validate_memory_value(value: str) -> str:
    """Validate memory value length and reject embedded secrets."""
    if not isinstance(value, str) or not value.strip():
        raise PolicyViolationError("value must be a non-empty string")
    if len(value) > MAX_VALUE_CHARS:
        raise PolicyViolationError(f"value exceeds {MAX_VALUE_CHARS} chars")
    if contains_secret_like_material(value):
        raise PolicyViolationError("Secret-like values are prohibited in shared memory")
    return value


def _sqlite_readonly_uri(path: Path) -> str:
    """Build a percent-encoded SQLite read-only file URI safe for '#', '?', and '%'."""
    return f"{path.resolve().as_uri()}?mode=ro"


class MemoryService:
    """SQLite-backed memory store enforcing human approval for all mutations."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._audit = get_audit_logger()
        if not self._is_migrated():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._migrate()

    def _is_migrated(self) -> bool:
        """Return True when db_path already exists and has schema migration v1+."""
        if not self.db_path.is_file():
            return False
        try:
            with self._connect(readonly=True) as conn:
                row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
                return bool(row and (row["v"] or 0) >= 1)
        except sqlite3.Error:
            return False

    @contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        if readonly:
            uri = _sqlite_readonly_uri(self.db_path)
            conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            if not readonly:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA synchronous = NORMAL;")
            yield conn
        finally:
            conn.close()

    def _migrate(self) -> None:
        with self._connect() as conn:
            conn.executescript(_MIGRATION_V1)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 1"
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                        (1, utc_now_iso()),
                    )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def schema_version(self) -> int:
        """Return the highest applied migration version."""
        with self._connect(readonly=True) as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"] or 0) if row else 0

    def search(
        self, namespace: str, query: str = "", limit: int = 10
    ) -> dict[str, Any]:
        """Search approved, active memory records within a single namespace."""
        ns = validate_namespace(namespace)
        if not isinstance(query, str):
            raise PolicyViolationError("query must be a string")
        bounded_limit = max(1, min(int(limit), 50))
        escaped = (
            query.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                """
                SELECT id, namespace, key, value, source, version, created_at, updated_at
                FROM memory_records
                WHERE namespace = ?
                  AND deleted_at IS NULL
                  AND (key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (ns, pattern, pattern, bounded_limit),
            ).fetchall()
        records = [
            {
                "id": r["id"],
                "namespace": r["namespace"],
                "key": r["key"],
                "value": r["value"],
                "source": r["source"],
                "version": r["version"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "untrusted_data": True,
            }
            for r in rows
        ]
        self._audit.record(
            "memory.search",
            outcome="ok",
            details={"namespace": ns, "count": len(records)},
        )
        return {"namespace": ns, "count": len(records), "records": records}

    def get(self, namespace: str, record_id: str) -> dict[str, Any]:
        """Fetch one active record by ID strictly scoped to namespace."""
        ns = validate_namespace(namespace)
        if not isinstance(record_id, str) or not record_id.strip():
            raise PolicyViolationError("record_id must be a non-empty string")
        rid = record_id.strip()
        with self._connect(readonly=True) as conn:
            row = conn.execute(
                """
                SELECT id, namespace, key, value, source, version, created_at, updated_at
                FROM memory_records
                WHERE namespace = ? AND id = ? AND deleted_at IS NULL
                """,
                (ns, rid),
            ).fetchone()
        if row is None:
            self._audit.record(
                "memory.get",
                outcome="not_found",
                details={"namespace": ns, "record_id": rid},
            )
            return {"found": False, "namespace": ns, "record": None}
        self._audit.record(
            "memory.get",
            outcome="found",
            details={"namespace": ns, "record_id": rid},
        )
        return {
            "found": True,
            "namespace": ns,
            "record": {
                "id": row["id"],
                "namespace": row["namespace"],
                "key": row["key"],
                "value": row["value"],
                "source": row["source"],
                "version": row["version"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "untrusted_data": True,
            },
        }

    def propose(
        self,
        *,
        namespace: str,
        operation: str,
        key: str,
        value: str | None = None,
        record_id: str | None = None,
        source: str = "agent",
        reason: str = "",
    ) -> dict[str, Any]:
        """Queue a pending memory write/edit/delete proposal without modifying live records."""
        ns = validate_namespace(namespace)
        if operation not in VALID_OPERATIONS:
            raise PolicyViolationError(
                f"operation must be one of {sorted(VALID_OPERATIONS)}"
            )
        cleaned_key = validate_memory_key(key)
        if source is not None and not isinstance(source, str):
            raise PolicyViolationError("source must be a string")
        cleaned_source = (source or "agent").strip()[:64] or "agent"
        if contains_secret_like_material(cleaned_source):
            raise PolicyViolationError("Secret-like material prohibited in source")
        if reason is not None and not isinstance(reason, str):
            raise PolicyViolationError("reason must be a string")
        cleaned_reason = (reason or "").strip()[:MAX_REASON_CHARS]
        if contains_secret_like_material(cleaned_reason):
            raise PolicyViolationError("Secret-like material prohibited in reason")

        cleaned_value: str | None = None
        if operation in {"create", "update"}:
            if value is None:
                raise PolicyViolationError(f"{operation} proposal requires a value")
            cleaned_value = validate_memory_value(value)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if operation == "create":
                    existing = conn.execute(
                        """
                        SELECT id FROM memory_records
                        WHERE namespace = ? AND key = ? AND deleted_at IS NULL
                        """,
                        (ns, cleaned_key),
                    ).fetchone()
                    if existing is not None:
                        raise PolicyViolationError(
                            f"Active record already exists for key {cleaned_key!r} in {ns!r}"
                        )
                    dup_pending = conn.execute(
                        """
                        SELECT proposal_id FROM memory_proposals
                        WHERE namespace = ? AND key = ? AND operation = 'create'
                          AND status = 'pending'
                        """,
                        (ns, cleaned_key),
                    ).fetchone()
                    if dup_pending is not None:
                        raise PolicyViolationError(
                            f"Pending create proposal already exists for key {cleaned_key!r}"
                        )
                else:
                    if not record_id or not record_id.strip():
                        raise PolicyViolationError(
                            f"{operation} proposal requires target record_id"
                        )
                    record_id = record_id.strip()
                    target = conn.execute(
                        """
                        SELECT id, key FROM memory_records
                        WHERE namespace = ? AND id = ? AND deleted_at IS NULL
                        """,
                        (ns, record_id),
                    ).fetchone()
                    if target is None:
                        raise PolicyViolationError(
                            f"Target record {record_id!r} not found in namespace {ns!r}"
                        )
                    if target["key"] != cleaned_key:
                        raise PolicyViolationError(
                            f"Proposed key {cleaned_key!r} does not match "
                            f"target record key {target['key']!r}"
                        )

                proposal_id = f"prop_{uuid.uuid4().hex[:16]}"
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO memory_proposals (
                        proposal_id, namespace, operation, record_id, key, value,
                        source, reason, status, proposed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        proposal_id,
                        ns,
                        operation,
                        record_id,
                        cleaned_key,
                        cleaned_value,
                        cleaned_source,
                        cleaned_reason,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        self._audit.record(
            "memory.propose",
            outcome="pending",
            actor=cleaned_source,
            details={"proposal_id": proposal_id, "namespace": ns, "operation": operation},
        )
        return {
            "proposal_id": proposal_id,
            "namespace": ns,
            "operation": operation,
            "key": cleaned_key,
            "status": "pending",
            "requires_human_approval": True,
            "proposed_at": now,
        }

    def list_proposals(
        self, *, status: str = "pending", namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """List proposals (operator inspection)."""
        params: list[Any] = [status]
        sql = (
            "SELECT proposal_id, namespace, operation, record_id, key, value, source, "
            "reason, status, proposed_at, decided_at, decided_by, decision_note "
            "FROM memory_proposals WHERE status = ?"
        )
        if namespace is not None:
            sql += " AND namespace = ?"
            params.append(validate_namespace(namespace))
        sql += " ORDER BY proposed_at ASC"
        with self._connect(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def approve_proposal(
        self, proposal_id: str, *, decided_by: str, decision_note: str = ""
    ) -> dict[str, Any]:
        """Operator-only approval committing a pending proposal transactionally."""
        if not decided_by or not decided_by.strip():
            raise PolicyViolationError("decided_by is required")
        actor = decided_by.strip()[:64]
        now = utc_now_iso()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                prop = conn.execute(
                    "SELECT * FROM memory_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if prop is None:
                    raise PolicyViolationError(f"Proposal {proposal_id!r} not found")
                if prop["status"] != "pending":
                    raise PolicyViolationError(
                        f"Proposal {proposal_id!r} is already {prop['status']}"
                    )

                op = prop["operation"]
                ns = prop["namespace"]
                applied_record_id = prop["record_id"]

                if op == "create":
                    dup = conn.execute(
                        """
                        SELECT id FROM memory_records
                        WHERE namespace = ? AND key = ? AND deleted_at IS NULL
                        """,
                        (ns, prop["key"]),
                    ).fetchone()
                    if dup is not None:
                        raise PolicyViolationError(
                            f"Duplicate active key {prop['key']!r} in namespace {ns!r}"
                        )
                    applied_record_id = f"mem_{uuid.uuid4().hex[:16]}"
                    conn.execute(
                        """
                        INSERT INTO memory_records (
                            id, namespace, key, value, source, version,
                            created_at, updated_at, deleted_at
                        ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, NULL)
                        """,
                        (
                            applied_record_id,
                            ns,
                            prop["key"],
                            prop["value"],
                            prop["source"],
                            now,
                            now,
                        ),
                    )
                elif op == "update":
                    cur = conn.execute(
                        """
                        SELECT key, version FROM memory_records
                        WHERE namespace = ? AND id = ? AND deleted_at IS NULL
                        """,
                        (ns, applied_record_id),
                    ).fetchone()
                    if cur is None:
                        raise PolicyViolationError("Target record no longer active")
                    if cur["key"] != prop["key"]:
                        raise PolicyViolationError("Target record key mismatch")
                    conn.execute(
                        """
                        UPDATE memory_records
                        SET value = ?, source = ?, version = ?, updated_at = ?
                        WHERE namespace = ? AND id = ? AND deleted_at IS NULL
                        """,
                        (
                            prop["value"],
                            prop["source"],
                            int(cur["version"]) + 1,
                            now,
                            ns,
                            applied_record_id,
                        ),
                    )
                elif op == "delete":
                    cur = conn.execute(
                        """
                        SELECT key, version FROM memory_records
                        WHERE namespace = ? AND id = ? AND deleted_at IS NULL
                        """,
                        (ns, applied_record_id),
                    ).fetchone()
                    if cur is None:
                        raise PolicyViolationError("Target record already deleted or missing")
                    if cur["key"] != prop["key"]:
                        raise PolicyViolationError("Target record key mismatch")
                    conn.execute(
                        """
                        UPDATE memory_records
                        SET deleted_at = ?, version = ?, updated_at = ?
                        WHERE namespace = ? AND id = ? AND deleted_at IS NULL
                        """,
                        (now, int(cur["version"]) + 1, now, ns, applied_record_id),
                    )

                conn.execute(
                    """
                    UPDATE memory_proposals
                    SET status = 'approved', decided_at = ?, decided_by = ?, decision_note = ?
                    WHERE proposal_id = ?
                    """,
                    (now, actor, decision_note[:256], proposal_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        self._audit.record(
            "memory.approve",
            outcome="approved",
            actor=actor,
            details={"proposal_id": proposal_id, "record_id": applied_record_id, "op": op},
        )
        return {
            "proposal_id": proposal_id,
            "status": "approved",
            "record_id": applied_record_id,
            "decided_by": actor,
            "decided_at": now,
        }

    def reject_proposal(
        self, proposal_id: str, *, decided_by: str, decision_note: str = ""
    ) -> dict[str, Any]:
        """Operator-only rejection leaving memory_records completely unchanged."""
        if not decided_by or not decided_by.strip():
            raise PolicyViolationError("decided_by is required")
        actor = decided_by.strip()[:64]
        now = utc_now_iso()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                prop = conn.execute(
                    "SELECT status FROM memory_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if prop is None:
                    raise PolicyViolationError(f"Proposal {proposal_id!r} not found")
                if prop["status"] != "pending":
                    raise PolicyViolationError(
                        f"Proposal {proposal_id!r} is already {prop['status']}"
                    )
                conn.execute(
                    """
                    UPDATE memory_proposals
                    SET status = 'rejected', decided_at = ?, decided_by = ?, decision_note = ?
                    WHERE proposal_id = ?
                    """,
                    (now, actor, decision_note[:256], proposal_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        self._audit.record(
            "memory.reject",
            outcome="rejected",
            actor=actor,
            details={"proposal_id": proposal_id},
        )
        return {
            "proposal_id": proposal_id,
            "status": "rejected",
            "decided_by": actor,
            "decided_at": now,
        }

    def backup_database(self, dest_path: Path) -> Path:
        """Create a consistent online SQLite backup and verify integrity."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._connect(readonly=True) as src_conn:
            dst_conn = sqlite3.connect(str(dest))
            try:
                src_conn.backup(dst_conn)
                check = dst_conn.execute("PRAGMA integrity_check;").fetchone()
                if not check or check[0] != "ok":
                    raise RuntimeError(f"Backup integrity check failed: {check}")
            finally:
                dst_conn.close()
        self._audit.record("memory.backup", outcome="ok", details={"dest": str(dest)})
        return dest

    def restore_database(self, src_path: Path) -> None:
        """Verify backup integrity and required schema, then restore into active SQLite DB."""
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"Backup file not found: {src}")
        src_conn = sqlite3.connect(_sqlite_readonly_uri(src), uri=True)
        try:
            check = src_conn.execute("PRAGMA integrity_check;").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError(f"Backup source failed integrity check: {check}")
            tables = {
                row[0]
                for row in src_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            required_tables = {"schema_migrations", "memory_records", "memory_proposals"}
            if not required_tables.issubset(tables):
                raise PolicyViolationError(
                    "Backup source is missing required memory schema tables"
                )
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as dst_conn:
                src_conn.backup(dst_conn)
        finally:
            src_conn.close()
        self._audit.record("memory.restore", outcome="ok", details={"src": str(src)})
