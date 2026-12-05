"""Independently removable read-only adapter for local LM Studio."""

from __future__ import annotations

from typing import Any

from bridge.audit import get_audit_logger, redact_text
from bridge.policy import (
    ALLOWLISTED_SERVICES,
    BridgeConfig,
    bounded_http_get_json,
    utc_now_iso,
)

MAX_INVENTORY_MODELS = 100

ADAPTER_METADATA = {
    "service_id": "lm-studio",
    "owner": ALLOWLISTED_SERVICES["lm-studio"].owner,
    "permission_scope": ALLOWLISTED_SERVICES["lm-studio"].permission_scope,
    "read_only": True,
}


def _optional_int(value: Any) -> int | None:
    """Return value if it is an int (excluding bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None

_SIMULATED_HEALTH_MODELS = [
    {"id": "simulated-qwen-local", "object": "model", "owned_by": "simulated"}
]
_SIMULATED_INVENTORY_MODELS = [
    {
        "id": "simulated-qwen-local",
        "type": "llm",
        "publisher": "simulated",
        "arch": "qwen",
        "quantization": "Q4_K_M",
        "state": "loaded",
        "max_context_length": 32768,
        "loaded_context_length": 8192,
        "capabilities": ["tool_use"],
    }
]


class LMStudioAdapter:
    """Read-only adapter for LM Studio health and model inventory."""

    service_id = "lm-studio"

    def __init__(self, config: BridgeConfig) -> None:
        self._config = config
        self._spec = ALLOWLISTED_SERVICES[self.service_id]
        self._audit = get_audit_logger()

    async def check_health(self) -> dict[str, Any]:
        """Query LM Studio /v1/models (or explicit simulated fixture) for service health."""
        observed_at = utc_now_iso()
        if self._config.mode == "simulated":
            result = {
                "service_id": self.service_id,
                "status": "healthy",
                "source": "simulated:lm-studio",
                "observed_at": observed_at,
                "latency_ms": 0.0,
                "simulated": True,
                "model_count": len(_SIMULATED_HEALTH_MODELS),
                "error": None,
            }
            self._audit.record(
                "adapter.lm_studio.health",
                outcome="simulated",
                details={"service_id": self.service_id, "status": "healthy"},
            )
            return result

        url = f"{self._config.lm_studio_base_url}{self._spec.health_path}"
        http_res = await bounded_http_get_json(
            url,
            timeout_seconds=self._config.timeout_seconds,
            max_bytes=self._config.max_bytes,
        )

        if http_res.status != "healthy" or http_res.payload is None:
            result = {
                "service_id": self.service_id,
                "status": http_res.status,
                "source": url,
                "observed_at": observed_at,
                "latency_ms": http_res.latency_ms,
                "simulated": False,
                "model_count": None,
                "error": redact_text(http_res.error or "Service unavailable"),
            }
            self._audit.record(
                "adapter.lm_studio.health",
                outcome=http_res.status,
                details={
                    "service_id": self.service_id,
                    "latency_ms": http_res.latency_ms,
                    "error": result["error"],
                },
            )
            return result

        data_field = http_res.payload.get("data")
        if not isinstance(data_field, list):
            result = {
                "service_id": self.service_id,
                "status": "malformed",
                "source": url,
                "observed_at": observed_at,
                "latency_ms": http_res.latency_ms,
                "simulated": False,
                "model_count": None,
                "error": "Malformed /v1/models response: missing list 'data'",
            }
            self._audit.record(
                "adapter.lm_studio.health",
                outcome="malformed",
                details={"service_id": self.service_id, "error": result["error"]},
            )
            return result

        result = {
            "service_id": self.service_id,
            "status": "healthy",
            "source": url,
            "observed_at": observed_at,
            "latency_ms": http_res.latency_ms,
            "simulated": False,
            "model_count": len(data_field),
            "error": None,
        }
        self._audit.record(
            "adapter.lm_studio.health",
            outcome="healthy",
            details={
                "service_id": self.service_id,
                "latency_ms": http_res.latency_ms,
                "model_count": len(data_field),
            },
        )
        return result

    async def get_model_inventory(self) -> dict[str, Any]:
        """Query LM Studio /api/v0/models for available and loaded model inventory."""
        observed_at = utc_now_iso()
        if self._config.mode == "simulated":
            loaded = [m for m in _SIMULATED_INVENTORY_MODELS if m.get("state") == "loaded"]
            self._audit.record(
                "adapter.lm_studio.models",
                outcome="simulated",
                details={
                    "service_id": self.service_id,
                    "total_count": len(_SIMULATED_INVENTORY_MODELS),
                    "loaded_count": len(loaded),
                },
            )
            return {
                "service_id": self.service_id,
                "status": "healthy",
                "source": "simulated:lm-studio",
                "observed_at": observed_at,
                "latency_ms": 0.0,
                "simulated": True,
                "untrusted_data": True,
                "loaded_models": loaded,
                "available_models": _SIMULATED_INVENTORY_MODELS,
                "loaded_count": len(loaded),
                "total_count": len(_SIMULATED_INVENTORY_MODELS),
                "raw_total_count": len(_SIMULATED_INVENTORY_MODELS),
                "truncated": False,
                "error": None,
            }

        url = f"{self._config.lm_studio_base_url}{self._spec.models_path}"
        http_res = await bounded_http_get_json(
            url,
            timeout_seconds=self._config.timeout_seconds,
            max_bytes=self._config.max_bytes,
        )

        if http_res.status != "healthy" or http_res.payload is None:
            error_msg = redact_text(http_res.error or "Service unavailable")
            self._audit.record(
                "adapter.lm_studio.models",
                outcome=http_res.status,
                details={"service_id": self.service_id, "error": error_msg},
            )
            return {
                "service_id": self.service_id,
                "status": http_res.status,
                "source": url,
                "observed_at": observed_at,
                "latency_ms": http_res.latency_ms,
                "simulated": False,
                "untrusted_data": True,
                "loaded_models": [],
                "available_models": [],
                "loaded_count": 0,
                "total_count": 0,
                "raw_total_count": 0,
                "truncated": False,
                "error": error_msg,
            }

        raw_models = http_res.payload.get("data")
        if not isinstance(raw_models, list):
            error_msg = "Malformed /api/v0/models response: missing list 'data'"
            self._audit.record(
                "adapter.lm_studio.models",
                outcome="malformed",
                details={"service_id": self.service_id, "error": error_msg},
            )
            return {
                "service_id": self.service_id,
                "status": "malformed",
                "source": url,
                "observed_at": observed_at,
                "latency_ms": http_res.latency_ms,
                "simulated": False,
                "untrusted_data": True,
                "loaded_models": [],
                "available_models": [],
                "loaded_count": 0,
                "total_count": 0,
                "raw_total_count": 0,
                "truncated": False,
                "error": error_msg,
            }

        sanitized: list[dict[str, Any]] = []
        for item in raw_models[:MAX_INVENTORY_MODELS]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            caps_raw = item.get("capabilities")
            caps = [
                redact_text(str(c)[:32])
                for c in (caps_raw if isinstance(caps_raw, list) else [])
                if isinstance(c, str)
            ][:16]
            sanitized.append(
                {
                    "id": redact_text(item["id"][:200]),
                    "type": redact_text(str(item.get("type", "unknown"))[:32]),
                    "publisher": redact_text(str(item.get("publisher", ""))[:100]),
                    "arch": redact_text(str(item.get("arch", ""))[:64]),
                    "quantization": redact_text(str(item.get("quantization", ""))[:32]),
                    "state": redact_text(str(item.get("state", "unknown"))[:32]),
                    "max_context_length": _optional_int(item.get("max_context_length")),
                    "loaded_context_length": _optional_int(item.get("loaded_context_length")),
                    "capabilities": caps,
                }
            )

        raw_total = len(raw_models)
        truncated = raw_total > MAX_INVENTORY_MODELS
        loaded = [m for m in sanitized if m["state"] == "loaded"]
        self._audit.record(
            "adapter.lm_studio.models",
            outcome="healthy",
            details={
                "service_id": self.service_id,
                "total_count": len(sanitized),
                "raw_total_count": raw_total,
                "truncated": truncated,
                "loaded_count": len(loaded),
            },
        )
        return {
            "service_id": self.service_id,
            "status": "healthy",
            "source": url,
            "observed_at": observed_at,
            "latency_ms": http_res.latency_ms,
            "simulated": False,
            "untrusted_data": True,
            "loaded_models": loaded,
            "available_models": sanitized,
            "loaded_count": len(loaded),
            "total_count": len(sanitized),
            "raw_total_count": raw_total,
            "truncated": truncated,
            "error": None,
        }
