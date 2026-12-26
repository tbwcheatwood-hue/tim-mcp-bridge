#!/usr/bin/env python3
"""Operator CLI for scoped Tim MCP Bridge session grants.

This script is intentionally NOT exposed as an MCP tool. Only the operator runs
it directly in a terminal. Examples:

    scripts/bridge_grants.py create --operator \
        --workspace /path/to/workspace --project app \
        --group edit --permissions patch --max-uses 3 --expires-minutes 30

    scripts/bridge_grants.py list --workspace /path/to/workspace
    scripts/bridge_grants.py revoke --operator --grant-id grant-...
    scripts/bridge_grants.py status --workspace /path/to/workspace
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "tim-mcp-bridge" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bridge.grants import (  # noqa: E402
    GrantError,
    GrantManager,
    PERMISSIONS,
    build_grant_from_args,
    utc_iso,
)
from bridge.workspace import Workspace  # noqa: E402


def _split_csv(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            text = part.strip()
            if text and text not in result:
                result.append(text)
    return result


def _workspace(args: argparse.Namespace) -> Workspace:
    workspace = getattr(args, "workspace", None) or os.environ.get("BRIDGE_WORKSPACE") or os.getcwd()
    data_dir = getattr(args, "data_dir", None) or os.environ.get("BRIDGE_DATA_DIR")
    if data_dir:
        os.environ["BRIDGE_DATA_DIR"] = str(Path(data_dir).expanduser())
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        raise GrantError(f"workspace directory not found: {root}")
    return Workspace(root=root, read_only=True, kill_switch=False, write_allow=("_",))


def _manager(args: argparse.Namespace) -> GrantManager:
    return GrantManager(_workspace(args))


def _cmd_create(args: argparse.Namespace) -> int:
    permission_list = _split_csv(args.permissions)
    unknown = [item for item in permission_list if item not in PERMISSIONS]
    if unknown:
        raise GrantError("unknown permissions: " + ", ".join(unknown) + "; allowed: " + ", ".join(PERMISSIONS))
    if not permission_list:
        raise GrantError("at least one --permissions value is required")
    if not args.tool and not args.group:
        raise GrantError("at least one --tool or --group is required")
    args.permissions = permission_list
    args.tool = _split_csv(args.tool)
    args.group = _split_csv(args.group)
    args.operation = _split_csv(args.operation)
    manager = _manager(args)
    grant = build_grant_from_args(args)
    created = manager.create(grant, operator=bool(args.operator))
    print(json.dumps({"ok": True, "grant": created, "warnings": [
        "This grant reduces approval prompts only for its exact scope, tools and permissions.",
        "Revoke immediately with: bridge_grants.py revoke --operator --grant-id " + str(created["grant_id"]),
    ]}, indent=2))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    manager = _manager(args)
    status = manager.load()
    print(json.dumps(status, indent=2))
    return 0 if status.get("ok") else 1


def _cmd_status(args: argparse.Namespace) -> int:
    manager = _manager(args)
    status = manager.load()
    active = [
        grant for grant in status.get("grants", [])
        if not grant.get("revoked") and not grant.get("expired")
    ]
    print(json.dumps({
        "ok": status.get("ok"),
        "path": status.get("path"),
        "workspace_root": status.get("workspace_root"),
        "total": len(status.get("grants", [])),
        "active": len(active),
        "invalid": status.get("invalid", []),
        "error": status.get("error"),
        "checked_at": utc_iso(),
    }, indent=2))
    return 0 if status.get("ok") else 1


def _cmd_revoke(args: argparse.Namespace) -> int:
    if not args.operator:
        raise GrantError("revoking a grant requires explicit --operator")
    manager = _manager(args)
    revoked = manager.revoke(args.grant_id, by=args.operator_name or "operator")
    print(json.dumps({"ok": True, "revoked": revoked}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Operator CLI for scoped Tim MCP Bridge session grants (never an MCP tool)."
    )
    parser.add_argument("--workspace", help="workspace root (default: BRIDGE_WORKSPACE or cwd)")
    parser.add_argument("--data-dir", help="bridge data directory (default: BRIDGE_DATA_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="create a scoped grant")
    create.add_argument("--operator", action="store_true", help="explicit operator authorization")
    create.add_argument("--operator-name", default=os.environ.get("USER") or "operator")
    create.add_argument("--project", required=True, help="top-level project under the workspace, or .")
    create.add_argument("--tool", action="append", help="allowed tool name (repeatable or comma-separated)")
    create.add_argument("--group", action="append", help="allowed tool group: " + ", ".join(["read", "edit", "execute", "build", "dependencies", "network"]))
    create.add_argument("--permissions", action="append", required=True, help="comma-separated: " + ", ".join(PERMISSIONS))
    create.add_argument("--operation", action="append", help="allowed build operation (repeatable)")
    create.add_argument("--expires-minutes", type=float, help="grant lifetime in minutes")
    create.add_argument("--max-uses", type=int, help="maximum number of approved actions")
    create.add_argument("--max-seconds", type=float, help="maximum total execution seconds")
    create.add_argument("--plan-id", help="bind the grant to one exact build plan id")
    create.add_argument("--plan-fingerprint", help="bind the grant to one exact plan fingerprint")
    create.add_argument("--patch-id", help="bind the grant to one exact patch id")
    create.add_argument("--task-id", help="bind the grant to one exact task/target id")
    create.add_argument("--reason", default="", help="operator note shown in audit output")
    create.set_defaults(func=_cmd_create)

    listing = sub.add_parser("list", help="list grants and malformed entries")
    listing.set_defaults(func=_cmd_list)

    status = sub.add_parser("status", help="summarize active grants")
    status.set_defaults(func=_cmd_status)

    revoke = sub.add_parser("revoke", help="immediately revoke a grant")
    revoke.add_argument("--operator", action="store_true", help="explicit operator authorization")
    revoke.add_argument("--operator-name", default=os.environ.get("USER") or "operator")
    revoke.add_argument("--grant-id", required=True)
    revoke.set_defaults(func=_cmd_revoke)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except GrantError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
