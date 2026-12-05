"""Server-side policy enforcement: allowlists, URL/ID validation, bounds, and HTTP safety."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_LM_STUDIO_URL = "http://127.0.0.1:1234"
DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_MAX_BYTES = 512 * 1024  # 512 KiB
MAX_ALLOWED_BYTES = 2 * 1024 * 1024  # 2 MiB
MIN_ALLOWED_BYTES = 256

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DISALLOWED_SUBSTRINGS = ("://", "/", "\\", "..", ";", "|", "&", "$", "`", "\n", "\r", "\x00")


class PolicyViolationError(ValueError):
    """Raised when an input violates server-side security policy."""


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp."""
    return datetime.now(UTC).isoformat()


def validate_service_id(service_id: Any) -> str:
    """Strictly validate service_id against allowlist identifier rules."""
    if not isinstance(service_id, str):
        raise PolicyViolationError("service_id must be a string")
    candidate = service_id.strip()
    if not candidate:
        raise PolicyViolationError("service_id must not be empty")
    for bad in DISALLOWED_SUBSTRINGS:
        if bad in candidate:
            raise PolicyViolationError("service_id contains prohibited characters")
    if not SERVICE_ID_RE.fullmatch(candidate):
        raise PolicyViolationError(
            "service_id must match ^[a-z0-9][a-z0-9_-]{0,63}$"
        )
    return candidate


def validate_loopback_url(url: str, *, allow_path: bool = False) -> str:
    """Ensure endpoint URL uses http(s) and points strictly to loopback."""
    if not isinstance(url, str) or not url.strip():
        raise PolicyViolationError("Endpoint URL must be a non-empty string")
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise PolicyViolationError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise PolicyViolationError("URLs must not embed credentials")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise PolicyViolationError(
            f"Non-loopback host {host!r} is prohibited by server policy"
        )
    if ".." in parsed.path.split("/"):
        raise PolicyViolationError("Endpoint URL path must not contain '..' segments")
    if not allow_path and parsed.path not in {"", "/"}:
        raise PolicyViolationError("Base endpoint URL must not include a path prefix")
    if parsed.query or parsed.fragment:
        raise PolicyViolationError("Base endpoint URL must not include query or fragment")
    return url.strip().rstrip("/")


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    norm = raw.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    raise PolicyViolationError(f"Invalid boolean value for {name}: {raw!r}")


@dataclass(frozen=True)
class ServiceSpec:
    """Allowlisted local service metadata."""

    service_id: str
    owner: str
    permission_scope: str
    health_path: str
    models_path: str


ALLOWLISTED_SERVICES: dict[str, ServiceSpec] = {
    "lm-studio": ServiceSpec(
        service_id="lm-studio",
        owner="local-inference",
        permission_scope="read-only:health,models",
        health_path="/v1/models",
        models_path="/api/v0/models",
    ),
}


