"""Capability-checked adapter around MCP SDK version differences.

The bridge supports the tested MCP Python SDK 2.x surface, with a narrow
fallback for older FastMCP names. Dynamic imported tools need a few SDK
building blocks that are not all public API, so this module resolves and checks
them in one place. When a required shape is missing, callers get a clear
``SdkCompatibilityError`` and native tools keep working.
"""

from __future__ import annotations

import copy
import importlib
import importlib.metadata
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

_SERVER_CANDIDATES = (
    ("mcp.server.mcpserver", "MCPServer"),
    ("mcp.server.fastmcp", "FastMCP"),
)
_ANNOTATIONS_CANDIDATES = (("mcp.types", "ToolAnnotations"),)
_TOOL_CANDIDATES = (
    ("mcp.server.mcpserver.tools.base", "Tool"),
    ("mcp.server.fastmcp.tools.base", "Tool"),
)
_FUNC_METADATA_CANDIDATES = (
    ("mcp.server.mcpserver.utilities.func_metadata", "FuncMetadata"),
    ("mcp.server.fastmcp.utilities.func_metadata", "FuncMetadata"),
)
_ARG_MODEL_CANDIDATES = (
    ("mcp.server.mcpserver.utilities.func_metadata", "ArgModelBase"),
    ("mcp.server.fastmcp.utilities.func_metadata", "ArgModelBase"),
)


class SdkCompatibilityError(RuntimeError):
    """Raised when the installed MCP SDK lacks a shape the bridge needs."""


@dataclass(frozen=True)
class SdkRuntime:
    """Resolved MCP SDK pieces and any import diagnostics."""

    version: str
    server_api: str | None
    server_class: Any | None
    tool_annotations_cls: Any | None = None
    tool_cls: Any | None = None
    func_metadata_cls: Any | None = None
    arg_model_base: Any | None = None
    errors: tuple[str, ...] = field(default_factory=tuple)


def resolve_symbol(candidates: Sequence[tuple[str, str]]) -> tuple[Any | None, str | None]:
    """Return the first importable attribute from candidate (module, attr) pairs."""
    errors: list[str] = []
    for module_name, attr in candidates:
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - keep looking for fallback path
            errors.append(f"{module_name}.{attr}: {type(exc).__name__}")
            continue
        value = getattr(module, attr, None)
        if value is not None:
            return value, None
        errors.append(f"{module_name}.{attr}: missing")
    return None, "; ".join(errors) or "no candidates"


def _sdk_version() -> str:
    try:
        return importlib.metadata.version("mcp")
    except Exception:  # noqa: BLE001 - package metadata is optional diagnostics
        return "unknown"


def detect_sdk() -> SdkRuntime:
    """Resolve the installed SDK pieces and record missing imports."""
    errors: list[str] = []
    server_cls, server_err = resolve_symbol(_SERVER_CANDIDATES)
    if server_cls is None:
        errors.append(f"server class unavailable ({server_err})")
        server_api = None
    else:
        server_api = "FastMCP" if getattr(server_cls, "__name__", "") == "FastMCP" else "MCPServer"
    annotations_cls, _ = resolve_symbol(_ANNOTATIONS_CANDIDATES)
    tool_cls, tool_err = resolve_symbol(_TOOL_CANDIDATES)
    if tool_cls is None:
        errors.append(f"Tool class unavailable ({tool_err})")
    metadata_cls, metadata_err = resolve_symbol(_FUNC_METADATA_CANDIDATES)
    if metadata_cls is None:
        errors.append(f"FuncMetadata unavailable ({metadata_err})")
    arg_base, arg_err = resolve_symbol(_ARG_MODEL_CANDIDATES)
    if arg_base is None:
        errors.append(f"ArgModelBase unavailable ({arg_err})")
    return SdkRuntime(
        version=_sdk_version(),
        server_api=server_api,
        server_class=server_cls,
        tool_annotations_cls=annotations_cls,
        tool_cls=tool_cls,
        func_metadata_cls=metadata_cls,
        arg_model_base=arg_base,
        errors=tuple(errors),
    )


_RUNTIME = detect_sdk()


def get_runtime() -> SdkRuntime:
    """Return the resolved runtime for the installed SDK."""
    return _RUNTIME


def _tool_manager_map(server: Any) -> dict[str, Any] | None:
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        return None
    tools = getattr(manager, "_tools", None)
    return tools if isinstance(tools, dict) else None


