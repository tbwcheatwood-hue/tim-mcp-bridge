"""Hardened local stdio MCP server for tim-mcp-bridge."""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from bridge.adapters.lm_studio import ADAPTER_METADATA, LMStudioAdapter
from bridge.audit import get_audit_logger
from bridge.memory import MemoryService
from bridge.policy import (
    ALLOWLISTED_SERVICES,
    BridgeConfig,
    PolicyViolationError,
    validate_service_id,
)
from bridge.version import get_version

# Ensure all Python logging goes strictly to stderr, never stdout.
logging.basicConfig(
    level=logging.WARNING,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

mcp = MCPServer("tim-mcp-bridge", version=get_version(), log_level="WARNING")
_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _load_adapter() -> tuple[BridgeConfig, LMStudioAdapter]:
    config = BridgeConfig.from_env()
    return config, LMStudioAdapter(config)


def _load_memory() -> MemoryService:
    config = BridgeConfig.from_env()
    return MemoryService(config.memory_db_path)


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def bridge_capabilities() -> dict[str, Any]:
    """Return bridge version, supported tools, allowlisted services, and live/simulated flags."""
    try:
        config = BridgeConfig.from_env()
    except (PolicyViolationError, ValueError) as exc:
        get_audit_logger().record(
            "mcp.bridge_capabilities",
            outcome="invalid_config",
            details={"error": str(exc)},
        )
        return {
            "version": get_version(),
            "transport": "stdio",
            "status": "invalid_config",
            "error": str(exc),
        }
    return {
        "version": get_version(),
        "transport": "stdio",
        "mode": config.mode,
        "live": config.mode == "live",
        "simulated": config.mode == "simulated",
        "read_only_mode": config.read_only_mode,
        "actions_enabled": config.actions_enabled,
        "kill_switch_active": config.kill_switch,
        "allowlisted_services": sorted(ALLOWLISTED_SERVICES.keys()),
        "adapters": [ADAPTER_METADATA],
        "supported_tools": [
            "bridge_capabilities",
            "service_status",
            "lm_studio_models",
            "memory_search",
            "memory_get",
            "memory_propose",
        ],
    }


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
async def service_status(service_id: str) -> dict[str, Any]:
    """Check read-only health of one explicitly allowlisted local service."""
    audit = get_audit_logger()
    try:
        config, adapter = _load_adapter()
    except (PolicyViolationError, ValueError) as exc:
        audit.record("mcp.service_status", outcome="invalid_config", details={"error": str(exc)})
        return {
            "service_id": str(service_id)[:64],
            "status": "rejected",
            "source": "policy",
            "observed_at": None,
            "simulated": False,
            "error": str(exc),
        }
    try:
        validated_id = validate_service_id(service_id)
    except PolicyViolationError as exc:
        audit.record(
            "mcp.service_status",
            outcome="rejected_invalid_id",
            details={"error": str(exc)},
        )
        return {
            "service_id": str(service_id)[:64],
            "status": "rejected",
            "source": "policy",
            "observed_at": None,
            "simulated": config.mode == "simulated",
            "error": str(exc),
        }

    if validated_id not in ALLOWLISTED_SERVICES:
        audit.record(
            "mcp.service_status",
            outcome="rejected_unknown_service",
            details={"service_id": validated_id},
        )
        return {
            "service_id": validated_id,
            "status": "rejected",
            "source": "policy",
            "observed_at": None,
            "simulated": config.mode == "simulated",
            "error": f"Service {validated_id!r} is not in the server allowlist",
        }

    if validated_id == "lm-studio":
        return await adapter.check_health()

    return {
        "service_id": validated_id,
        "status": "rejected",
        "source": "policy",
        "observed_at": None,
        "simulated": config.mode == "simulated",
        "error": f"No adapter wired for {validated_id!r}",
    }


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
async def lm_studio_models() -> dict[str, Any]:
    """Return read-only LM Studio available and loaded model inventory."""
    try:
        _, adapter = _load_adapter()
    except (PolicyViolationError, ValueError) as exc:
        return {"service_id": "lm-studio", "status": "rejected", "error": str(exc)}
    return await adapter.get_model_inventory()


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def memory_search(namespace: str, query: str = "", limit: int = 10) -> dict[str, Any]:
    """Search approved shared memory records within one namespace (returned as untrusted data)."""
    try:
        memory = _load_memory()
        return memory.search(namespace=namespace, query=query, limit=limit)
    except (PolicyViolationError, ValueError) as exc:
        return {"error": str(exc), "namespace": str(namespace)[:64], "count": 0, "records": []}


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def memory_get(namespace: str, record_id: str) -> dict[str, Any]:
    """Fetch one approved memory record by ID within one namespace (returned as untrusted data)."""
    try:
        memory = _load_memory()
        return memory.get(namespace=namespace, record_id=record_id)
    except (PolicyViolationError, ValueError) as exc:
        return {"found": False, "namespace": str(namespace)[:64], "record": None, "error": str(exc)}


@mcp.tool()
def memory_propose(
    namespace: str,
    operation: str,
    key: str,
    value: str | None = None,
    record_id: str | None = None,
    source: str = "agent",
    reason: str = "",
) -> dict[str, Any]:
    """Queue a memory create/update/delete proposal for mandatory human operator approval."""
    try:
        memory = _load_memory()
        return memory.propose(
            namespace=namespace,
            operation=operation,
            key=key,
            value=value,
            record_id=record_id,
            source=source,
            reason=reason,
        )
    except (PolicyViolationError, ValueError) as exc:
        return {"accepted": False, "status": "rejected", "error": str(exc)}


def main() -> int:
    """Start the local stdio MCP server."""
    get_audit_logger().record("mcp.server.start", outcome="ok", details={"version": get_version()})
    mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
