"""Typed tool registry for native bridge tools and operator-approved MCP imports.

The registry is the single source of truth for tool metadata, permissions and
health. Imported tools are namespaced away from native names, receive only the
permissions declared by the operator configuration, and pass through the same
workspace/read-only/approval rules as native write or execute tools.
"""

from __future__ import annotations

import copy
import re
import threading
from datetime import UTC, datetime
from typing import Any, Callable, Iterable

from .contracts import HealthStatus, Permission, ToolSpec
from .workspace import BridgeError, Workspace

_SAFE_IDENTIFIER = re.compile(r"[^A-Za-z0-9_-]+")
_PATH_ARG_KEYS = frozenset(
    {
        "path",
        "paths",
        "file",
        "files",
        "file_path",
        "filepath",
        "filename",
        "file_name",
        "directory",
        "directories",
        "dir",
        "folder",
        "folders",
        "project",
        "root",
        "target",
        "targets",
        "target_path",
        "destination",
        "dest",
        "output",
        "output_path",
        "output_dir",
        "source_path",
        "src_path",
        "save_path",
        "cwd",
        "workdir",
        "working_dir",
    }
)
_PATH_ARG_SUFFIXES = (
    "_path",
    "_paths",
    "_file",
    "_files",
    "_dir",
    "_directory",
    "_folder",
    "_root",
    "_target",
    "_dest",
    "_destination",
    "_output",
    "_cwd",
)


def _is_path_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.strip().lower().replace("-", "_")
    return normalized in _PATH_ARG_KEYS or normalized.endswith(_PATH_ARG_SUFFIXES)
_BLOCKING_HEALTH = {
    HealthStatus.UNAVAILABLE.value: "IMPORT_UNAVAILABLE",
    HealthStatus.SCHEMA_CHANGED.value: "IMPORT_SCHEMA_CHANGED",
    HealthStatus.DISABLED.value: "IMPORT_DISABLED",
}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sanitize_identifier(value: str) -> str:
    cleaned = _SAFE_IDENTIFIER.sub("_", str(value or "").strip()).strip("_")
    return cleaned[:64] or "tool"


def _coerce_permissions(values: Iterable[Any] | None) -> tuple[Permission, ...]:
    if values is None:
        result: list[Permission] = []
    elif isinstance(values, (str, Permission)):
        result = [values]  # type: ignore[list-item]
    else:
        result = list(values)
    if not result:
        return (Permission.READ,)
    permissions: list[Permission] = []
    for item in result:
        if isinstance(item, Permission):
            permission = item
        else:
            text = str(item).strip().lower()
            try:
                permission = Permission(text)
            except ValueError as exc:
                raise BridgeError(
                    f"invalid permission {item!r}; expected read, write or execute",
                    "INVALID_PERMISSION",
                ) from exc
        if permission not in permissions:
            permissions.append(permission)
    return tuple(permissions)


def _is_write_permission(permissions: Iterable[Permission]) -> bool:
    return any(p in (Permission.WRITE, Permission.EXECUTE) for p in permissions)


def _copy_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    copied = copy.deepcopy(schema)
    copied.setdefault("type", "object")
    if copied.get("type") == "object" and "properties" not in copied:
        copied["properties"] = {}
    return copied


