"""Operator-created, scoped session authorization grants.

Grants are created only by the operator CLI (``scripts/bridge_grants.py``) or
by a direct operator edit of ``$BRIDGE_DATA_DIR/grants.json``. No MCP tool can
create or change a grant. Evaluation is fail-closed: malformed files, expired
or revoked grants, wrong workspace roots, wrong projects, permission
mismatches, and exhausted limits all deny.

The store is a small JSON document written atomically with mode 0600. Usage
counts are updated under an advisory file lock so concurrent bridge processes
cannot overspend a grant.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

PERMISSIONS = ("read", "patch", "execute", "dependencies", "network")
SAFE_PERMISSION_SET = frozenset(PERMISSIONS)

TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "read": (
        "bridge_health",
        "bridge_capabilities",
        "bridge_profiles",
        "bridge_tool_groups",
        "system_status",
        "ide_status",
        "ide_list_projects",
        "ide_list_files",
        "ide_read_file",
        "ide_list_tasks",
        "ide_git_status",
        "ide_git_diff",
        "ide_read_output",
        "service_status",
        "lm_studio_models",
        "ide_search_text",
        "ide_symbols",
        "ide_diagnostics",
        "ide_patch_preview",
        "ide_index",
        "ide_retrieve",
        "ide_definitions",
        "ide_references",
        "ide_implementations",
        "ide_dependencies",
        "ide_toolchains",
        "ide_list_scaffolds",
        "ide_scaffold_plan",
        "ide_dependency_plan",
        "bridge_registry_list",
        "bridge_registry_inspect",
        "bridge_import_discover",
        "bridge_registry_refresh",
        "build_plan",
        "build_adapters",
        "job_status",
        "job_list",
        "job_output",
        "job_reconcile",
        "artifact_index",
        "artifact_list",
        "artifact_inspect",
        "artifact_retrieve",
        "artifact_preview_list",
        "native_inspect",
        "native_list",
    ),
    "edit": (
        "ide_write_file",
        "ide_patch_preview",
        "ide_patch_apply",
        "ide_patch_undo",
        "ide_scaffold_apply",
    ),
    "execute": (
        "ide_run_task",
        "ide_start_server",
        "ide_stop_server",
        "build_run",
        "build_cancel",
        "build_preview_start",
        "build_preview_stop",
        "job_start",
        "job_cancel",
        "artifact_preview_start",
        "artifact_preview_stop",
        "native_launch",
        "native_stop",
    ),
    "build": (
        "build_plan",
        "build_run",
        "build_cancel",
        "build_adapters",
        "build_preview_start",
        "build_preview_stop",
    ),
    "dependencies": (
        "ide_dependency_plan",
        "ide_prepare_dependencies",
    ),
    "network": (
        "ide_prepare_dependencies",
    ),
}

# Tool name -> required permission class for mutations. Unknown tools default to
# "execute" so a grant never widens to an unknown capability by accident.
TOOL_PERMISSION: dict[str, str] = {
    "ide_write_file": "patch",
    "ide_patch_preview": "read",
    "ide_patch_apply": "patch",
    "ide_patch_undo": "patch",
    "ide_scaffold_apply": "patch",
    "ide_run_task": "execute",
    "ide_start_server": "execute",
    "ide_stop_server": "execute",
    "build_run": "execute",
    "build_cancel": "execute",
    "build_preview_start": "execute",
    "build_preview_stop": "execute",
    "job_start": "execute",
    "job_cancel": "execute",
    "ide_dependency_plan": "read",
    "ide_prepare_dependencies": "dependencies",
    "artifact_preview_start": "execute",
    "artifact_preview_stop": "execute",
    "native_launch": "execute",
    "native_stop": "execute",
}

GRANT_FILENAME = "grants.json"


class GrantError(Exception):
    """Raised by the operator grant store/CLI for invalid operations."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_iso(moment: datetime | None = None) -> str:
    return (moment or utc_now()).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def permission_for_tool(tool: str) -> str:
    if tool in TOOL_PERMISSION:
        return TOOL_PERMISSION[tool]
    if tool in TOOL_GROUPS["read"]:
        return "read"
    return "execute"