def _has_tool_manager_api(server: Any) -> bool:
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        return False
    return all(callable(getattr(manager, name, None)) for name in ("get_tool", "remove_tool", "list_tools"))


def dynamic_tool_status(server: Any | None = None, runtime: SdkRuntime | None = None) -> dict[str, Any]:
    """Report whether dynamic imported tools can be exposed."""
    runtime = runtime or _RUNTIME
    missing = [
        name
        for name, value in (
            ("Tool", runtime.tool_cls),
            ("FuncMetadata", runtime.func_metadata_cls),
            ("ArgModelBase", runtime.arg_model_base),
        )
        if value is None
    ]
    reasons: list[str] = []
    if missing:
        reasons.append("missing SDK components: " + ", ".join(missing))
    if server is not None:
        if getattr(server, "_tool_manager", None) is None:
            reasons.append("server has no _tool_manager")
            map_available = None
        else:
            map_available = _tool_manager_map(server) is not None
            if map_available is False:
                reasons.append("tool manager has no _tools map")
    else:
        map_available = None
    return {
        "available": not reasons,
        "tool_manager_map": map_available,
        "tool_manager_api": _has_tool_manager_api(server) if server is not None else None,
        "reasons": reasons,
    }


def prompt_support(server: Any) -> bool:
    """True when the server exposes the MCP prompt decorator."""
    return callable(getattr(server, "prompt", None))


def diagnostics(server: Any | None = None, runtime: SdkRuntime | None = None) -> dict[str, Any]:
    """Return JSON-safe SDK compatibility details for health/capability reports."""
    runtime = runtime or _RUNTIME
    status = dynamic_tool_status(server, runtime)
    return {
        "version": runtime.version,
        "server_api": runtime.server_api,
        "server_class": getattr(runtime.server_class, "__name__", None),
        "imports": {
            "Tool": runtime.tool_cls is not None,
            "FuncMetadata": runtime.func_metadata_cls is not None,
            "ArgModelBase": runtime.arg_model_base is not None,
            "ToolAnnotations": runtime.tool_annotations_cls is not None,
        },
        "dynamic_tools": status,
        "prompts": {
            "available": prompt_support(server) if server is not None else None,
        },
        "errors": list(runtime.errors),
    }


def make_tool_annotations(
    *,
    read_only: bool,
    runtime: SdkRuntime | None = None,
) -> Any | None:
    """Build SDK tool annotations when the annotation class is available."""
    runtime = runtime or _RUNTIME
    cls = runtime.tool_annotations_cls
    if cls is None:
        return None
    try:
        return cls(
            read_only_hint=read_only,
            destructive_hint=not read_only,
            idempotent_hint=read_only,
            open_world_hint=False,
        )
    except TypeError:
        return None


def build_imported_arg_model(
    tool_name: str,
    schema: dict[str, Any],
    *,
    runtime: SdkRuntime | None = None,
) -> Any:
    """Create a permissive pydantic argument model for an imported tool schema."""
    runtime = runtime or _RUNTIME
    arg_base = runtime.arg_model_base
    if arg_base is None:
        raise SdkCompatibilityError(
            "MCP SDK ArgModelBase is unavailable; dynamic imported tools cannot be exposed. "
            f"SDK diagnostics: {list(runtime.errors) or ['unknown shape']}"
        )
    from pydantic import ConfigDict, Field, create_model

    class _ImportedArgsBase(arg_base):  # type: ignore[misc, valid-type]
        model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

        def model_dump_one_level(self) -> dict[str, Any]:
            data = super().model_dump_one_level()
            for key in self.model_extra or {}:
                data[key] = getattr(self, key)
            return data

    raw_props = schema.get("properties") if isinstance(schema, dict) else {}
    props = raw_props if isinstance(raw_props, dict) else {}
    raw_required = schema.get("required") if isinstance(schema, dict) else None
    required = (
        {item for item in raw_required if isinstance(item, str)}
        if isinstance(raw_required, (list, tuple, set))
        else set()
    )
    fields: dict[str, Any] = {}
    used_names: set[str] = set()
    for index, key in enumerate(props):
        if not isinstance(key, str) or not key or key.startswith("__"):
            continue
        default = ... if key in required else None
        if key.isidentifier():
            field_name = key
            used_names.add(field_name)
            fields[field_name] = (Any, default)
            continue
        field_name = f"bridge_arg_{index}"
        suffix = 1
        while field_name in used_names or field_name in props:
            field_name = f"bridge_arg_{index}_{suffix}"
            suffix += 1
        used_names.add(field_name)
        fields[field_name] = (Any, Field(default=default, alias=key))
    safe_name = "ImportedToolArgs_" + "".join(ch if ch.isalnum() else "_" for ch in tool_name)
    return create_model(safe_name, __base__=_ImportedArgsBase, **fields)