def validate_arguments(schema: dict[str, Any] | None, arguments: Any, *, tool: str = "tool") -> dict[str, Any]:
    """Basic, dependency-free JSON-schema validation for tool arguments.

    Supports object required/properties/additionalProperties, primitive and
    array types, enums and nested object/array items. It is intentionally
    conservative: unknown keys are rejected when ``additionalProperties`` is
    explicitly false, and typed keys are checked before a handler runs.
    """
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise BridgeError(f"{tool}: arguments must be an object", "INVALID_ARGUMENT")
    schema = schema if isinstance(schema, dict) else {}
    if schema.get("type") not in (None, "object"):
        raise BridgeError(f"{tool}: tool input schema must describe an object", "INVALID_SCHEMA")
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    missing = [str(item) for item in required if item not in arguments]
    if missing:
        raise BridgeError(
            f"{tool}: missing required argument(s): {', '.join(missing)}",
            "INVALID_ARGUMENT",
        )
    if schema.get("additionalProperties") is False:
        extra = sorted(key for key in arguments if key not in properties)
        if extra:
            raise BridgeError(
                f"{tool}: unexpected argument(s): {', '.join(extra)}",
                "INVALID_ARGUMENT",
            )
    for key, value in arguments.items():
        spec = properties.get(key)
        if not isinstance(spec, dict):
            continue
        _validate_value(value, spec, tool=tool, where=key)
    return dict(arguments)


def _validate_value(value: Any, spec: dict[str, Any], *, tool: str, where: str) -> None:
    if value is None:
        if spec.get("type") == "null" or "null" in (spec.get("type") if isinstance(spec.get("type"), list) else []):
            return
        if spec.get("nullable") is True:
            return
        # Optional schema that doesn't explicitly type null; reject only if required by caller.
        if "anyOf" not in spec and "oneOf" not in spec:
            raise BridgeError(f"{tool}: {where} must not be null", "INVALID_ARGUMENT")
    enum = spec.get("enum")
    if isinstance(enum, list) and value not in enum:
        raise BridgeError(f"{tool}: {where} must be one of {enum!r}", "INVALID_ARGUMENT")
    expected = spec.get("type")
    if isinstance(expected, list):
        ok = any(_matches_type(value, str(item)) for item in expected)
    elif isinstance(expected, str):
        ok = _matches_type(value, expected)
    else:
        ok = True
    if not ok:
        raise BridgeError(
            f"{tool}: {where} must be of type {expected!r}",
            "INVALID_ARGUMENT",
        )
    if isinstance(value, dict):
        nested = spec.get("properties") if isinstance(spec.get("properties"), dict) else {}
        if spec.get("additionalProperties") is False:
            extra = sorted(k for k in value if k not in nested)
            if extra:
                raise BridgeError(
                    f"{tool}: {where} has unexpected key(s): {', '.join(extra)}",
                    "INVALID_ARGUMENT",
                )
        for key, child in value.items():
            child_spec = nested.get(key)
            if isinstance(child_spec, dict):
                _validate_value(child, child_spec, tool=tool, where=f"{where}.{key}")
    if isinstance(value, list) and isinstance(spec.get("items"), dict):
        for index, item in enumerate(value):
            _validate_value(item, spec["items"], tool=tool, where=f"{where}[{index}]")