def group_for_tool(tool: str) -> str | None:
    for group, names in TOOL_GROUPS.items():
        if tool in names:
            return group
    if tool.startswith("ide_"):
        return "edit" if tool in TOOL_GROUPS["edit"] else "read"
    if tool.startswith("build_"):
        return "build"
    if tool.startswith("job_"):
        return "execute"
    if tool.startswith(("artifact_", "preview_")):
        return "execute"
    if tool.startswith("dep"):
        return "dependencies"
    return None


def _workspace_root(ws: Any) -> Path:
    return Path(getattr(ws, "root")).expanduser().resolve()


def _data_dir(ws: Any) -> Path:
    data = getattr(ws, "data", None)
    if data is None:
        env = os.environ.get("BRIDGE_DATA_DIR", "").strip()
        data = Path(env).expanduser() if env else Path.home() / ".local" / "share" / "tim-mcp-bridge"
    return Path(data).expanduser()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd: int | None = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _canonical_project(ws_root: Path, project: str | None) -> tuple[str | None, str | None]:
    """Return (canonical relative project, error code)."""
    if project is None:
        return None, None
    if not isinstance(project, str):
        return None, "GRANT_MALFORMED"
    text = project.strip()
    if not text or text in {".", "./"}:
        return ".", None
    if "\x00" in text:
        return None, "GRANT_SCOPE"
    candidate = Path(text)
    if candidate.is_absolute():
        return None, "GRANT_SCOPE"
    if ".." in candidate.parts:
        return None, "GRANT_SCOPE"
    raw_target = ws_root / candidate
    try:
        resolved = raw_target.resolve()
    except OSError:
        return None, "GRANT_SCOPE"
    if not resolved.is_relative_to(ws_root):
        return None, "GRANT_SCOPE"
    if resolved == ws_root:
        return ".", None
    return resolved.relative_to(ws_root).as_posix(), None


def _top_level_project(project: str | None) -> str | None:
    if project is None:
        return None
    if project == ".":
        return "."
    return project.split("/", 1)[0]


