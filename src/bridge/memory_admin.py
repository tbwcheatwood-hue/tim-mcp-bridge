"""Operator-only CLI for approving, rejecting, backing up, and restoring shared memory."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bridge.memory import MemoryService
from bridge.policy import BridgeConfig


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for operator memory administration."""
    parser = argparse.ArgumentParser(description="Operator memory approval and backup CLI")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to SQLite memory database (defaults to BRIDGE_MEMORY_DB / data/memory.db)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_p = sub.add_parser("list-pending", help="List pending memory proposals")
    list_p.add_argument("--namespace", default=None)

    app_p = sub.add_parser("approve", help="Approve a pending memory proposal")
    app_p.add_argument("proposal_id")
    app_p.add_argument("--by", required=True, help="Operator identifier")
    app_p.add_argument("--note", default="")

    rej_p = sub.add_parser("reject", help="Reject a pending memory proposal")
    rej_p.add_argument("proposal_id")
    rej_p.add_argument("--by", required=True, help="Operator identifier")
    rej_p.add_argument("--note", default="")

    bak_p = sub.add_parser("backup", help="Create verified SQLite backup")
    bak_p.add_argument("dest", type=Path)

    res_p = sub.add_parser("restore", help="Restore SQLite database from backup")
    res_p.add_argument("src", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute operator memory administration command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = BridgeConfig.from_env()
    svc = MemoryService(args.db or cfg.memory_db_path)

    if args.command == "list-pending":
        pending = svc.list_proposals(status="pending", namespace=args.namespace)
        sys.stdout.write(json.dumps(pending, indent=2) + "\n")
        return 0
    if args.command == "approve":
        approved = svc.approve_proposal(
            args.proposal_id, decided_by=args.by, decision_note=args.note
        )
        sys.stdout.write(json.dumps(approved, indent=2) + "\n")
        return 0
    if args.command == "reject":
        rejected = svc.reject_proposal(
            args.proposal_id, decided_by=args.by, decision_note=args.note
        )
        sys.stdout.write(json.dumps(rejected, indent=2) + "\n")
        return 0
    if args.command == "backup":
        dest = svc.backup_database(args.dest)
        sys.stdout.write(json.dumps({"backed_up": str(dest)}, indent=2) + "\n")
        return 0
    if args.command == "restore":
        svc.restore_database(args.src)
        sys.stdout.write(json.dumps({"restored_from": str(args.src)}, indent=2) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