def _matches_type(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    if name == "null":
        return value is None
    return True


class ToolRegistry:
    """One typed registry for native tools and approved MCP imports."""

    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self._tools: dict[str, ToolSpec] = {}
        self._lock = threading.RLock()
        self._operator_authority: object | None = None

    # -- registration --------------------------------------------------------
    def register(self, spec: ToolSpec) -> ToolSpec:
        """Register a native tool. Native names can never be overwritten."""
        if not isinstance(spec, ToolSpec):
            raise BridgeError("registry.register expects a ToolSpec", "INVALID_TOOL_SPEC")
        name = str(spec.name or "").strip()
        if not name:
            raise BridgeError("tool name is required", "INVALID_TOOL_SPEC")
        permissions = _coerce_permissions(spec.permissions)
        source = str(spec.source or "native")
        if source != "native":
            raise BridgeError(
                "imported tools must use register_imported()",
                "INVALID_TOOL_SPEC",
            )
        with self._lock:
            if name in self._tools:
                raise BridgeError(
                    f"tool {name!r} is already registered; native names are reserved",
                    "TOOL_EXISTS",
                )
            normalized = ToolSpec(
                name=name,
                description=str(spec.description or ""),
                input_schema=_copy_schema(spec.input_schema),
                handler=spec.handler,
                permissions=permissions,
                capabilities=tuple(spec.capabilities),
                source="native",
                source_id="native",
                original_name=None,
                requires_approval=_is_write_permission(permissions),
                health=copy.deepcopy(spec.health) if isinstance(spec.health, dict) else {"status": HealthStatus.OK.value},
                metadata=copy.deepcopy(spec.metadata) if isinstance(spec.metadata, dict) else {},
            )
            normalized.health.setdefault("status", HealthStatus.OK.value)
            self._tools[name] = normalized
            return normalized

    def register_native(self, spec: ToolSpec) -> ToolSpec:
        return self.register(spec)

    def register_imported(
        self,
        server_id: str,
        original_name: str,
        description: str,
        input_schema: dict[str, Any] | None,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        permissions: Iterable[Any] | None = None,
        capabilities: Iterable[str] = (),
        health: dict[str, Any] | None = None,
        schema_hash: str | None = None,
    ) -> ToolSpec:
        """Register one operator-approved imported MCP tool with collision safety."""
        if not callable(handler):
            raise BridgeError("imported tool handler must be callable", "INVALID_TOOL_SPEC")
        server = _sanitize_identifier(server_id)
        original = str(original_name or "").strip()
        if not original:
            raise BridgeError("imported tool name is required", "INVALID_TOOL_SPEC")
        coerced = _coerce_permissions(permissions)
        requires_approval = _is_write_permission(coerced)
        schema = _copy_schema(input_schema)
        if requires_approval and "approve" not in (schema.get("properties") or {}):
            schema.setdefault("properties", {})["approve"] = {
                "type": "boolean",
                "description": "Bridge approval for an imported write/execute tool (not forwarded).",
            }
        with self._lock:
            # Refreshes update the same source tool in place and keep its name.
            existing: ToolSpec | None = None
            for candidate in self._tools.values():
                if candidate.source == "imported" and candidate.source_id == server_id and candidate.original_name == original:
                    existing = candidate
                    break
            if existing is not None:
                name = existing.name
                conflict_resolved = bool(existing.metadata.get("conflict_resolved", False))
                requested_name = str(existing.metadata.get("requested_name") or name)
            else:
                base = f"mcp_{_sanitize_identifier(server_id)}__{_sanitize_identifier(original_name)}"
                requested_name = base
                name = base
                suffix = 1
                while name in self._tools:
                    suffix += 1
                    name = f"{base}__{suffix}"
                conflict_resolved = name != requested_name
            state = copy.deepcopy(health) if isinstance(health, dict) else {"status": HealthStatus.OK.value}
            state.setdefault("status", HealthStatus.OK.value)
            metadata = {
                "requested_name": requested_name,
                "conflict_resolved": conflict_resolved,
                "schema_hash": schema_hash,
            }

            def wrapped(**kwargs: Any) -> dict[str, Any]:
                return handler(dict(kwargs))

            spec = ToolSpec(
                name=name,
                description=str(description or ""),
                input_schema=schema,
                handler=wrapped,
                permissions=coerced,
                capabilities=tuple(capabilities),
                source="imported",
                source_id=server_id,
                original_name=original,
                requires_approval=requires_approval,
                health=state,
                metadata=metadata,
            )
            self._tools[name] = spec
            return spec

    def remove_source(self, server_id: str) -> list[str]:
        """Remove every imported tool that came from ``server_id``."""
        with self._lock:
            names = [
                name
                for name, spec in self._tools.items()
                if spec.source == "imported" and spec.source_id == server_id
            ]
            for name in names:
                del self._tools[name]
            return sorted(names)

    def remove_tool(self, name: str) -> bool:
        with self._lock:
            spec = self._tools.get(name)
            if spec is None or spec.source == "native":
                return False
            del self._tools[name]
            return True

    def update_health(self, name: str, health: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            spec = self._tools.get(name)
            if spec is None:
                return None
            merged = dict(spec.health)
            merged.update(health)
            merged.setdefault("status", HealthStatus.OK.value)
            spec.health = merged
            return dict(merged)

    def update_source_health(self, server_id: str, health: dict[str, Any]) -> list[str]:
        with self._lock:
            updated: list[str] = []
            for name, spec in self._tools.items():
                if spec.source == "imported" and spec.source_id == server_id:
                    merged = dict(spec.health)
                    merged.update(health)
                    merged.setdefault("status", HealthStatus.OK.value)
                    spec.health = merged
                    updated.append(name)
            return sorted(updated)

    def find_imported(self, server_id: str, original_name: str) -> ToolSpec | None:
        with self._lock:
            for spec in self._tools.values():
                if spec.source == "imported" and spec.source_id == server_id and spec.original_name == original_name:
                    return spec
            return None

    # -- listing / inspection ------------------------------------------------
    def list_tools(self, include_schema: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            specs = [self._tools[name] for name in sorted(self._tools)]
        result: list[dict[str, Any]] = []
        for spec in specs:
            data = spec.to_dict()
            if not include_schema:
                data.pop("input_schema", None)
            data["requires_approval"] = bool(spec.requires_approval)
            data["write"] = _is_write_permission(spec.permissions)
            data["source"] = spec.source
            data["status"] = spec.health.get("status", HealthStatus.OK.value)
            result.append(data)
        return result

    def inspect(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            spec = self._tools.get(name)
            if spec is None:
                return None
            data = spec.to_dict()
            data["requires_approval"] = bool(spec.requires_approval)
            data["write"] = _is_write_permission(spec.permissions)
            data["status"] = spec.health.get("status", HealthStatus.OK.value)
            return data

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._tools)

    def get(self, name: str) -> ToolSpec | None:
        with self._lock:
            return self._tools.get(name)

    def __contains__(self, name: str) -> bool:
        with self._lock:
            return name in self._tools

    def __len__(self) -> int:
        with self._lock:
            return len(self._tools)

    # -- dispatch ------------------------------------------------------------
    def require_operator_authority(self, authority: object) -> None:
        if self._operator_authority is not None:
            raise RuntimeError("operator authority already configured")
        self._operator_authority = authority

    def prepare_call(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[ToolSpec, dict[str, Any]]:
        """Resolve and validate the exact command before authorization."""
        with self._lock:
            spec = self._tools.get(name)
            if spec is None:
                raise BridgeError(f"unknown tool: {name}", "TOOL_NOT_FOUND")
        status = str(spec.health.get("status", HealthStatus.OK.value))
        if status in _BLOCKING_HEALTH:
            raise BridgeError(
                f"{name}: tool is {status}",
                _BLOCKING_HEALTH[status],
            )
        return spec, validate_arguments(spec.input_schema, arguments, tool=name)

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        spec, args = self.prepare_call(name, arguments)
        return self.execute_prepared(spec, args)

    def execute_prepared(self, spec: ToolSpec, args: dict[str, Any], *, authority: object | None = None) -> dict[str, Any]:
        name = spec.name
        if spec.requires_approval and self._operator_authority is not None and authority is not self._operator_authority:
            raise BridgeError("operator confirmation is required", "APPROVAL_REQUIRED")
        if self.get(name) is not spec:
            raise BridgeError("command changed while awaiting approval", "TOOL_CHANGED")
        if spec.source == "imported":
            return self._call_imported(spec, args)
        try:
            result = spec.handler(**args)
        except BridgeError:
            raise
        except TypeError as exc:
            raise BridgeError(f"{name}: invalid arguments: {exc}", "INVALID_ARGUMENT") from exc
        if not isinstance(result, dict):
            raise BridgeError(f"{name}: handler did not return an object", "INVALID_RESULT")
        return result

    def _call_imported(self, spec: ToolSpec, arguments: dict[str, Any]) -> dict[str, Any]:
        assert spec.source_id is not None
        is_write = _is_write_permission(spec.permissions)
        cleaned = dict(arguments)
        approve = bool(cleaned.pop("approve", False))
        targets = self._validated_path_targets(cleaned)
        if is_write:
            self.ws._require_live(spec.name, write=True)
            if targets:
                for target in targets:
                    rel = target.relative_to(self.ws.root).parts
                    if not rel:
                        self.ws._audit(spec.name, "DENY", {"code": "WRITE_SCOPE", "source": "imported"})
                        raise BridgeError(
                            "refusing to write the workspace root",
                            "PATH_DENIED",
                        )
                    if self.ws.write_allow and rel[0] not in self.ws.write_allow:
                        self.ws._audit(
                            spec.name,
                            "DENY",
                            {"code": "WRITE_SCOPE", "path": str(rel[0]), "source": "imported"},
                        )
                        raise BridgeError(
                            "writes are limited to: " + ", ".join(self.ws.write_allow),
                            "WRITE_SCOPE",
                        )
            target_label = (
                self.ws.relative(targets[0]) if targets else f"import:{spec.source_id}:{spec.original_name}"
            )
            self.ws._require_approval(spec.name, approve, target_label)
        else:
            self.ws._require_live(spec.name, write=False)
        try:
            result = spec.handler(**cleaned)
        except BridgeError as exc:
            self._record_failure(spec, exc.code)
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a structured tool error
            self._record_failure(spec, "IMPORT_ERROR")
            raise BridgeError(
                f"{spec.name}: imported tool failed: {exc.__class__.__name__}",
                "IMPORT_ERROR",
            ) from exc
        if not isinstance(result, dict):
            self._record_failure(spec, "INVALID_RESULT")
            raise BridgeError(f"{spec.name}: imported handler returned a non-object", "INVALID_RESULT")
        if spec.health.get("status") == HealthStatus.DEGRADED.value:
            health = dict(spec.health)
            health["status"] = HealthStatus.OK.value
            health["last_error"] = None
            spec.health = health
        else:
            spec.health.setdefault("last_success_at", _utc_now())
        if not is_write:
            self.ws._audit(
                spec.name,
                "ALLOW",
                {
                    "source": "imported",
                    "server_id": spec.source_id,
                    "tool": spec.original_name,
                    "is_error": bool(result.get("is_error")),
                },
            )
        return result

    def _record_failure(self, spec: ToolSpec, code: str) -> None:
        self.ws._audit(
            spec.name,
            "DENY",
            {"code": code, "source": "imported", "server_id": spec.source_id},
        )
        health = dict(spec.health)
        failures = int(health.get("failure_count", 0) or 0) + 1
        health.update(
            {
                "status": HealthStatus.DEGRADED.value,
                "failure_count": failures,
                "last_error": code,
                "last_error_at": _utc_now(),
            }
        )
        spec.health = health

    def _validated_path_targets(self, arguments: dict[str, Any]) -> list[Any]:
        """Resolve common path argument keys under the workspace root."""
        targets: list[Any] = []
        seen: set[str] = set()

        def visit(value: Any) -> None:
            if isinstance(value, str):
                if not value.strip():
                    return
                resolved = self.ws.resolve(value)
                key = str(resolved)
                if key not in seen:
                    seen.add(key)
                    targets.append(resolved)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    visit(item)
            elif isinstance(value, dict):
                for nested_key, item in value.items():
                    if _is_path_key(nested_key):
                        visit(item)

        def scan(mapping: dict[str, Any]) -> None:
            for key, value in mapping.items():
                if _is_path_key(key):
                    visit(value)
                elif isinstance(value, dict):
                    scan(value)

        scan(arguments)
        return targets


__all__ = [
    "ToolRegistry",
    "validate_arguments",
]
