"""Shared command dispatch and independent local operator approval."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import secrets
import select
import threading
from typing import Any

from pydantic import BaseModel

from .registry import ToolRegistry
from .workspace import BridgeError

_TTY_LOCK = threading.Lock()
_TARGET_KEYS = frozenset({
    "path", "project", "task", "operation", "variant", "patch_id", "port", "pid",
    "run_id", "workflow_id", "preview_id", "timeout_seconds", "budget_seconds", "max_runs",
})


def enabled_groups(manifest: list[dict[str, str]]) -> frozenset[str]:
    known = frozenset(entry["group"] for entry in manifest)
    raw = os.environ.get("BRIDGE_TOOL_GROUPS")
    if raw is None:
        return known
    requested = frozenset(part.strip() for part in raw.split(",") if part.strip())
    unknown = requested - known
    if unknown:
        raise BridgeError(f"unknown BRIDGE_TOOL_GROUPS: {', '.join(sorted(unknown))}", "INVALID_TOOL_GROUP")
    return requested | {"core"}


def approval_details(name: str, workspace: str, arguments: dict[str, Any]) -> str:
    digest = hashlib.sha256(
        json.dumps(arguments, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()[:12]
    targets = {k: arguments[k] for k in sorted(_TARGET_KEYS & arguments.keys())}
    omitted = sorted(arguments.keys() - targets.keys() - {"approve"})
    details = json.dumps(
        {"workspace": workspace, "tool": name, "targets": targets, "omitted_fields": omitted, "request": digest},
        ensure_ascii=True,
    )
    if len(details) > 3000:
        raise BridgeError("operator request details exceed the display limit", "OPERATOR_DETAILS_TOO_LARGE")
    return details


def confirm_in_terminal(name: str, workspace: str, arguments: dict[str, Any]) -> bool:
    """Read a fresh challenge from the controlling TTY, never from MCP stdin."""
    challenge = secrets.token_hex(3)
    details = approval_details(name, workspace, arguments)
    if not _TTY_LOCK.acquire(blocking=False):
        raise BridgeError("another operator approval is already pending", "OPERATOR_BUSY")
    try:
        with open("/dev/tty", "r+b", buffering=0) as tty:
            import termios

            if os.tcgetpgrp(tty.fileno()) != os.getpgrp():
                raise BridgeError("operator terminal is not in the foreground", "OPERATOR_UNAVAILABLE")
            if not termios.tcgetattr(tty.fileno())[3] & termios.ICANON:
                raise BridgeError("operator terminal is not in line input mode", "OPERATOR_UNAVAILABLE")
            tty.write(
                (f"\nTim MCP Bridge requests approval for this single call:\n{details}\n"
                 f"Type {challenge} and press Enter to approve, or press Enter to deny (60 seconds): ").encode()
            )
            if not select.select([tty], [], [], 60)[0]:
                tty.write(b"\nApproval timed out.\n")
                raise BridgeError("operator approval timed out", "OPERATOR_TIMEOUT")
            return os.read(tty.fileno(), 128).strip() == challenge.encode()
    except (OSError, ImportError) as exc:
        raise BridgeError("no controlling operator terminal; the action was not run", "OPERATOR_UNAVAILABLE") from exc
    finally:
        _TTY_LOCK.release()


class ApprovalForm(BaseModel):
    """Empty form: the client must make one explicit accept/decline decision."""


async def confirm_in_client(context: Any, name: str, workspace: str, arguments: dict[str, Any]) -> bool:
    if not callable(getattr(context, "elicit", None)):
        raise BridgeError("MCP operator elicitation unavailable; the action was not run", "OPERATOR_UNAVAILABLE")
    details = approval_details(name, workspace, arguments)
    try:
        result = await asyncio.wait_for(
            context.elicit(
                "Approve this single Tim MCP Bridge call? " + details,
                ApprovalForm,
            ),
            timeout=60,
        )
    except TimeoutError as exc:
        raise BridgeError("operator approval timed out", "OPERATOR_TIMEOUT") from exc
    except Exception as exc:
        raise BridgeError("client could not request operator confirmation; the action was not run", "OPERATOR_UNAVAILABLE") from exc
    return result.action == "accept"


class CommandEngine:
    """Dispatch a typed registry command after any required operator approval."""

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry
        self.channel = os.environ.get("BRIDGE_OPERATOR_CHANNEL", "terminal")
        if self.channel not in {"terminal", "client"}:
            raise BridgeError("BRIDGE_OPERATOR_CHANNEL must be terminal or client", "INVALID_OPERATOR_CHANNEL")
        self._authority = object()
        registry.require_operator_authority(self._authority)

    async def call(self, name: str, arguments: dict[str, Any], context: Any = None) -> dict[str, Any]:
        spec, args = self.registry.prepare_call(name, copy.deepcopy(arguments))
        if spec.requires_approval:
            ws = self.registry.ws
            ws._require_live(name, write=True)
            if args.get("approve") is not True:
                ws._audit(name, "DENY", {"code": "APPROVAL_REQUIRED"})
                raise BridgeError("set approve=true to request operator confirmation", "APPROVAL_REQUIRED")
            try:
                if self.channel == "client":
                    confirmed = await confirm_in_client(context, name, str(ws.root), args)
                else:
                    confirmed = await asyncio.to_thread(confirm_in_terminal, name, str(ws.root), args)
                if not confirmed:
                    raise BridgeError("operator declined; the action was not run", "OPERATOR_DECLINED")
            except BridgeError as exc:
                ws._audit(name, "DENY", {"code": exc.code})
                raise
            ws._audit(name, "OPERATOR_APPROVED", {})
        return await asyncio.to_thread(self.registry.execute_prepared, spec, args, authority=self._authority)
