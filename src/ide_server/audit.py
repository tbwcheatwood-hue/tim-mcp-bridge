"""Redacted, append-only audit ledger stored in SQLite."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from typing import Any

from .db import Database
from .security import redact_text, redact_value

ALLOWED_VERDICTS = frozenset({"ALLOW", "DENY", "ERROR"})


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _details_text(details: Any) -> str:
    if details is None:
        return ""
    if isinstance(details, str):
        return redact_text(details)[:4000]
    try:
        return json.dumps(redact_value(details), sort_keys=True, separators=(",", ":"))[:4000]
    except (TypeError, ValueError):
        return redact_text(str(details))[:4000]


class AuditLog:
    """Records redacted events. Audit failures never break a request."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def record(
        self,
        *,
        actor: str,
        action: str,
        verdict: str = "ALLOW",
        details: Any = None,
        mode: str = "LIVE",
        origin: str = "server",
        simulated: bool = False,
    ) -> None:
        normalized = verdict.upper() if verdict.upper() in ALLOWED_VERDICTS else "ERROR"
        row = (
            utc_now_iso(),
            redact_text(str(actor))[:120],
            redact_text(str(action))[:200],
            normalized,
            _details_text(details),
            "SIMULATED" if simulated else mode.upper(),
            redact_text(str(origin))[:40],
            1 if simulated else 0,
        )
        try:
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT INTO audit_events (ts, actor, action, verdict, details, mode, origin,"
                    " simulated) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
        except sqlite3.Error as exc:  # pragma: no cover - defensive
            print(f"audit write failed: {exc}", file=sys.stderr)

    def recent(self, *, limit: int = 100, verdict: str | None = None) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 500))
        sql = (
            "SELECT id, ts, actor, action, verdict, details, mode, origin, simulated"
            " FROM audit_events"
        )
        params: list[Any] = []
        if verdict and verdict.upper() in ALLOWED_VERDICTS:
            sql += " WHERE verdict = ?"
            params.append(verdict.upper())
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(bounded)
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": row["id"],
                "ts": row["ts"],
                "actor": row["actor"],
                "action": row["action"],
                "verdict": row["verdict"],
                "details": row["details"],
                "mode": row["mode"],
                "origin": row["origin"],
                "simulated": bool(row["simulated"]),
            }
            for row in rows
        ]

    def count(self) -> int:
        with self.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM audit_events").fetchone()
        return int(row["n"]) if row else 0
