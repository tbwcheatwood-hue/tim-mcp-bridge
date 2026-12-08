"""SQLite schema shared by the IDE's memory store, audit ledger and action gate."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_records (
    id          TEXT PRIMARY KEY,
    namespace   TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       TEXT NOT NULL,
    version     INTEGER NOT NULL DEFAULT 1,
    source      TEXT NOT NULL DEFAULT 'operator',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_ns_key ON memory_records(namespace, key);
CREATE INDEX IF NOT EXISTS idx_memory_ns_updated ON memory_records(namespace, updated_at);

CREATE TABLE IF NOT EXISTS memory_proposals (
    id          TEXT PRIMARY KEY,
    operation   TEXT NOT NULL,
    namespace   TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       TEXT,
    target_id   TEXT,
    source      TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  TEXT
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON memory_proposals(status, created_at);

CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    verdict     TEXT NOT NULL,
    details     TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT 'LIVE',
    origin      TEXT NOT NULL DEFAULT 'server',
    simulated   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);

CREATE TABLE IF NOT EXISTS action_tokens (
    token_hash  TEXT PRIMARY KEY,
    action      TEXT NOT NULL,
    args_hash   TEXT NOT NULL,
    issued_at   REAL NOT NULL,
    expires_at  REAL NOT NULL,
    used_at     REAL,
    used_by     TEXT
);
CREATE INDEX IF NOT EXISTS idx_tokens_expiry ON action_tokens(expires_at);
"""


class Database:
    """Thin per-operation SQLite connection helper (WAL, no shared connection)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        created = not self.path.exists()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
        if created:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
        finally:
            conn.close()
