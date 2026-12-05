"""Pluggable adapter registry so service adapters remain independently removable."""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from bridge.policy import BridgeConfig, PolicyViolationError


class ServiceAdapter(Protocol):
    """Minimal read-only service adapter interface."""

    service_id: str

    async def check_health(self) -> dict[str, Any]:
        """Return bounded read-only service health status."""
        ...


@dataclass(frozen=True)
class AdapterEntry:
    """Registered adapter descriptor and factory."""

    service_id: str
    metadata: dict[str, Any]
    factory: Callable[[BridgeConfig], Any]
    tool_names: tuple[str, ...] = ()


class AdapterRegistry:
    """Thread-safe/immutable-style registry of active service adapters."""

    def __init__(self) -> None:
        self._entries: dict[str, AdapterEntry] = {}

    def register(self, entry: AdapterEntry) -> None:
        """Register an adapter descriptor keyed by service_id."""
        self._entries[entry.service_id] = entry

    def unregister(self, service_id: str) -> None:
        """Remove an adapter descriptor if present."""
        self._entries.pop(service_id, None)

    def get(self, service_id: str) -> AdapterEntry | None:
        """Return adapter entry for service_id, or None."""
        return self._entries.get(service_id)

    def has(self, service_id: str) -> bool:
        """Return True if service_id is registered."""
        return service_id in self._entries

    def service_ids(self) -> list[str]:
        """Return sorted list of registered service IDs."""
        return sorted(self._entries.keys())

    def list_metadata(self) -> list[dict[str, Any]]:
        """Return metadata dicts for all registered adapters."""
        return [dict(self._entries[sid].metadata) for sid in self.service_ids()]

    def tool_names(self) -> list[str]:
        """Return sorted adapter-specific tool names across registered adapters."""
        names: set[str] = set()
        for entry in self._entries.values():
            names.update(entry.tool_names)
        return sorted(names)

    def create_adapter(self, service_id: str, config: BridgeConfig) -> Any:
        """Instantiate the registered adapter for service_id."""
        entry = self._entries.get(service_id)
        if entry is None:
            raise PolicyViolationError(f"No adapter wired for {service_id!r}")
        return entry.factory(config)


def create_default_registry(*, disabled: set[str] | None = None) -> AdapterRegistry:
    """Build the default adapter registry, tolerating removed or disabled adapters."""
    disabled_ids = {s.strip().lower() for s in (disabled or set()) if s.strip()}
    env_disabled = os.environ.get("BRIDGE_DISABLED_ADAPTERS", "")
    for item in env_disabled.split(","):
        if item.strip():
            disabled_ids.add(item.strip().lower())

    registry = AdapterRegistry()
    if "lm-studio" not in disabled_ids:
        try:
            mod = importlib.import_module("bridge.adapters.lm_studio")
            registry.register(
                AdapterEntry(
                    service_id="lm-studio",
                    metadata=dict(mod.ADAPTER_METADATA),
                    factory=mod.LMStudioAdapter,
                    tool_names=("lm_studio_models",),
                )
            )
        except ModuleNotFoundError:
            pass
    return registry
