from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from bridge import command_engine
from bridge.command_engine import CommandEngine, enabled_groups
from bridge.contracts import Permission, ToolSpec
from bridge.registry import ToolRegistry
from bridge.workspace import BridgeError, Workspace


def test_direct_registry_dispatch_cannot_bypass_operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_OPERATOR_CHANNEL", raising=False)
    ws = Workspace(root=tmp_path, read_only=False, kill_switch=False, write_allow=("app",))
    registry = ToolRegistry(ws)
    writes: list[bool] = []
    registry.register_native(ToolSpec(
        name="write_example",
        description="Example",
        input_schema={"type": "object", "properties": {"approve": {"type": "boolean"}}},
        handler=lambda approve: {"ok": True, "called": writes.append(approve) is None},
        permissions=(Permission.WRITE,),
    ))
    engine = CommandEngine(registry)
    with pytest.raises(BridgeError) as exc:
        registry.call("write_example", {"approve": True})
    assert exc.value.code == "APPROVAL_REQUIRED"
    assert writes == []

    decisions = iter([True, False])
    monkeypatch.setattr(command_engine, "confirm_in_terminal", lambda *_: next(decisions))
    assert asyncio.run(engine.call("write_example", {"approve": True}))["ok"] is True
    with pytest.raises(BridgeError) as exc:
        asyncio.run(engine.call("write_example", {"approve": True}))
    assert exc.value.code == "OPERATOR_DECLINED"
    assert writes == [True]


def test_unknown_group_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TOOL_GROUPS", "build,unknown")
    with pytest.raises(BridgeError) as exc:
        enabled_groups([{"group": "core"}, {"group": "build"}])
    assert exc.value.code == "INVALID_TOOL_GROUP"


def test_unshowable_approval_target_is_refused() -> None:
    with pytest.raises(BridgeError) as exc:
        command_engine.approval_details("ide_write_file", "/workspace", {"path": "a" * 4000})
    assert exc.value.code == "OPERATOR_DETAILS_TOO_LARGE"
