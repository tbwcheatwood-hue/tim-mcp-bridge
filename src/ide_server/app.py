"""FastAPI application for the local-first MCP IDE.

Binding is loopback-only (enforced by :mod:`ide_server.config` and again here by
a Host/Origin guard). Every response is tagged with an explicit ``mode`` of
``LIVE`` or ``SIMULATED`` — the backend never claims a result it did not obtain.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .actions import (
    ALLOWED_ACTIONS,
    TOOL_TIERS,
    WRITE_TIERS,
    ActionGate,
    authorize_tool_call,
    indirect_target_tool,
)
from .audit import ALLOWED_VERDICTS, AuditLog, utc_now_iso
from .bridge import ALLOWED_TOOLS, WRITE_TOOLS, MCPBridge
from .chat import ChatProxy
from .config import LOOPBACK_HOSTS, Settings, load_settings
from .db import Database
from .errors import IdeError, PolicyError, ValidationError
from .files import RepoFiles
from .memory import MemoryStore
from .security import loopback_hostname, redact_text


# ---------------------------------------------------------------------------
# Runtime policy state
# ---------------------------------------------------------------------------
@dataclass
class RuntimeState:
    read_only: bool = True
    kill_switch: bool = False
    started_at: str = field(default_factory=utc_now_iso)
    last_observed: str | None = None
    latencies: deque[float] = field(default_factory=lambda: deque(maxlen=50))
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "read_only": self.read_only,
                "kill_switch": self.kill_switch,
                "started_at": self.started_at,
                "last_observed": self.last_observed,
                "latencies": list(self.latencies),
            }

    def set(self, *, read_only: bool | None, kill_switch: bool | None) -> dict[str, Any]:
        with self.lock:
            if read_only is not None:
                self.read_only = bool(read_only)
            if kill_switch is not None:
                self.kill_switch = bool(kill_switch)
        return self.snapshot()

    def observe(self, latency_ms: float, observed_at: str) -> None:
        with self.lock:
            self.latencies.append(float(latency_ms))
            self.last_observed = observed_at


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------
class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StatePatch(StrictModel):
    read_only: bool | None = None
    kill_switch: bool | None = None


class FileWriteRequest(StrictModel):
    path: str
    content: str


class ToolCallRequest(StrictModel):
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class MemoryProposeRequest(StrictModel):
    operation: Literal["create", "update", "edit", "delete"]
    namespace: str
    key: str
    value: str | None = None
    target_id: str | None = None
    source: str = "mcp-ide-operator"
    reason: str = ""


class ActorRequest(StrictModel):
    actor: str = "operator"


class TokenRequest(StrictModel):
    action: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ExecuteRequest(StrictModel):
    token: str
    action: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class RevokeRequest(StrictModel):
    token: str
    action: str


class SelftestRequest(StrictModel):
    case: Literal["expired", "replay", "altered"]
    action: str = "speak_approved_text"
    arguments: dict[str, Any] = Field(default_factory=dict)


class ClientAuditRequest(StrictModel):
    actor: str = "User"
    action: str
    verdict: Literal["ALLOW", "DENY", "ERROR"] = "ALLOW"
    details: str | dict[str, Any] | None = None
    simulated: bool = False


class LmChatRequest(StrictModel):
    base_url: str | None = None
    model: str
    messages: list[dict[str, Any]]
    temperature: float = 0.2


class GeminiRequest(StrictModel):
    model: str
    messages: list[dict[str, Any]]
    system: str | None = None


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    db = Database(cfg.db_path)
    audit = AuditLog(db)
    memory = MemoryStore(db)
    gate = ActionGate(db, audit, ttl_seconds=cfg.action_ttl_seconds)
    files = RepoFiles(cfg)
    bridge = MCPBridge(cfg)
    chat = ChatProxy(cfg)
    runtime = RuntimeState(read_only=cfg.read_only, kill_switch=cfg.kill_switch)

    app = FastAPI(
        title="MCP IDE (local)",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.ide = {
        "settings": cfg,
        "db": db,
        "audit": audit,
        "memory": memory,
        "gate": gate,
        "files": files,
        "bridge": bridge,
        "chat": chat,
        "runtime": runtime,
    }

    # -- policy helpers -----------------------------------------------------
    def require_writable(action: str, actor: str = "operator") -> None:
        snap = runtime.snapshot()
        if snap["kill_switch"]:
            audit.record(
                actor=actor,
                action=action,
                verdict="DENY",
                details={"code": "KILL_SWITCH", "message": "Kill Switch engaged"},
            )
            raise PolicyError("Kill Switch is engaged; the write was blocked", "KILL_SWITCH", 423)
        if snap["read_only"]:
            audit.record(
                actor=actor,
                action=action,
                verdict="DENY",
                details={"code": "READ_ONLY", "message": "Read-Only Mode on"},
            )
            raise PolicyError("Read-Only Mode is on; the write was blocked", "READ_ONLY", 423)

    def require_memory_propose(actor: str = "operator") -> None:
        if cfg.memory_propose_enabled:
            return
        audit.record(
            actor=actor,
            action="memory.propose",
            verdict="DENY",
            details={
                "code": "MEMORY_PROPOSE_DISABLED",
                "message": "Memory proposal creation is disabled by default",
            },
        )
        raise PolicyError(
            "Memory proposal creation is disabled; start with "
            "BRIDGE_MEMORY_PROPOSE_ENABLED=true to allow queue-only proposals",
            "MEMORY_PROPOSE_DISABLED",
            423,
        )

    def require_chat() -> None:
        if runtime.snapshot()["kill_switch"]:
            audit.record(
                actor="operator",
                action="chat.request",
                verdict="DENY",
                details={"code": "KILL_SWITCH"},
            )
            raise PolicyError("Kill Switch is engaged; chat is halted", "KILL_SWITCH", 423)

    def record_failure(action: str, exc: IdeError, *, actor: str = "operator") -> None:
        audit.record(
            actor=actor,
            action=action,
            verdict="DENY" if exc.status < 500 else "ERROR",
            details={"code": exc.code, "message": exc.message},
        )

    # -- guards -------------------------------------------------------------
    @app.middleware("http")
    async def loopback_guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        hostname = loopback_hostname(request.headers.get("host", ""))
        if hostname not in LOOPBACK_HOSTS:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "HOST_NOT_ALLOWED",
                        "message": "this server only accepts loopback Host headers",
                    },
                    "mode": "LIVE",
                    "simulated": False,
                },
            )
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlsplit

                parsed = urlsplit(origin)
                if parsed.scheme not in {"http", "https"} or (
                    parsed.hostname or ""
                ).lower() not in LOOPBACK_HOSTS:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": {
                                "code": "CROSS_ORIGIN_BLOCKED",
                                "message": "cross-origin mutations are not allowed",
                            },
                            "mode": "LIVE",
                            "simulated": False,
                        },
                    )
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(IdeError)
    async def ide_error_handler(request: Request, exc: IdeError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {"code": exc.code, "message": exc.message},
                "mode": "LIVE",
                "simulated": False,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        field = ".".join(str(part) for part in first.get("loc", []) if part != "body")
        message = f"{field}: {first.get('msg', 'invalid request')}" if field else "invalid request"
        return JSONResponse(
            status_code=400,
            content={
                "error": {"code": "INVALID_REQUEST", "message": message},
                "mode": "LIVE",
                "simulated": False,
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {"code": "HTTP_ERROR", "message": str(exc.detail)},
                "mode": "LIVE",
                "simulated": False,
            },
        )

    # -- static page --------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index() -> Response:
        page = cfg.repo_root / cfg.index_file
        if not page.is_file():
            raise IdeError(404, "INDEX_MISSING", f"{cfg.index_file} is missing from the repo root")
        return FileResponse(page, media_type="text/html", headers={"Cache-Control": "no-store"})

    @app.get(f"/{cfg.index_file}", include_in_schema=False)
    def index_alias() -> Response:
        return index()

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    # -- health / state -----------------------------------------------------
    def policy_block() -> dict[str, Any]:
        snap = runtime.snapshot()
        return {
            "mode": "LIVE",
            "simulated": False,
            "read_only": snap["read_only"],
            "kill_switch": snap["kill_switch"],
            "memory_propose_enabled": cfg.memory_propose_enabled,
            "action_ttl_seconds": cfg.action_ttl_seconds,
            "started_at": snap["started_at"],
            "last_observed": snap["last_observed"],
        }

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        default_file = f"{cfg.work_dir}/GEMINI.md"
        if not (cfg.repo_root / default_file).is_file():
            default_file = f"{cfg.work_dir}/README.md"
        return {
            "status": "ok",
            "mode": "LIVE",
            "simulated": False,
            "version": __version__,
            "repo_root": str(cfg.repo_root),
            "repo_name": cfg.repo_root.name,
            "work_dir": cfg.work_dir,
            "default_file": default_file,
            "paths": {
                "bridge_repo": str(cfg.bridge_cwd),
                "bridge_python": str(cfg.bridge_python),
                "db": (
                    str(cfg.db_path.relative_to(cfg.repo_root))
                    if cfg.db_path.is_relative_to(cfg.repo_root)
                    else str(cfg.db_path)
                ),
            },
            "bridge": bridge.availability(),
            "policy": policy_block(),
            "features": {
                "files": True,
                "mcp_stdio": bridge.availability()["available"],
                "memory_sqlite": True,
                "memory_propose": cfg.memory_propose_enabled,
                "action_gate": True,
                "lm_studio_proxy": True,
                "gemini_proxy": bool(cfg.gemini_api_key),
            },
        }

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        return policy_block()

    @app.post("/api/state")
    def set_state(patch: StatePatch) -> dict[str, Any]:
        if patch.read_only is None and patch.kill_switch is None:
            raise ValidationError("provide read_only and/or kill_switch", "EMPTY_PATCH")
        before = runtime.snapshot()
        after = runtime.set(read_only=patch.read_only, kill_switch=patch.kill_switch)
        audit.record(
            actor="operator",
            action="policy.update",
            verdict="ALLOW",
            details={
                "read_only": {"from": before["read_only"], "to": after["read_only"]},
                "kill_switch": {"from": before["kill_switch"], "to": after["kill_switch"]},
            },
        )
        return policy_block()

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        snap = runtime.snapshot()
        latencies = snap["latencies"]
        return {
            "mode": "LIVE",
            "simulated": False,
            "version": __version__,
            "read_only": snap["read_only"],
            "kill_switch": snap["kill_switch"],
            "memory_propose_enabled": cfg.memory_propose_enabled,
            "last_observed": snap["last_observed"],
            "latency_avg_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "counts": {
                "memory_records": memory.count_records(),
                "pending_proposals": memory.count_pending(),
                "audit_events": audit.count(),
                "action_tokens": gate.count_tokens(),
            },
            "bridge": bridge.availability(),
            "repo_root": str(cfg.repo_root),
            "work_dir": cfg.work_dir,
        }

    # -- repo files ---------------------------------------------------------
    @app.get("/api/files")
    def list_files(
        directory: str | None = Query(None, alias="dir"),
    ) -> dict[str, Any]:
        try:
            return files.tree(directory)
        except IdeError as exc:
            record_failure("file.tree", exc)
            raise

    @app.get("/api/file")
    def read_file(path: str = Query(..., min_length=1)) -> dict[str, Any]:
        try:
            return files.read(path)
        except IdeError as exc:
            record_failure(f"file.read:{redact_text(path)[:80]}", exc)
            raise

    @app.put("/api/file")
    def write_file(payload: FileWriteRequest) -> dict[str, Any]:
        require_writable(f"file.write:{redact_text(payload.path)[:80]}")
        try:
            result = files.write(payload.path, payload.content)
        except IdeError as exc:
            record_failure(f"file.write:{redact_text(payload.path)[:80]}", exc)
            raise
        audit.record(
            actor="operator",
            action=f"file.write:{result['path']}",
            verdict="ALLOW",
            details={
                "bytes": result["bytes"],
                "created": result["created"],
                "added": result["diff"]["added"],
                "removed": result["diff"]["removed"],
                "sha256": result["sha256"],
            },
        )
        return result

    # -- MCP over stdio -----------------------------------------------------
    @app.get("/api/mcp/capabilities")
    async def mcp_capabilities() -> dict[str, Any]:
        snap = runtime.snapshot()
        if snap["kill_switch"]:
            raise PolicyError("Kill Switch is engaged; MCP calls are halted", "KILL_SWITCH", 423)
        try:
            result = await bridge.call(
                "bridge_capabilities",
                {},
                read_only=snap["read_only"],
                kill_switch=snap["kill_switch"],
            )
        except IdeError as exc:
            record_failure("mcp.bridge_capabilities", exc)
            raise
        runtime.observe(result["latency_ms"], result["observed_at"])
        audit.record(
            actor="operator",
            action="mcp.bridge_capabilities",
            verdict="ALLOW",
            details={"latency_ms": result["latency_ms"], "transport": "stdio"},
        )
        return result

    @app.post("/api/mcp/call")
    async def mcp_call(payload: ToolCallRequest) -> dict[str, Any]:
        if payload.tool not in ALLOWED_TOOLS:
            audit.record_tool_call(
                tool=payload.tool,
                tier=TOOL_TIERS.get(payload.tool, "unknown"),
                verdict="DENY",
                details={"code": "TOOL_NOT_ALLOWED"},
            )
            raise PolicyError(
                "tool is not in the local MCP allowlist: " + ", ".join(sorted(ALLOWED_TOOLS)),
                "TOOL_NOT_ALLOWED",
            )
        snap = runtime.snapshot()
        tier = TOOL_TIERS.get(payload.tool, "write" if payload.tool in WRITE_TOOLS else "read")
        target_tool = indirect_target_tool(payload.tool, payload.arguments)
        target_tier = TOOL_TIERS.get(target_tool) if target_tool else None
        try:
            authorize_tool_call(
                tool=payload.tool,
                read_only=snap["read_only"],
                kill_switch=snap["kill_switch"],
                arguments=payload.arguments,
            )
        except PolicyError as exc:
            details = {"code": exc.code, "arguments": payload.arguments}
            if target_tool:
                details.update({"via": payload.tool, "target_tool": target_tool, "target_tier": target_tier})
            audit.record_tool_call(
                tool=payload.tool,
                tier=tier,
                verdict="DENY",
                details=details,
            )
            if target_tool and target_tier in WRITE_TIERS:
                audit.record_tool_call(
                    tool=target_tool,
                    tier=target_tier,
                    verdict="DENY",
                    details={"code": exc.code, "via": payload.tool, "arguments": payload.arguments},
                )
            raise
        try:
            result = await bridge.call(
                payload.tool,
                payload.arguments,
                read_only=snap["read_only"],
                kill_switch=snap["kill_switch"],
            )
        except IdeError as exc:
            record_failure(f"mcp.{payload.tool}", exc)
            verdict = "DENY" if exc.status < 500 else "ERROR"
            details = {"code": exc.code, "arguments": payload.arguments}
            if target_tool:
                details.update({"via": payload.tool, "target_tool": target_tool, "target_tier": target_tier})
            audit.record_tool_call(
                tool=payload.tool,
                tier=tier,
                verdict=verdict,
                details=details,
            )
            if target_tool and target_tier in WRITE_TIERS:
                audit.record_tool_call(
                    tool=target_tool,
                    tier=target_tier,
                    verdict=verdict,
                    details={"code": exc.code, "via": payload.tool, "arguments": payload.arguments},
                )
            raise
        runtime.observe(result["latency_ms"], result["observed_at"])
        details = {
            "latency_ms": result["latency_ms"],
            "arguments": payload.arguments,
            "tool_error": result["tool_error"],
            "write_tier": tier in WRITE_TIERS,
        }
        if target_tool:
            details.update({"via": payload.tool, "target_tool": target_tool, "target_tier": target_tier})
        audit.record_tool_call(
            tool=payload.tool,
            tier=tier,
            verdict="ALLOW",
            details=details,
        )
        if target_tool and target_tier in WRITE_TIERS:
            nested = result.get("result") if isinstance(result, dict) else None
            nested_ok = nested.get("ok") if isinstance(nested, dict) else None
            audit.record_tool_call(
                tool=target_tool,
                tier=target_tier,
                verdict="ALLOW" if nested_ok is not False else "DENY",
                details={
                    "via": payload.tool,
                    "arguments": payload.arguments,
                    "target_ok": nested_ok,
                    "latency_ms": result["latency_ms"],
                },
            )
        return result

    # -- memory -------------------------------------------------------------
    @app.get("/api/memory/search")
    def memory_search(
        q: str = "",
        namespace: str = "all",
        limit: int = Query(50, ge=1, le=200),
    ) -> dict[str, Any]:
        records = memory.search(query=q, namespace=namespace, limit=limit)
        audit.record(
            actor="operator",
            action="memory.search",
            verdict="ALLOW",
            details={"query": q[:120], "namespace": namespace, "count": len(records)},
        )
        return {
            "mode": "LIVE",
            "simulated": False,
            "untrusted_data": True,
            "namespace": namespace,
            "count": len(records),
            "records": records,
        }

    @app.get("/api/memory/get")
    def memory_get(
        record_id: str = Query(..., alias="id", min_length=1),
        namespace: str | None = None,
    ) -> dict[str, Any]:
        record = memory.get(record_id=record_id, namespace=namespace)
        return {
            "mode": "LIVE",
            "simulated": False,
            "untrusted_data": True,
            "found": True,
            "record": record,
        }

    @app.get("/api/memory/proposals")
    def memory_proposals(
        status: str = "pending", limit: int = Query(100, ge=1, le=200)
    ) -> dict[str, Any]:
        proposals = memory.list_proposals(status=status, limit=limit)
        return {
            "mode": "LIVE",
            "simulated": False,
            "untrusted_data": True,
            "status": status,
            "count": len(proposals),
            "proposals": proposals,
        }

    @app.post("/api/memory/propose")
    def memory_propose(payload: MemoryProposeRequest) -> dict[str, Any]:
        require_writable("memory.propose")
        require_memory_propose()
        proposal = memory.propose(
            operation=payload.operation,
            namespace=payload.namespace,
            key=payload.key,
            value=payload.value,
            target_id=payload.target_id,
            source=payload.source,
            reason=payload.reason,
        )
        audit.record(
            actor="operator",
            action=f"memory.propose:{proposal['operation']}",
            verdict="ALLOW",
            details={
                "proposal_id": proposal["id"],
                "namespace": proposal["namespace"],
                "key": proposal["key"],
                "committed": False,
            },
        )
        return {
            "mode": "LIVE",
            "simulated": False,
            "proposal_id": proposal["id"],
            "status": "queued_for_human_approval",
            "committed": False,
            "proposal": proposal,
        }

    @app.post("/api/memory/proposals/{proposal_id}/approve")
    def memory_approve(proposal_id: str, payload: ActorRequest | None = None) -> dict[str, Any]:
        actor = (payload.actor if payload else "operator") or "operator"
        require_writable("memory.approve", actor)
        proposal, record = memory.approve(proposal_id=proposal_id, actor=actor)
        audit.record(
            actor=actor,
            action=f"memory.approve:{proposal['operation']}",
            verdict="ALLOW",
            details={
                "proposal_id": proposal["id"],
                "namespace": proposal["namespace"],
                "key": proposal["key"],
                "record_id": record["id"] if record else proposal.get("target_id"),
                "committed": True,
            },
        )
        return {
            "mode": "LIVE",
            "simulated": False,
            "committed": True,
            "proposal": proposal,
            "record": record,
        }

    @app.post("/api/memory/proposals/{proposal_id}/reject")
    def memory_reject(proposal_id: str, payload: ActorRequest | None = None) -> dict[str, Any]:
        actor = (payload.actor if payload else "operator") or "operator"
        proposal = memory.reject(proposal_id=proposal_id, actor=actor)
        audit.record(
            actor=actor,
            action="memory.reject",
            verdict="DENY",
            details={
                "proposal_id": proposal["id"],
                "namespace": proposal["namespace"],
                "committed": False,
                "stored_records_mutated": 0,
            },
        )
        return {
            "mode": "LIVE",
            "simulated": False,
            "committed": False,
            "proposal": proposal,
        }

    # -- action gate --------------------------------------------------------
    @app.post("/api/actions/token")
    def action_token(payload: TokenRequest) -> dict[str, Any]:
        snap = runtime.snapshot()
        minted = gate.mint(
            action=payload.action,
            arguments=payload.arguments,
            read_only=snap["read_only"],
            kill_switch=snap["kill_switch"],
        )
        audit.record(
            actor="operator",
            action=f"action_gate:mint:{minted['action']}",
            verdict="ALLOW",
            details={
                "code": "TOKEN_ISSUED",
                "token_ref": minted.get("token_ref"),
                "ttl_seconds": minted["expires_in_seconds"],
                "executable": minted["executable"],
            },
            origin="action_gate",
        )
        return minted

    @app.post("/api/actions/execute")
    def action_execute(payload: ExecuteRequest) -> dict[str, Any]:
        snap = runtime.snapshot()
        return gate.execute(
            token=payload.token,
            action=payload.action,
            arguments=payload.arguments,
            read_only=snap["read_only"],
            kill_switch=snap["kill_switch"],
        )

    @app.post("/api/actions/revoke")
    def action_revoke(payload: RevokeRequest) -> dict[str, Any]:
        return gate.revoke(token=payload.token, action=payload.action)

    @app.post("/api/actions/selftest")
    def action_selftest(payload: SelftestRequest) -> dict[str, Any]:
        return gate.selftest(
            case=payload.case, action=payload.action, arguments=payload.arguments
        )

    # -- audit --------------------------------------------------------------
    @app.get("/api/audit")
    def audit_list(
        limit: int = Query(100, ge=1, le=500),
        verdict: str | None = None,
    ) -> dict[str, Any]:
        events = audit.recent(limit=limit, verdict=verdict)
        return {
            "mode": "LIVE",
            "simulated": False,
            "append_only": True,
            "count": len(events),
            "events": events,
        }

    @app.post("/api/audit")
    def audit_append(payload: ClientAuditRequest) -> dict[str, Any]:
        audit.record(
            actor=payload.actor,
            action=payload.action,
            verdict=payload.verdict,
            details=payload.details,
            origin="client-ui",
            simulated=payload.simulated,
        )
        return {"mode": "LIVE", "simulated": False, "recorded": True}

    # -- chat proxies -------------------------------------------------------
    @app.get("/api/chat/lmstudio/models")
    async def lm_models(
        base: str | None = None,
        x_lm_api_key: str | None = Header(None, alias="X-LM-API-Key"),
    ) -> dict[str, Any]:
        require_chat()
        return await chat.lm_models(base_url=base, api_key=x_lm_api_key)

    @app.post("/api/chat/lmstudio/completions")
    async def lm_chat(
        payload: LmChatRequest,
        x_lm_api_key: str | None = Header(None, alias="X-LM-API-Key"),
    ) -> dict[str, Any]:
        require_chat()
        return await chat.lm_chat(
            base_url=payload.base_url,
            api_key=x_lm_api_key,
            model=payload.model,
            messages=payload.messages,
            temperature=payload.temperature,
        )

    @app.get("/api/chat/gemini/models")
    async def gemini_models(
        x_gemini_api_key: str | None = Header(None, alias="X-Gemini-API-Key"),
    ) -> dict[str, Any]:
        require_chat()
        return await chat.gemini_models(api_key=x_gemini_api_key)

    @app.post("/api/chat/gemini")
    async def gemini_chat(
        payload: GeminiRequest,
        x_gemini_api_key: str | None = Header(None, alias="X-Gemini-API-Key"),
    ) -> dict[str, Any]:
        require_chat()
        return await chat.gemini(
            model=payload.model,
            messages=payload.messages,
            system=payload.system,
            api_key=x_gemini_api_key,
        )

    # Touch unused imports for lint clarity without changing behaviour.
    _ = (time, ALLOWED_ACTIONS, ALLOWED_VERDICTS)
    return app


__all__ = ["RuntimeState", "create_app"]