def get_tool_schema(
    server: Any,
    name: str,
    *,
    runtime: SdkRuntime | None = None,
) -> dict[str, Any] | None:
    """Read a registered tool's input schema without depending on one SDK layout."""
    del runtime  # kept for a stable call signature
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        return None
    tool_obj = None
    getter = getattr(manager, "get_tool", None)
    if callable(getter):
        try:
            tool_obj = getter(name)
        except Exception:  # noqa: BLE001 - older managers may not track tools this way
            tool_obj = None
    if tool_obj is None:
        tools = getattr(manager, "_tools", None)
        if isinstance(tools, dict):
            tool_obj = tools.get(name)
    if tool_obj is None:
        return None
    parameters = getattr(tool_obj, "parameters", None)
    return copy.deepcopy(parameters) if isinstance(parameters, dict) else None


def remove_dynamic_tool(
    server: Any,
    name: str,
    *,
    runtime: SdkRuntime | None = None,
) -> bool:
    """Remove one registered tool through the best available manager API."""
    del runtime
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        return False
    remover = getattr(manager, "remove_tool", None)
    if callable(remover):
        try:
            remover(name)
            return True
        except Exception:  # noqa: BLE001 - fall back to the tool map
            pass
    tools = getattr(manager, "_tools", None)
    if isinstance(tools, dict) and name in tools:
        del tools[name]
        return True
    return False


def register_dynamic_tool(
    server: Any,
    *,
    name: str,
    fn: Callable[..., Any],
    description: str,
    parameters: dict[str, Any],
    annotations: Any | None = None,
    context_kwarg: str | None = None,
    runtime: SdkRuntime | None = None,
) -> Any:
    """Register an imported tool with an arbitrary JSON schema."""
    runtime = runtime or _RUNTIME
    status = dynamic_tool_status(server, runtime)
    if not status["available"]:
        details = "; ".join(status["reasons"]) or "unsupported SDK shape"
        raise SdkCompatibilityError(
            "MCP SDK cannot expose dynamic imported tools: "
            f"{details}. SDK {runtime.version} ({runtime.server_api or 'unknown API'}). "
            "Use the tested MCP SDK range or update sdk_compat.py."
        )
    model = build_imported_arg_model(name, parameters, runtime=runtime)
    try:
        metadata = runtime.func_metadata_cls(arg_model=model)  # type: ignore[misc]
        tool = runtime.tool_cls(
            fn=fn,
            name=name,
            description=description,
            parameters=copy.deepcopy(parameters),
            fn_metadata=metadata,
            is_async=inspect.iscoroutinefunction(fn),
            context_kwarg=context_kwarg,
            annotations=annotations,
        )
    except Exception as exc:  # noqa: BLE001 - surface incompatible constructor shape
        raise SdkCompatibilityError(
            f"MCP SDK dynamic Tool constructor is incompatible: {type(exc).__name__}: {exc}"
        ) from exc
    tools = _tool_manager_map(server)
    if tools is None:
        raise SdkCompatibilityError("MCP SDK tool manager does not expose a tool map")
    tools[name] = tool
    return tool


def register_prompt(
    server: Any,
    fn: Callable[..., Any],
    *,
    name: str,
    description: str,
) -> bool:
    """Register a prompt when supported; return False on older/minimal servers."""
    decorator = getattr(server, "prompt", None)
    if not callable(decorator):
        return False
    try:
        decorator(name=name, description=description)(fn)
    except Exception as exc:  # noqa: BLE001 - optional surface must not break tools
        raise SdkCompatibilityError(
            f"MCP SDK prompt registration failed: {type(exc).__name__}: {exc}"
        ) from exc
    return True


__all__ = [
    "SdkCompatibilityError",
    "SdkRuntime",
    "build_imported_arg_model",
    "detect_sdk",
    "diagnostics",
    "dynamic_tool_status",
    "get_runtime",
    "get_tool_schema",
    "make_tool_annotations",
    "prompt_support",
    "register_dynamic_tool",
    "register_prompt",
    "remove_dynamic_tool",
    "resolve_symbol",
]
