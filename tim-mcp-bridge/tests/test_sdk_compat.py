"""Compatibility tests for the MCP SDK adapter and workflow prompt."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge import sdk_compat  # noqa: E402
from bridge import server as server_module  # noqa: E402
from bridge.server import SUPPORTED_TOOLS, _imported_arg_model, build_server  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402


def test_current_sdk_runtime_and_diagnostics_are_healthy() -> None:
    runtime = sdk_compat.detect_sdk()
    assert runtime.server_class is not None
    assert runtime.server_api in {"MCPServer", "FastMCP"}
    assert runtime.version != ""
    status = sdk_compat.dynamic_tool_status(runtime=runtime)
    assert status["available"] is True
    report = sdk_compat.diagnostics(runtime=runtime)
    assert report["imports"]["Tool"] is True
    assert report["imports"]["FuncMetadata"] is True
    assert report["imports"]["ArgModelBase"] is True
    assert report["errors"] == list(runtime.errors)


def test_resolve_symbol_uses_fallback_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeTool:
        pass

    fake_module = types.ModuleType("fake_sdk.tools")
    fake_module.FakeTool = FakeTool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_sdk.tools", fake_module)
    value, error = sdk_compat.resolve_symbol(
        (
            ("fake_sdk.missing", "FakeTool"),
            ("fake_sdk.tools", "FakeTool"),
        )
    )
    assert value is FakeTool
    assert error is None
    missing, error_text = sdk_compat.resolve_symbol((("fake_sdk.missing", "Nope"),))
    assert missing is None
    assert "fake_sdk.missing.Nope" in (error_text or "")


def test_dynamic_tool_register_schema_and_remove_with_current_sdk() -> None:
    runtime = sdk_compat.get_runtime()
    server = runtime.server_class(name="sdk-test", version="0.0.0")

    def echo(path: str = "x") -> dict[str, str]:
        return {"path": path}

    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "x-extra": {"type": "string"}},
        "required": ["path"],
    }
    tool = sdk_compat.register_dynamic_tool(
        server,
        name="imported_echo",
        fn=echo,
        description="test import",
        parameters=schema,
        annotations=sdk_compat.make_tool_annotations(read_only=True, runtime=runtime),
        runtime=runtime,
    )
    assert tool.name == "imported_echo"
    assert sdk_compat.get_tool_schema(server, "imported_echo", runtime=runtime) == schema
    assert sdk_compat.remove_dynamic_tool(server, "imported_echo", runtime=runtime) is True
    assert sdk_compat.get_tool_schema(server, "imported_echo", runtime=runtime) is None
    report = sdk_compat.diagnostics(server, runtime=runtime)
    assert report["dynamic_tools"]["available"] is True
    assert report["prompts"]["available"] is True


def test_unsupported_runtime_fails_with_clear_diagnostic() -> None:
    runtime = sdk_compat.SdkRuntime(
        version="simulated-old",
        server_api=None,
        server_class=None,
        tool_annotations_cls=None,
        tool_cls=None,
        func_metadata_cls=None,
        arg_model_base=None,
        errors=("Tool missing",),
    )
    status = sdk_compat.dynamic_tool_status(runtime=runtime)
    assert status["available"] is False
    assert any("Tool" in reason for reason in status["reasons"])
    report = sdk_compat.diagnostics(runtime=runtime)
    assert report["version"] == "simulated-old"
    assert report["errors"] == ["Tool missing"]
    with pytest.raises(sdk_compat.SdkCompatibilityError) as missing_model:
        sdk_compat.build_imported_arg_model("x", {"type": "object"}, runtime=runtime)
    assert "ArgModelBase" in str(missing_model.value)

    server = sdk_compat.get_runtime().server_class(name="unsupported", version="0.0.0")
    with pytest.raises(sdk_compat.SdkCompatibilityError) as registration:
        sdk_compat.register_dynamic_tool(
            server,
            name="x",
            fn=lambda: {},
            description="x",
            parameters={"type": "object"},
            runtime=runtime,
        )
    assert "missing SDK components" in str(registration.value)
    assert sdk_compat.make_tool_annotations(read_only=True, runtime=runtime) is None


def test_simulated_tool_manager_without_map_fails_cleanly() -> None:
    runtime = sdk_compat.get_runtime()
    server = types.SimpleNamespace(_tool_manager=types.SimpleNamespace())
    status = sdk_compat.dynamic_tool_status(server, runtime=runtime)
    assert status["available"] is False
    assert any("_tools" in reason for reason in status["reasons"])
    with pytest.raises(sdk_compat.SdkCompatibilityError) as error:
        sdk_compat.register_dynamic_tool(
            server,
            name="x",
            fn=lambda: {},
            description="x",
            parameters={"type": "object"},
            runtime=runtime,
        )
    assert "_tools map" in str(error.value).lower()


def test_imported_arg_model_keeps_alias_and_extra_fields() -> None:
    model = _imported_arg_model(
        "demo",
        {
            "type": "object",
            "properties": {"x-custom": {"type": "string"}, "text": {"type": "string"}},
            "required": ["x-custom"],
            "additionalProperties": True,
        },
    )
    dumped = model.model_validate({"x-custom": "ok", "text": "t", "extra": 3}).model_dump_one_level()
    assert dumped["x-custom"] == "ok"
    assert dumped["extra"] == 3


def test_build_server_survives_missing_prompt_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace(root=tmp_path, read_only=True, kill_switch=False, write_allow=("app",))

    def fail_prompt(*args, **kwargs):
        raise sdk_compat.SdkCompatibilityError("simulated prompt failure")

    monkeypatch.setattr(sdk_compat, "register_prompt", fail_prompt)
    server = build_server(workspace)
    assert len(SUPPORTED_TOOLS) == 64
    assert set(SUPPORTED_TOOLS).issubset(server._tool_manager._tools)
    tool = server._tool_manager.get_tool("bridge_capabilities")
    assert tool is not None
    payload = asyncio.run(tool.fn())
    assert payload["ok"] is True
    assert payload["prompts"] == []
    assert any("simulated prompt failure" in error for error in payload["sdk"]["errors"])


def test_build_server_reports_missing_sdk_server_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace(root=tmp_path, read_only=True, kill_switch=False, write_allow=("app",))
    monkeypatch.setattr(server_module, "_MCPServer", None)
    with pytest.raises(BridgeError) as error:
        build_server(workspace)
    assert error.value.code == "SDK_UNSUPPORTED"
    assert "server class is unavailable" in error.value.message