@dataclass(frozen=True)
class BridgeConfig:
    """Validated runtime configuration for tim-mcp-bridge."""

    mode: str = "live"
    read_only_mode: bool = True
    actions_enabled: bool = False
    kill_switch: bool = False
    lm_studio_base_url: str = DEFAULT_LM_STUDIO_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_bytes: int = DEFAULT_MAX_BYTES
    memory_db_path: Path = Path("data/memory.db")
    audit_log_path: Path | None = None

    def __post_init__(self) -> None:
        if self.mode not in {"live", "simulated"}:
            raise PolicyViolationError(f"Invalid bridge mode: {self.mode!r}")
        object.__setattr__(
            self,
            "lm_studio_base_url",
            validate_loopback_url(self.lm_studio_base_url, allow_path=False),
        )
        if not (0.1 <= self.timeout_seconds <= 30.0):
            raise PolicyViolationError("timeout_seconds must be between 0.1 and 30.0")
        if not (MIN_ALLOWED_BYTES <= self.max_bytes <= MAX_ALLOWED_BYTES):
            raise PolicyViolationError(
                f"max_bytes must be between {MIN_ALLOWED_BYTES} and {MAX_ALLOWED_BYTES}"
            )

    @classmethod
    def from_env(cls, repo_root: Path | None = None) -> BridgeConfig:
        """Build a validated BridgeConfig from environment variables."""
        if repo_root is not None:
            data_root = repo_root / "data"
        else:
            candidate_root = Path(__file__).resolve().parents[2]
            if (candidate_root / "pyproject.toml").is_file():
                data_root = candidate_root / "data"
            else:
                xdg_data = os.environ.get("XDG_DATA_HOME")
                base_data = (
                    Path(xdg_data).expanduser()
                    if xdg_data
                    else (Path.home() / ".local" / "share")
                )
                data_root = base_data / "tim-mcp-bridge"

        mode = os.environ.get("BRIDGE_MODE", "live").strip().lower()
        read_only_mode = _parse_bool_env("BRIDGE_READ_ONLY", True)
        actions_enabled = _parse_bool_env("BRIDGE_ACTIONS_ENABLED", False)
        kill_switch = _parse_bool_env("BRIDGE_KILL_SWITCH", False)
        lm_url = os.environ.get("LM_STUDIO_ENDPOINT", DEFAULT_LM_STUDIO_URL)
        timeout = float(os.environ.get("BRIDGE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
        max_bytes = int(os.environ.get("BRIDGE_MAX_BYTES", DEFAULT_MAX_BYTES))
        db_raw = os.environ.get("BRIDGE_MEMORY_DB")
        db_path = Path(db_raw).expanduser() if db_raw else (data_root / "memory.db")
        audit_raw = os.environ.get("BRIDGE_AUDIT_LOG")
        audit_log_path = (
            Path(audit_raw).expanduser() if audit_raw else (db_path.parent / "audit.jsonl")
        )
        return cls(
            mode=mode,
            read_only_mode=read_only_mode,
            actions_enabled=actions_enabled,
            kill_switch=kill_switch,
            lm_studio_base_url=lm_url,
            timeout_seconds=timeout,
            max_bytes=max_bytes,
            memory_db_path=db_path,
            audit_log_path=audit_log_path,
        )


@dataclass(frozen=True)
class BoundedHttpResult:
    """Result of a bounded loopback HTTP GET JSON request."""

    status: str  # healthy | unauthorized | unreachable | malformed
    http_status: int | None
    latency_ms: float
    payload: dict[str, Any] | None
    error: str | None


async def bounded_http_get_json(
    url: str,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> BoundedHttpResult:
    """Perform a loopback-only HTTP GET expecting a bounded JSON object."""
    validate_loopback_url(url, allow_path=True)

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            async with client.stream("GET", url) as resp:
                latency_ms = round((time.monotonic() - started) * 1000.0, 2)
                if 300 <= resp.status_code < 400:
                    return BoundedHttpResult(
                        status="malformed",
                        http_status=resp.status_code,
                        latency_ms=latency_ms,
                        payload=None,
                        error=f"HTTP redirects are disallowed (HTTP {resp.status_code})",
                    )
                if resp.status_code in {401, 403}:
                    return BoundedHttpResult(
                        status="unauthorized",
                        http_status=resp.status_code,
                        latency_ms=latency_ms,
                        payload=None,
                        error=f"Unauthorized response (HTTP {resp.status_code})",
                    )
                if resp.status_code != 200:
                    return BoundedHttpResult(
                        status="unreachable",
                        http_status=resp.status_code,
                        latency_ms=latency_ms,
                        payload=None,
                        error=f"Unexpected HTTP status {resp.status_code}",
                    )

                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes(chunk_size=16384):
                    total += len(chunk)
                    if total > max_bytes:
                        return BoundedHttpResult(
                            status="malformed",
                            http_status=resp.status_code,
                            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                            payload=None,
                            error=f"Response exceeded max_bytes limit ({max_bytes} bytes)",
                        )
                    chunks.append(chunk)

                raw = b"".join(chunks)
                try:
                    decoded = raw.decode("utf-8")
                    data = json.loads(decoded)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    return BoundedHttpResult(
                        status="malformed",
                        http_status=resp.status_code,
                        latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                        payload=None,
                        error=f"Malformed JSON payload: {exc}",
                    )

                if not isinstance(data, dict):
                    return BoundedHttpResult(
                        status="malformed",
                        http_status=resp.status_code,
                        latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                        payload=None,
                        error="Expected top-level JSON object",
                    )

                return BoundedHttpResult(
                    status="healthy",
                    http_status=resp.status_code,
                    latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                    payload=data,
                    error=None,
                )
    except httpx.TimeoutException:
        return BoundedHttpResult(
            status="unreachable",
            http_status=None,
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            payload=None,
            error=f"Request timed out after {timeout_seconds}s",
        )
    except (httpx.RequestError, OSError) as exc:
        return BoundedHttpResult(
            status="unreachable",
            http_status=None,
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            payload=None,
            error=f"Connection failed: {type(exc).__name__}",
        )