def _parse_expiry(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("expires_at must be an ISO timestamp string")
    return parse_iso(value)


def _as_positive_int(value: Any, field: str, *, allow_zero: bool = False) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{field} must be positive")
    return value


def _as_number(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    if value < 0:
        raise ValueError(f"{field} must not be negative")
    return float(value)


def validate_grant_shape(grant: Any, ws_root: Path) -> str | None:
    """Return an error string when a grant is malformed, otherwise None."""
    if not isinstance(grant, dict):
        return "grant entry must be an object"
    required = ("grant_id", "canonical_workspace_root", "project", "permissions")
    for key in required:
        if key not in grant:
            return f"missing field: {key}"
    if not isinstance(grant.get("grant_id"), str) or not grant["grant_id"].strip():
        return "grant_id must be a non-empty string"
    root = grant.get("canonical_workspace_root")
    if not isinstance(root, str) or not root.strip():
        return "canonical_workspace_root must be a string"
    try:
        Path(root).expanduser().resolve()
    except OSError:
        return "canonical_workspace_root cannot be resolved"
    project = grant.get("project")
    if not isinstance(project, str) or not project.strip():
        return "project must be a non-empty string"
    canonical, error = _canonical_project(ws_root, project)
    if error is not None or canonical is None:
        return f"project escapes workspace root: {project}"
    if canonical != project:
        return "project must be a canonical workspace-relative path"
    if canonical != "." and "/" in canonical:
        return "project must be a top-level workspace directory or ."
    permissions = grant.get("permissions")
    if not isinstance(permissions, list) or not permissions:
        return "permissions must be a non-empty list"
    for permission in permissions:
        if not isinstance(permission, str) or permission not in SAFE_PERMISSION_SET:
            return f"unknown permission: {permission!r}"
    tools = grant.get("allowed_tools", [])
    groups = grant.get("allowed_groups", [])
    for field_name, values in (("allowed_tools", tools), ("allowed_groups", groups)):
        if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
            return f"{field_name} must be a list of strings"
    for group in groups:
        if group != "*" and group not in TOOL_GROUPS:
            return f"unknown tool group: {group!r}"
    if not tools and not groups:
        return "grant must name allowed_tools or allowed_groups"
    for field_name in ("allowed_operations",):
        values = grant.get(field_name, [])
        if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
            return f"{field_name} must be a list of strings"
    for field_name in ("plan_id", "patch_id", "task_id", "plan_fingerprint"):
        value = grant.get(field_name)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return f"{field_name} must be a non-empty string"
    try:
        _parse_expiry(grant.get("expires_at"))
        _as_positive_int(grant.get("max_uses"), "max_uses")
        _as_positive_int(grant.get("uses", 0), "uses", allow_zero=True)
        _as_number(grant.get("max_seconds"), "max_seconds")
        _as_number(grant.get("seconds_used", 0.0), "seconds_used")
    except (ValueError, TypeError) as exc:
        return str(exc)
    environment = grant.get("approved_environment")
    if environment is not None and not isinstance(environment, dict):
        return "approved_environment must be an object"
    return None


def _tool_allowed(grant: dict[str, Any], tool: str) -> bool:
    allowed_tools = grant.get("allowed_tools") or []
    allowed_groups = grant.get("allowed_groups") or []
    if "*" in allowed_tools or "*" in allowed_groups:
        return True
    if tool in allowed_tools:
        return True
    for group, names in TOOL_GROUPS.items():
        if group in allowed_groups and tool in names:
            return True
    return any(tool.startswith(item[:-1]) for item in allowed_tools if item.endswith("*"))


class GrantManager:
    """Evaluate and consume operator-created session grants for one Workspace."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.root = _workspace_root(ws)
        self.data_dir = _data_dir(ws)
        self.path = self.data_dir / GRANT_FILENAME
        self.lock_path = self.data_dir / f".{GRANT_FILENAME}.lock"

    # -- persistence ---------------------------------------------------------
    def _read_store(self) -> tuple[list[Any], str | None]:
        if not self.path.exists():
            return [], None
        try:
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode):
                return [], "grants file is not a regular file"
            if info.st_size > 1_048_576:
                return [], "grants file is too large"
            raw = self.path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, ValueError, UnicodeError) as exc:
            return [], f"{type(exc).__name__}: {str(exc)[:160]}"
        if isinstance(payload, list):
            return payload, None
        if isinstance(payload, dict) and isinstance(payload.get("grants"), list):
            return list(payload["grants"]), None
        return [], "grants file must be a list or an object with a grants list"

    def _write_grants(self, grants: list[Any]) -> None:
        _atomic_write_json(self.path, {"version": 1, "grants": grants})

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def load(self) -> dict[str, Any]:
        """Return operator-facing store status; malformed files fail closed."""
        grants, error = self._read_store()
        valid: list[dict[str, Any]] = []
        invalid: list[dict[str, Any]] = []
        now = utc_now()
        for index, grant in enumerate(grants):
            shape_error = validate_grant_shape(grant, self.root)
            if shape_error is not None:
                invalid.append({"index": index, "error": shape_error})
                continue
            item = dict(grant)
            try:
                expires = _parse_expiry(item.get("expires_at"))
                expired = bool(expires is not None and expires <= now)
            except ValueError:
                expired = True
            item["expired"] = expired
            item["revoked"] = bool(item.get("revoked") or item.get("revoked_at"))
            valid.append(item)
        return {
            "ok": error is None,
            "path": str(self.path),
            "workspace_root": str(self.root),
            "grants": valid,
            "invalid": invalid,
            "error": error,
        }

    def list_grants(self) -> list[dict[str, Any]]:
        return list(self.load().get("grants") or [])

    # -- operator mutations --------------------------------------------------
    def create(self, grant: dict[str, Any], *, operator: bool = False) -> dict[str, Any]:
        if not operator:
            raise GrantError("creating a grant requires explicit operator authorization (--operator)")
        payload = dict(grant)
        payload.setdefault("grant_id", f"grant-{int(time.time())}-{uuid.uuid4().hex[:8]}")
        payload.setdefault("created_by", "operator")
        payload.setdefault("created_at", utc_iso())
        payload.setdefault("revoked", False)
        payload.setdefault("revoked_at", None)
        payload.setdefault("uses", 0)
        payload.setdefault("seconds_used", 0.0)
        payload["canonical_workspace_root"] = str(self.root)
        project = payload.get("project")
        canonical, error = _canonical_project(self.root, project if isinstance(project, str) else None)
        if error is not None or canonical is None:
            raise GrantError(f"project escapes workspace root: {project!r}")
        payload["project"] = canonical
        if isinstance(payload.get("permissions"), str):
            payload["permissions"] = [
                item.strip() for item in payload["permissions"].split(",") if item.strip()
            ]
        if isinstance(payload.get("allowed_tools"), str):
            payload["allowed_tools"] = [
                item.strip() for item in payload["allowed_tools"].split(",") if item.strip()
            ]
        if isinstance(payload.get("allowed_groups"), str):
            payload["allowed_groups"] = [
                item.strip() for item in payload["allowed_groups"].split(",") if item.strip()
            ]
        if isinstance(payload.get("allowed_operations"), str):
            payload["allowed_operations"] = [
                item.strip() for item in payload["allowed_operations"].split(",") if item.strip()
            ]
        shape_error = validate_grant_shape(payload, self.root)
        if shape_error is not None:
            raise GrantError(shape_error)
        with self._locked():
            grants, read_error = self._read_store()
            if read_error is not None:
                raise GrantError(f"refusing to overwrite malformed grants file: {read_error}")
            if any(isinstance(item, dict) and item.get("grant_id") == payload["grant_id"] for item in grants):
                raise GrantError(f"grant already exists: {payload['grant_id']}")
            grants.append(payload)
            self._write_grants(grants)
        return payload

    def revoke(self, grant_id: str, *, by: str = "operator") -> dict[str, Any]:
        if not isinstance(grant_id, str) or not grant_id.strip():
            raise GrantError("grant_id is required")
        with self._locked():
            grants, read_error = self._read_store()
            if read_error is not None:
                raise GrantError(f"cannot revoke from malformed grants file: {read_error}")
            found: dict[str, Any] | None = None
            for item in grants:
                if isinstance(item, dict) and item.get("grant_id") == grant_id:
                    item["revoked"] = True
                    item["revoked_at"] = utc_iso()
                    item["revoked_by"] = str(by)
                    found = item
                    break
            if found is None:
                raise GrantError(f"unknown grant: {grant_id}")
            self._write_grants(grants)
        return found

    # -- evaluation ----------------------------------------------------------
    def _evaluate_grant(
        self,
        grant: dict[str, Any],
        *,
        tool: str,
        permission: str,
        project: str | None,
        operation: str | None,
        plan_id: str | None,
        plan_fingerprint: str | None,
        patch_id: str | None,
        task_id: str | None,
        required_seconds: float | None,
    ) -> tuple[bool, str, str]:
        now = utc_now()
        if grant.get("revoked") or grant.get("revoked_at"):
            return False, "GRANT_REVOKED", "grant is revoked"
        try:
            expires = _parse_expiry(grant.get("expires_at"))
        except ValueError:
            return False, "GRANT_MALFORMED", "expires_at is invalid"
        if expires is not None and expires <= now:
            return False, "GRANT_EXPIRED", "grant is expired"
        grant_root = Path(str(grant.get("canonical_workspace_root"))).expanduser().resolve()
        if grant_root != self.root:
            return False, "GRANT_SCOPE", "grant belongs to a different workspace root"
        grant_project = str(grant.get("project") or ".")
        if project is None:
            return False, "GRANT_SCOPE", "a project scope is required for this action"
        if grant_project != "." and grant_project != project:
            # Allow top-level grants to cover subprojects under that top level.
            if not project.startswith(grant_project + "/"):
                return False, "GRANT_SCOPE", f"grant is limited to project {grant_project}"
        if grant_project == "." and project != ".":
            # A root grant covers every project in the workspace.
            pass
        if not _tool_allowed(grant, tool):
            return False, "GRANT_SCOPE", f"tool {tool} is not allowed by the grant"
        permissions = grant.get("permissions") or []
        if permission not in permissions:
            return False, "GRANT_PERMISSION", f"permission {permission!r} is not granted"
        allowed_operations = grant.get("allowed_operations") or []
        if allowed_operations:
            if operation is None or operation not in allowed_operations:
                return False, "GRANT_PERMISSION", "operation is not allowed by the grant"
        grant_plan = grant.get("plan_id")
        if grant_plan is not None:
            if plan_id != grant_plan:
                return False, "GRANT_SCOPE", "grant is bound to a different build plan"
        grant_fingerprint = grant.get("plan_fingerprint")
        if grant_fingerprint is not None:
            if not plan_fingerprint or plan_fingerprint != grant_fingerprint:
                return False, "GRANT_SCOPE", "grant is bound to a different plan fingerprint"
        grant_patch = grant.get("patch_id")
        if grant_patch is not None and patch_id != grant_patch:
            return False, "GRANT_SCOPE", "grant is bound to a different patch"
        grant_task = grant.get("task_id")
        if grant_task is not None and task_id != grant_task:
            return False, "GRANT_SCOPE", "grant is bound to a different task"
        max_uses = grant.get("max_uses")
        uses = int(grant.get("uses", 0) or 0)
        if max_uses is not None and uses >= int(max_uses):
            return False, "GRANT_USES_EXCEEDED", "grant has no uses left"
        max_seconds = grant.get("max_seconds")
        seconds_used = float(grant.get("seconds_used", 0.0) or 0.0)
        if max_seconds is not None:
            if seconds_used >= float(max_seconds):
                return False, "GRANT_TIME_EXCEEDED", "grant time budget is exhausted"
            if required_seconds is not None and seconds_used + float(required_seconds) > float(max_seconds):
                return False, "GRANT_TIME_EXCEEDED", "grant time budget is too small for this action"
        return True, "GRANT_ALLOWED", "grant covers this action"

    @staticmethod
    def _specificity(grant: dict[str, Any]) -> tuple[int, int, str]:
        score = 0
        if grant.get("plan_id"):
            score += 100
        if grant.get("plan_fingerprint"):
            score += 50
        if grant.get("patch_id"):
            score += 80
        if grant.get("task_id"):
            score += 30
        if grant.get("allowed_operations"):
            score += 10
        if grant.get("allowed_tools"):
            score += 5
        if grant.get("project") not in (None, ".", ""):
            score += 3
        return (score, -len(grant.get("permissions") or []), str(grant.get("grant_id")))

    def _canonical_target(self, target: str | None) -> tuple[str | None, str | None]:
        if target is None:
            return None, None
        if not isinstance(target, str):
            return None, "GRANT_MALFORMED"
        text = target.strip()
        if "\x00" in text:
            return None, "GRANT_SCOPE"
        if text in {"", "."}:
            return ".", None
        candidate = Path(text)
        if candidate.is_absolute():
            raw = candidate
        else:
            raw = self.root / candidate
        try:
            resolved = raw.resolve()
        except OSError:
            return None, "GRANT_SCOPE"
        if not resolved.is_relative_to(self.root):
            return None, "GRANT_SCOPE"
        rel = resolved.relative_to(self.root).as_posix()
        return rel or ".", None

    def check(
        self,
        tool: str,
        target: str | None = None,
        *,
        permission: str | None = None,
        project: str | None = None,
        operation: str | None = None,
        plan_id: str | None = None,
        plan_fingerprint: str | None = None,
        patch_id: str | None = None,
        task_id: str | None = None,
        required_seconds: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(tool, str) or not tool:
            return {"allowed": False, "code": "GRANT_MALFORMED", "reason": "tool name is required", "grant_id": None}
        wanted_permission = permission or permission_for_tool(tool)
        if wanted_permission not in SAFE_PERMISSION_SET:
            return {"allowed": False, "code": "GRANT_PERMISSION", "reason": f"unknown permission {wanted_permission!r}", "grant_id": None}
        target_rel, target_error = self._canonical_target(target)
        if target_error is not None:
            return {"allowed": False, "code": target_error, "reason": "target escapes the workspace root", "grant_id": None}
        explicit_project, project_error = _canonical_project(self.root, project)
        if project_error is not None:
            return {"allowed": False, "code": project_error, "reason": "project escapes the workspace root", "grant_id": None}
        if explicit_project is not None:
            resolved_project = explicit_project
        elif target_rel not in (None, "."):
            resolved_project = _top_level_project(target_rel)
        else:
            resolved_project = None
        grants, read_error = self._read_store()
        if read_error is not None:
            return {"allowed": False, "code": "GRANT_MALFORMED", "reason": read_error, "grant_id": None}
        applicable: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
        malformed_denials: list[tuple[str, str]] = []
        shaped_denials: list[tuple[tuple[int, int, int, str], str, str]] = []
        for index, grant in enumerate(grants):
            shape_error = validate_grant_shape(grant, self.root)
            if shape_error is not None:
                malformed_denials.append(("GRANT_MALFORMED", shape_error))
                continue
            allowed, code, reason = self._evaluate_grant(
                grant,
                tool=tool,
                permission=wanted_permission,
                project=resolved_project,
                operation=operation,
                plan_id=plan_id,
                plan_fingerprint=plan_fingerprint,
                patch_id=patch_id,
                task_id=task_id,
                required_seconds=required_seconds,
            )
            if allowed:
                applicable.append((self._specificity(grant), grant))
            else:
                specificity = self._specificity(grant)
                shaped_denials.append(((*specificity[:2], index, specificity[2]), code, reason))
        if not applicable:
            if not grants:
                code, reason = "GRANT_NOT_FOUND", "no operator grant exists for this action"
            elif shaped_denials:
                shaped_denials.sort(key=lambda item: item[0], reverse=True)
                code, reason = shaped_denials[0][1], shaped_denials[0][2]
            elif malformed_denials:
                code, reason = malformed_denials[0]
            else:
                code, reason = "GRANT_NOT_FOUND", "no matching grant"
            return {"allowed": False, "code": code, "reason": reason, "grant_id": None}
        applicable.sort(key=lambda item: (item[0][0], item[0][1]), reverse=True)
        chosen_grant = applicable[0][1]
        return {
            "allowed": True,
            "code": "GRANT_ALLOWED",
            "reason": "operator grant covers this action",
            "grant_id": chosen_grant.get("grant_id"),
            "permission": wanted_permission,
            "project": resolved_project,
            "target": target_rel,
        }

    # -- consumption ---------------------------------------------------------
    def consume(
        self,
        grant_id: str,
        *,
        seconds: float = 0.0,
        uses: int = 1,
    ) -> dict[str, Any]:
        if not isinstance(grant_id, str) or not grant_id.strip():
            return {"ok": False, "code": "GRANT_NOT_FOUND", "reason": "grant_id is required"}
        if uses < 0 or seconds < 0:
            return {"ok": False, "code": "GRANT_MALFORMED", "reason": "usage cannot be negative"}
        with self._locked():
            grants, read_error = self._read_store()
            if read_error is not None:
                return {"ok": False, "code": "GRANT_MALFORMED", "reason": read_error}
            target: dict[str, Any] | None = None
            for item in grants:
                if isinstance(item, dict) and item.get("grant_id") == grant_id:
                    target = item
                    break
            if target is None:
                return {"ok": False, "code": "GRANT_NOT_FOUND", "reason": "grant not found"}
            shape_error = validate_grant_shape(target, self.root)
            if shape_error is not None:
                return {"ok": False, "code": "GRANT_MALFORMED", "reason": shape_error}
            now = utc_now()
            if target.get("revoked") or target.get("revoked_at"):
                return {"ok": False, "code": "GRANT_REVOKED", "reason": "grant is revoked"}
            try:
                expires = _parse_expiry(target.get("expires_at"))
            except ValueError:
                return {"ok": False, "code": "GRANT_MALFORMED", "reason": "expires_at is invalid"}
            if expires is not None and expires <= now:
                return {"ok": False, "code": "GRANT_EXPIRED", "reason": "grant is expired"}
            current_uses = int(target.get("uses", 0) or 0)
            max_uses = target.get("max_uses")
            if max_uses is not None and current_uses + uses > int(max_uses):
                return {"ok": False, "code": "GRANT_USES_EXCEEDED", "reason": "grant use limit would be exceeded"}
            current_seconds = float(target.get("seconds_used", 0.0) or 0.0)
            max_seconds = target.get("max_seconds")
            if max_seconds is not None and current_seconds + float(seconds) > float(max_seconds):
                return {"ok": False, "code": "GRANT_TIME_EXCEEDED", "reason": "grant time limit would be exceeded"}
            target["uses"] = current_uses + int(uses)
            target["seconds_used"] = round(current_seconds + float(seconds), 3)
            target["last_used_at"] = utc_iso(now)
            self._write_grants(grants)
            return {
                "ok": True,
                "grant_id": grant_id,
                "uses": target["uses"],
                "seconds_used": target["seconds_used"],
            }

    def record_seconds(self, grant_id: str, seconds: float) -> dict[str, Any]:
        """Add elapsed execution time to a grant without consuming another use."""
        return self.consume(grant_id, seconds=max(0.0, float(seconds)), uses=0)

    def authorize_or_error(
        self,
        tool: str,
        target: str | None = None,
        *,
        permission: str | None = None,
        project: str | None = None,
        operation: str | None = None,
        plan_id: str | None = None,
        plan_fingerprint: str | None = None,
        patch_id: str | None = None,
        task_id: str | None = None,
        required_seconds: float | None = None,
        consume: bool = True,
    ) -> dict[str, Any]:
        """Evaluate and, when allowed, consume one use atomically."""
        result = self.check(
            tool,
            target,
            permission=permission,
            project=project,
            operation=operation,
            plan_id=plan_id,
            plan_fingerprint=plan_fingerprint,
            patch_id=patch_id,
            task_id=task_id,
            required_seconds=required_seconds,
        )
        if not result.get("allowed"):
            return result
        if not consume:
            return result
        consumed = self.consume(str(result["grant_id"]), uses=1)
        if not consumed.get("ok"):
            return {
                "allowed": False,
                "code": consumed.get("code", "GRANT_MALFORMED"),
                "reason": consumed.get("reason", "grant consumption failed"),
                "grant_id": result.get("grant_id"),
            }
        result["uses"] = consumed.get("uses")
        result["seconds_used"] = consumed.get("seconds_used")
        return result


def build_grant_from_args(args: Any) -> dict[str, Any]:
    """Build a grant record from CLI arguments (operator-only helper)."""
    expires_at: str | None = None
    if getattr(args, "expires_minutes", None) is not None:
        minutes = float(args.expires_minutes)
        if minutes <= 0:
            raise GrantError("--expires-minutes must be positive")
        expires_at = utc_iso(utc_now() + timedelta(minutes=minutes))
    grant: dict[str, Any] = {
        "canonical_workspace_root": "",
        "project": args.project,
        "permissions": args.permissions,
        "allowed_tools": args.tool or [],
        "allowed_groups": args.group or [],
        "allowed_operations": args.operation or [],
        "expires_at": expires_at,
        "max_uses": args.max_uses,
        "max_seconds": args.max_seconds,
        "plan_id": args.plan_id,
        "patch_id": args.patch_id,
        "task_id": args.task_id,
        "reason": args.reason,
    }
    if args.plan_fingerprint:
        grant["plan_fingerprint"] = args.plan_fingerprint
    grant["created_by"] = args.operator_name or "operator"
    return grant


__all__ = [
    "GRANT_FILENAME",
    "GrantError",
    "GrantManager",
    "PERMISSIONS",
    "TOOL_GROUPS",
    "TOOL_PERMISSION",
    "build_grant_from_args",
    "group_for_tool",
    "permission_for_tool",
    "utc_iso",
    "utc_now",
    "validate_grant_shape",
]
