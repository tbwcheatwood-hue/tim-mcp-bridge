"""Shared typed contracts for the standalone Tim MCP toolkit.

These types are the integration boundary between the native tool servers,
build runner, language adapters, tool registry and policy layer. Keep this
module dependency-free (standard library only) so every subsystem can import it
without pulling in the MCP SDK or any optional toolchain.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

BRIDGE_TOOL_PERMISSIONS = ("read", "write", "execute")


class Permission(str, Enum):
    """Permission class declared by a registry tool."""

    READ = "read"
    WRITE = "write"
    EXECUTE = "execute"


class Operation(str, Enum):
    """Typed build/check operations understood by the build runner."""

    LINT = "lint"
    FORMAT_CHECK = "format_check"
    TYPE_CHECK = "type_check"
    TEST = "test"
    BUILD = "build"
    PACKAGE = "package"
    PREVIEW = "preview"


class VerificationStatus(str, Enum):
    """Honest support level reported by a language/framework adapter."""

    VERIFIED = "verified"
    IMPLEMENTED_UNVERIFIED = "implemented_unverified"
    MISSING_TOOLCHAIN = "missing_toolchain"
    NOT_IMPLEMENTED = "not_implemented"


class HealthStatus(str, Enum):
    """Health of a native or imported tool/server."""

    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"
    SCHEMA_CHANGED = "schema_changed"
    MISSING_TOOLCHAIN = "missing_toolchain"


@dataclass
class ToolSpec:
    """One typed tool in the bridge registry (native or imported)."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[..., dict[str, Any]]
    permissions: tuple[Permission, ...] = (Permission.READ,)
    capabilities: tuple[str, ...] = ()
    source: str = "native"
    source_id: str = "native"
    original_name: str | None = None
    requires_approval: bool = False
    health: dict[str, Any] = field(default_factory=lambda: {"status": HealthStatus.OK.value})
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_handler: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "permissions": [p.value if isinstance(p, Permission) else str(p) for p in self.permissions],
            "capabilities": list(self.capabilities),
            "source": self.source,
            "source_id": self.source_id,
            "original_name": self.original_name,
            "requires_approval": self.requires_approval,
            "health": self.health,
            "metadata": self.metadata,
        }
        if include_handler:
            data["handler"] = self.handler
        return data


@dataclass
class Diagnostic:
    """Structured diagnostic normalized across toolchains."""

    severity: str = "error"
    message: str = ""
    path: str | None = None
    line: int | None = None
    column: int | None = None
    code: str | None = None
    source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Artifact:
    """One build/package artifact discovered after a run."""

    path: str
    kind: str = "file"
    exists: bool = False
    bytes: int | None = None
    sha256: str | None = None
    pattern: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ToolchainStatus:
    """Probe result for a toolchain used by an adapter."""

    name: str
    required: bool = True
    installed: bool = False
    version: str | None = None
    path: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BuildTask:
    """A typed, discovered build/check task. Nothing is executed by discovery."""

    task_id: str
    project: str
    adapter: str
    operation: str
    label: str
    argv: tuple[str, ...]
    cwd: str
    setup_argv: tuple[str, ...] = ()
    source: str = "adapter"
    trusted: bool = True
    downloads: bool = False
    requires_approval: bool = False
    timeout_seconds: int = 120
    artifacts: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    available: bool = True
    unavailable_reason: str | None = None
    variant: str = "default"
    target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["argv"] = list(self.argv)
        data["setup_argv"] = list(self.setup_argv)
        data["artifacts"] = list(self.artifacts)
        data["command"] = " ".join(_quote(a) for a in self.argv)
        data["setup_command"] = (
            " ".join(_quote(a) for a in self.setup_argv) if self.setup_argv else None
        )
        data["operation"] = self.operation.value if isinstance(self.operation, Operation) else str(self.operation)
        data["variant_id"] = self.variant
        return data


@dataclass
class ProjectInfo:
    """Detected project (including nested projects inside a workspace)."""

    path: str
    name: str
    adapters: list[str] = field(default_factory=list)
    ecosystems: list[str] = field(default_factory=list)
    verification: dict[str, str] = field(default_factory=dict)
    markers: list[str] = field(default_factory=list)
    nested: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class AdapterContract(Protocol):
    """Contract implemented by every language/framework adapter."""

    id: str
    name: str
    ecosystems: tuple[str, ...]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        """Return True when this adapter recognizes the project."""

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        """Probe installed toolchains without executing project code."""

    def supported_operations(self, project_dir: Path) -> tuple[str, ...]:
        """Return the typed operations this adapter can plan for the project."""

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        """Discover typed tasks from manifests without executing them."""

    def validate_task(self, project_dir: Path, task: BuildTask) -> list[str]:
        """Return validation error strings for a task plan (empty = valid)."""


def _quote(value: str) -> str:
    import shlex

    return shlex.quote(str(value))


__all__ = [
    "Artifact",
    "AdapterContract",
    "BRIDGE_TOOL_PERMISSIONS",
    "BuildTask",
    "Diagnostic",
    "HealthStatus",
    "Operation",
    "Permission",
    "ProjectInfo",
    "ToolchainStatus",
    "ToolSpec",
    "VerificationStatus",
]
