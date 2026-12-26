"""Durable asynchronous job runtime for the Tim MCP bridge.

Approved build plans run in a detached worker process. State is persisted under
``$BRIDGE_DATA_DIR/jobs/<job_id>/`` with atomic writes, so a client reconnect or
bridge restart can inspect status, stream bounded output, cancel with verified
process identity cleanup, and reconcile uncertain outcomes without pretending a
process was recovered.

The worker entry lives in this module and is invoked as::

    python -m bridge.jobs --worker <spec_path>

Nothing here auto-approves a mutation. Jobs created with ``approve=False`` stay
in ``awaiting_approval`` and execute only after an explicit approve from the
operator through the normal bridge policy gates.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .contracts import Artifact, BuildTask, Operation
from .permissions import is_secret_env_key, safe_child_env
from .sandbox import SandboxError, prepare_command, sandbox_status
from .workspace import BridgeError, Workspace, utc_now

JOB_ID_RE = re.compile(r"^job-[A-Za-z0-9-]{4,80}$")
PLAN_ID_RE = re.compile(r"^plan-[A-Za-z0-9-]{6,80}$")
VALID_JOB_STATES = (
    "queued",
    "awaiting_approval",
    "running",
    "verifying",
    "completed",
    "failed",
    "cancelled",
    "outcome_unknown",
)
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "outcome_unknown"})
ACTIVE_STATES = frozenset({"queued", "running", "verifying"})
MAX_OUTPUT_CHARS = 20_000
DEFAULT_JOB_MAX_SECONDS = 300
DEFAULT_JOB_MAX_RUNS = 20
DEFAULT_JOB_BUDGET_SECONDS = 300
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_LOG_LIMIT_BYTES = 2 * 1024 * 1024
MAX_LOG_LIMIT_BYTES = 16 * 1024 * 1024
_STATE_ALIASES = {
    "awaiting approval": "awaiting_approval",
    "outcome unknown": "outcome_unknown",
}


def _clamp_env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name)
    try:
        value = int(str(raw).strip()) if raw is not None and str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _clamp_float_env(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name)
    try:
        value = float(str(raw).strip()) if raw is not None and str(raw).strip() else default
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _normalize_state(value: Any) -> str:
    text = str(value or "").strip().lower().replace("-", "_")
    return _STATE_ALIASES.get(text, text)


def _atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    fd: int | None = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, mode)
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


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _proc_stat_fields(pid: int) -> list[str] | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        return text.rsplit(")", 1)[1].split()
    except (IndexError, ValueError):
        return None


def _proc_start_time(pid: int) -> str | None:
    """Return Linux /proc starttime identity, or None when not observable."""
    fields = _proc_stat_fields(pid)
    if fields is None:
        return None
    try:
        # state is field 3 -> index 0; starttime is field 22 -> index 19.
        return fields[19]
    except (IndexError, ValueError):
        return None


def _identity_alive(pid: Any, start_time: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not isinstance(start_time, str) or not start_time:
        return False
    fields = _proc_stat_fields(pid)
    if fields is None:
        return False
    try:
        if fields[0] in {"Z", "X", "x"}:
            return False
        return fields[19] == start_time
    except (IndexError, ValueError):
        return False


def _signal_identity(pid: Any, start_time: Any, sig: int) -> bool:
    """Send a signal only when the pid still has the recorded identity."""
    if not _identity_alive(pid, start_time):
        return False
    try:
        os.kill(int(pid), sig)
        return True
    except (OSError, ProcessLookupError):
        return False


def _signal_group_identity(pid: Any, start_time: Any, sig: int) -> bool:
    """Signal a recorded child process group only when its identity matches."""
    if not _identity_alive(pid, start_time):
        return False
    try:
        pgid = os.getpgid(int(pid))
    except (OSError, ProcessLookupError):
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (OSError, ProcessLookupError):
        return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _limit_timeout(ws: Workspace, requested: Any, task_timeout: Any = 120) -> float:
    hard = _clamp_float_env(
        "BRIDGE_JOB_MAX_SECONDS",
        float(min(DEFAULT_JOB_MAX_SECONDS, getattr(ws, "max_task_seconds", DEFAULT_JOB_MAX_SECONDS))),
        1.0,
        3600.0,
    )
    ws_cap = float(getattr(ws, "max_task_seconds", DEFAULT_JOB_MAX_SECONDS) or DEFAULT_JOB_MAX_SECONDS)
    hard = min(hard, ws_cap)
    candidates: list[float] = [hard]
    for raw in (requested, task_timeout):
        try:
            if raw is not None and str(raw).strip() != "":
                value = float(raw)
                if value > 0:
                    candidates.append(value)
        except (TypeError, ValueError):
            continue
    return max(1.0, min(candidates))


def _safe_task_env(ws: Workspace, task_env: dict[str, Any] | None) -> dict[str, str]:
    env = dict(ws._child_env())
    for key, value in (task_env or {}).items():
        key_text = str(key)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_text):
            continue
        if key_text.startswith("BRIDGE_"):
            continue
        if is_secret_env_key(key_text):
            continue
        if re.search(r"(secret|token|password|passwd|credential|api[_-]?key)", key_text, re.I):
            continue
        env[key_text] = str(value)
    return env


def _artifact_report(ws: Workspace, project_dir: Path, patterns: list[str]) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for pattern in patterns:
        try:
            matches = sorted(project_dir.glob(str(pattern)))
        except (OSError, ValueError, NotImplementedError):
            matches = []
        valid: list[Path] = []
        for match in matches[:100]:
            try:
                if not match.is_file():
                    continue
                resolved = match.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(ws.root):
                continue
            rel_parts = resolved.relative_to(ws.root).parts
            lowered = tuple(part.lower() for part in rel_parts)
            name = lowered[-1] if lowered else ""
            if any(part in {".git", ".hg", ".svn"} for part in lowered):
                continue
            if name == ".env" or (
                name.startswith(".env.")
                and name.rsplit(".", 1)[-1] not in {"example", "sample", "template"}
            ):
                continue
            if name.endswith((".pem", ".key", ".p12", ".pfx")):
                continue
            rel_text = ws.relative(resolved)
            if rel_text in seen_paths:
                continue
            seen_paths.add(rel_text)
            valid.append(resolved)
            try:
                size = resolved.stat().st_size
                digest = _sha256_file(resolved)
            except OSError:
                size = None
                digest = None
            artifacts.append(
                Artifact(
                    path=rel_text,
                    kind="file",
                    exists=True,
                    bytes=size,
                    sha256=digest,
                    pattern=str(pattern),
                ).to_dict()
            )
        if not valid:
            artifacts.append(
                Artifact(
                    path=str(pattern),
                    exists=False,
                    pattern=str(pattern),
                ).to_dict()
            )
    return artifacts


def _budget_path(ws: Workspace) -> Path:
    return ws.data / "jobs" / "budget.json"


def _update_budget_file(path: Path, mutator: Any) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            state = _read_json(path) or {"workflows": {}}
            if not isinstance(state.get("workflows"), dict):
                state["workflows"] = {}
            mutator(state)
            temp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
            temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            os.replace(temp, path)
            return state
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _update_plan_status(ws: Workspace, plan_id: str | None, status: str) -> None:
    if not plan_id or not PLAN_ID_RE.match(str(plan_id)):
        return
    path = ws.data / "build_plans" / f"{plan_id}.json"
    plan = _read_json(path)
    if plan is None:
        return
    plan["status"] = status
    plan["status_at"] = utc_now()
    try:
        _atomic_write_json(path, plan)
    except OSError:
        pass


class JobManager:
    """Durable asynchronous build job manager bound to one Workspace."""

    def __init__(self, ws: Workspace, runner: Any | None = None) -> None:
        self.ws = ws
        if runner is not None:
            self.runner = runner
        else:
            from .adapters import AdapterRegistry
            from .build_runner import BuildRunner

            self.runner = BuildRunner(ws, AdapterRegistry(ws.root))
        self._lock = threading.RLock()
        self._dispatcher: threading.Thread | None = None
        self._stop_dispatcher = threading.Event()
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._jobs_dir, 0o700)
        except OSError:
            pass

    # -- paths ---------------------------------------------------------------
    @property
    def _jobs_dir(self) -> Path:
        return self.ws.data / "jobs"

    def _job_dir(self, job_id: str) -> Path:
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            raise BridgeError("invalid job_id", "INVALID_ARGUMENT")
        return self._jobs_dir / job_id

    def _job_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "job.json"

    def _spec_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "spec.json"

    def _result_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "result.json"

    def _load_job(self, job_id: str) -> dict[str, Any]:
        job = _read_json(self._job_path(job_id))
        if job is None:
            raise BridgeError(f"job not found: {job_id}", "JOB_NOT_FOUND")
        if not isinstance(job.get("job_id"), str):
            job["job_id"] = job_id
        return job

    def _save_job(self, job: dict[str, Any]) -> None:
        job["updated_at"] = utc_now()
        _atomic_write_json(self._job_path(str(job["job_id"])), job)

    def _iter_jobs(self) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        if not self._jobs_dir.is_dir():
            return jobs
        for entry in sorted(self._jobs_dir.iterdir()):
            if not entry.is_dir() or not JOB_ID_RE.match(entry.name):
                continue
            job = _read_json(entry / "job.json")
            if job is None or not isinstance(job.get("job_id"), str):
                continue
            jobs.append(job)
        return jobs

    def _find_job_by_plan(self, plan_id: str) -> dict[str, Any] | None:
        for job in self._iter_jobs():
            if job.get("plan_id") == plan_id:
                return job
        return None

    # -- budget --------------------------------------------------------------
    def _budget_limits(self, budget_seconds: Any = None, max_runs: Any = None) -> tuple[int, float]:
        hard_runs = _clamp_env_int("BRIDGE_JOB_MAX_RUNS", DEFAULT_JOB_MAX_RUNS, 1, 1000)
        hard_seconds = _clamp_float_env(
            "BRIDGE_JOB_BUDGET_SECONDS", float(DEFAULT_JOB_BUDGET_SECONDS), 1.0, 86400.0
        )
        run_limit = hard_runs
        if max_runs is not None:
            try:
                requested_runs = int(max_runs)
                if requested_runs > 0:
                    run_limit = min(hard_runs, requested_runs)
            except (TypeError, ValueError):
                pass
        second_limit = hard_seconds
        if budget_seconds is not None:
            try:
                requested_seconds = float(budget_seconds)
                if requested_seconds > 0:
                    second_limit = min(hard_seconds, requested_seconds)
            except (TypeError, ValueError):
                pass
        return run_limit, second_limit

    def _reserve_budget(self, workflow_id: str, run_limit: int, second_limit: float, tool: str) -> dict[str, Any]:
        result: dict[str, Any] = {}
        error: str | None = None

        def mutate(state: dict[str, Any]) -> None:
            nonlocal error
            entry = state["workflows"].setdefault(
                workflow_id, {"runs": 0, "seconds_used": 0.0}
            )
            runs = int(entry.get("runs", 0))
            seconds = float(entry.get("seconds_used", 0.0))
            if runs >= run_limit:
                error = f"workflow {workflow_id!r} reached its job run budget ({run_limit} runs)"
                result.update({"code": "BUDGET_EXCEEDED", "runs_used": runs, "max_runs": run_limit, "seconds_used": round(seconds, 2), "budget_seconds": second_limit})
                return
            if seconds >= second_limit:
                error = f"workflow {workflow_id!r} reached its job time budget ({second_limit:g}s)"
                result.update({"code": "BUDGET_EXCEEDED", "runs_used": runs, "max_runs": run_limit, "seconds_used": round(seconds, 2), "budget_seconds": second_limit})
                return
            entry["runs"] = runs + 1
            result.update(
                {
                    "workflow_id": workflow_id,
                    "runs_used": runs + 1,
                    "max_runs": run_limit,
                    "seconds_used": round(seconds, 2),
                    "budget_seconds": second_limit,
                }
            )

        _update_budget_file(_budget_path(self.ws), mutate)
        if error:
            self.ws._audit(tool, "DENY", {"code": "BUDGET_EXCEEDED", "workflow_id": workflow_id})
            raise BridgeError(error, "BUDGET_EXCEEDED")
        return result

    def _charge_budget(self, job: dict[str, Any]) -> None:
        if job.get("budget_charged"):
            return
        if _normalize_state(job.get("status")) not in TERMINAL_STATES:
            return
        workflow_id = str(job.get("workflow_id") or "default")
        duration = float(job.get("duration_ms") or 0.0) / 1000.0
        charged = {"done": False}

        def mutate(state: dict[str, Any]) -> None:
            entry = state["workflows"].setdefault(
                workflow_id, {"runs": 0, "seconds_used": 0.0}
            )
            entry["seconds_used"] = round(float(entry.get("seconds_used", 0.0)) + max(0.0, duration), 4)
            charged["done"] = True

        try:
            _update_budget_file(_budget_path(self.ws), mutate)
        except OSError:
            return
        if charged["done"]:
            job["budget_charged"] = True
            try:
                self._save_job(job)
            except OSError:
                pass

    def _budget_snapshot(self, workflow_id: str, run_limit: int, second_limit: float) -> dict[str, Any]:
        state = _read_json(_budget_path(self.ws)) or {"workflows": {}}
        entry = (state.get("workflows") or {}).get(workflow_id) or {}
        return {
            "workflow_id": workflow_id,
            "runs_used": int(entry.get("runs", 0)),
            "max_runs": run_limit,
            "seconds_used": round(float(entry.get("seconds_used", 0.0)), 2),
            "budget_seconds": second_limit,
        }

    # -- public API ----------------------------------------------------------
    def start(
        self,
        project: str | None = None,
        operation: str = "test",
        approve: bool = False,
        variant: str | None = None,
        task_id: str | None = None,
        plan_id: str | None = None,
        timeout_seconds: int | None = None,
        workflow_id: str | None = None,
        run_id: str | None = None,
        budget_seconds: int | None = None,
        max_runs: int | None = None,
    ) -> dict[str, Any]:
        """Create or resume one durable job.

        With ``approve=False`` a job is recorded as ``awaiting_approval`` and no
        subprocess starts. With ``approve=True`` all normal policy gates are
        enforced before a detached worker is launched.
        """
        self.ws._require_live("job_start", write=bool(approve))
        op = operation.value if isinstance(operation, Operation) else str(operation or "").strip().lower().replace("-", "_")
        valid_ops = tuple(item.value for item in Operation)
        if op not in valid_ops:
            raise BridgeError(
                f"unsupported operation {operation!r}; expected one of: " + ", ".join(valid_ops),
                "INVALID_OPERATION",
            )
        project_dir, _project_arg = self.runner._resolve_project_dir(project)
        project_rel = self.ws.relative(project_dir)

        # Idempotency by plan_id before doing any side effects.
        if plan_id is not None:
            existing = self._find_job_by_plan(str(plan_id))
            if existing is not None:
                state = _normalize_state(existing.get("status"))
                if state == "awaiting_approval" and approve:
                    # Operator approved a previously staged job.
                    return self._approve_staged_job(
                        existing,
                        timeout_seconds=timeout_seconds,
                        workflow_id=workflow_id,
                        budget_seconds=budget_seconds,
                        max_runs=max_runs,
                        run_id=run_id,
                    )
                self._charge_budget(existing)
                existing["duplicate"] = True
                return existing

        stored_plan: dict[str, Any] | None = None
        if plan_id is not None:
            stored_plan = self.runner._load_plan(str(plan_id))
            if stored_plan.get("project") != project_rel or stored_plan.get("operation") != op:
                raise BridgeError("build plan does not match this project or operation", "INVALID_ARGUMENT")
            if stored_plan.get("status") in {"executing", "executed", "completed"}:
                self.ws._audit("job_start", "DENY", {"code": "PLAN_ALREADY_USED", "plan_id": plan_id})
                raise BridgeError(
                    f"build plan {plan_id} was already executed; create a new plan",
                    "PLAN_ALREADY_USED",
                )
            plan, task, _warnings = self.runner._discover_and_select(
                project,
                op,
                variant=stored_plan.get("requested_variant"),
                task_id=stored_plan.get("selected_task"),
            )
            if plan.get("plan_fingerprint") != stored_plan.get("plan_fingerprint"):
                self.ws._audit("job_start", "DENY", {"code": "PLAN_CHANGED", "plan_id": plan_id})
                raise BridgeError(
                    "the approved build plan changed before execution; create a new plan",
                    "PLAN_CHANGED",
                )
            plan["plan_id"] = stored_plan["plan_id"]
            plan["plan_fingerprint"] = stored_plan["plan_fingerprint"]
            plan["status"] = stored_plan.get("status", "planned")
        else:
            plan, task, _warnings = self.runner._discover_and_select(
                project, op, variant=variant, task_id=task_id
            )

        if task is None:
            reasons = [
                str(entry.get("unavailable_reason") or "")
                for entry in plan.get("tasks", [])
                if entry.get("unavailable_reason")
            ]
            reason = "; ".join(item for item in reasons if item) or plan.get("reason") or "no available task"
            code = "TOOLCHAIN_MISSING" if any("toolchain" in item.lower() for item in reasons) else "TASK_UNAVAILABLE"
            self.ws._audit("job_start", "DENY", {"code": code, "reason": reason})
            raise BridgeError(f"no runnable task for {op!r}: {reason}", code)
        if not bool(getattr(task, "available", True)):
            reason = task.unavailable_reason or "task unavailable"
            code = "TOOLCHAIN_MISSING" if "toolchain" in reason.lower() else "TASK_UNAVAILABLE"
            self.ws._audit("job_start", "DENY", {"code": code, "reason": reason})
            raise BridgeError(f"task {task.task_id!r} is unavailable: {reason}", code)

        try:
            task_cwd = self.ws.resolve(task.cwd or task.project or ".")
        except BridgeError:
            raise
        if not task_cwd.is_dir():
            raise BridgeError(f"task cwd is not a directory: {task.cwd}", "NOT_A_DIRECTORY")
        if not task_cwd.is_relative_to(project_dir):
            self.ws._audit("job_start", "DENY", {"code": "PATH_DENIED", "path": task.cwd})
            raise BridgeError("task working directory escapes the project", "PATH_DENIED")
        timeout = _limit_timeout(self.ws, timeout_seconds, task.timeout_seconds)
        wid = str(workflow_id or "default")
        run_limit, second_limit = self._budget_limits(budget_seconds, max_runs)
        manifest_fingerprints = dict(plan.get("manifest_fingerprints") or {})
        if approve:
            # Policy gates run before any durable job receipt is written.
            rel_parts = project_dir.relative_to(self.ws.root).parts
            if not rel_parts:
                if "." not in self.ws.write_allow:
                    self.ws._audit("job_start", "DENY", {"code": "PATH_DENIED", "path": "."})
                    raise BridgeError("refusing to write/execute the workspace root", "PATH_DENIED")
            elif self.ws.write_allow and rel_parts[0] not in self.ws.write_allow:
                self.ws._audit("job_start", "DENY", {"code": "WRITE_SCOPE", "path": str(rel_parts[0])})
                raise BridgeError(
                    "writes/execution are limited to: " + ", ".join(self.ws.write_allow), "WRITE_SCOPE"
                )
            self.runner._require_operation_allowed(op, "job_start")
            self.ws._require_approval("job_start", True, project_rel)
            if manifest_fingerprints and not _verify_manifests(self.ws.root, manifest_fingerprints):
                self.ws._audit("job_start", "DENY", {"code": "PLAN_CHANGED"})
                raise BridgeError(
                    "the approved build plan changed before execution; create a new plan",
                    "PLAN_CHANGED",
                )
            self._reserve_budget(wid, run_limit, second_limit, "job_start")
        job_id = f"job-{int(time.time())}-{os.urandom(4).hex()}"
        plan_id_value = plan.get("plan_id")
        plan_fingerprint = plan.get("plan_fingerprint")
        job: dict[str, Any] = {
            "job_id": job_id,
            "kind": "job",
            "status": "awaiting_approval" if not approve else "queued",
            "state": "awaiting_approval" if not approve else "queued",
            "approved": bool(approve),
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "finished_at": None,
            "project": project_rel,
            "operation": op,
            "adapter": task.adapter,
            "task_id": task.task_id,
            "variant": str(getattr(task, "variant", "default") or "default"),
            "variant_id": str(getattr(task, "variant", "default") or "default"),
            "target": getattr(task, "target", None),
            "plan_id": plan_id_value,
            "plan_fingerprint": plan_fingerprint,
            "workflow_id": wid,
            "timeout_seconds": timeout,
            "argv": list(task.argv),
            "setup_argv": list(task.setup_argv),
            "command": " ".join(shlex_quote(part) for part in task.argv),
            "setup_command": (
                " ".join(shlex_quote(part) for part in task.setup_argv)
                if task.setup_argv
                else None
            ),
            "cwd": self.ws.relative(task_cwd),
            "source": task.source,
            "trusted": bool(task.trusted),
            "downloads": bool(task.downloads),
            "requires_approval": True,
            "artifacts_expected": list(task.artifacts),
            "manifest_fingerprints": manifest_fingerprints,
            "environment_requirements": plan.get("environment_requirements", []),
            "sandbox": sandbox_status(),
            "pid": None,
            "worker_pid": None,
            "worker_start_time": None,
            "child_pid": None,
            "child_start_time": None,
            "exit_code": None,
            "outcome": None,
            "timed_out": False,
            "cancelled": False,
            "truncated": False,
            "stdout_bytes": 0,
            "stderr_bytes": 0,
            "logs_truncated": False,
            "duration_ms": 0.0,
            "artifacts": [],
            "diagnostics": [],
            "error": None,
            "budget": None,
            "budget_charged": False,
            "run_id": run_id,
        }
        spec = {
            "job_id": job_id,
            "workspace_root": str(self.ws.root),
            "data_dir": str(self.ws.data),
            "write_allow": list(self.ws.write_allow),
            "project": project_rel,
            "operation": op,
            "task_id": task.task_id,
            "variant": str(getattr(task, "variant", "default") or "default"),
            "plan_id": plan_id_value,
            "plan_fingerprint": plan_fingerprint,
            "argv": list(task.argv),
            "setup_argv": list(task.setup_argv),
            "cwd": self.ws.relative(task_cwd),
            "artifacts": list(task.artifacts),
            "env": dict(task.env or {}),
            "manifest_fingerprints": manifest_fingerprints,
            "timeout_seconds": timeout,
            "max_log_bytes": _clamp_env_int(
                "BRIDGE_JOB_LOG_MAX_BYTES", DEFAULT_LOG_LIMIT_BYTES, 1024, MAX_LOG_LIMIT_BYTES
            ),
        }
        self._job_dir(job_id).mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._job_dir(job_id), 0o700)
        except OSError:
            pass
        self._save_job(job)
        _atomic_write_json(self._spec_path(job_id), spec)
        self.ws._audit(
            "job_start",
            "ALLOW" if approve else "STAGED",
            {
                "job_id": job_id,
                "project": project_rel,
                "operation": op,
                "task_id": task.task_id,
                "variant": job["variant"],
                "plan_id": plan_id_value,
                "approved": bool(approve),
            },
        )
        if not approve:
            job["next_action"] = (
                "This job is awaiting explicit operator approval. Re-call job_start with the "
                "same plan_id and approve=true after review."
            )
            return job

        job["budget"] = self._budget_snapshot(wid, run_limit, second_limit)
        self._save_job(job)
        if plan_id_value:
            _update_plan_status(self.ws, str(plan_id_value), "executing")
        # Attempt to launch now when a slot is available, then start the dispatcher
        # if this job or another queued job still needs a worker.
        with self._lock:
            launched = self._maybe_launch(job)
        self._ensure_dispatcher()
        return launched if launched is not None else self._load_job(job_id)

    def _approve_staged_job(
        self,
        job: dict[str, Any],
        *,
        timeout_seconds: int | None = None,
        workflow_id: str | None = None,
        budget_seconds: int | None = None,
        max_runs: int | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        # Re-apply policy gates for the approval transition.
        self.ws._require_live("job_start", write=True)
        plan_id = job.get("plan_id")
        project_dir, _ = self.runner._resolve_project_dir(job.get("project"))
        plan = None
        task = None
        if plan_id:
            stored = self.runner._load_plan(str(plan_id))
            if stored.get("status") in {"executing", "executed", "completed"}:
                raise BridgeError(
                    f"build plan {plan_id} was already executed; create a new plan",
                    "PLAN_ALREADY_USED",
                )
            plan, task, _warnings = self.runner._discover_and_select(
                job.get("project"),
                str(job.get("operation")),
                variant=stored.get("requested_variant"),
                task_id=stored.get("selected_task"),
            )
            if plan.get("plan_fingerprint") != stored.get("plan_fingerprint"):
                self.ws._audit("job_start", "DENY", {"code": "PLAN_CHANGED", "job_id": job.get("job_id")})
                raise BridgeError("the approved build plan changed before execution; create a new plan", "PLAN_CHANGED")
        else:
            plan, task, _warnings = self.runner._discover_and_select(
                job.get("project"), str(job.get("operation")), variant=job.get("variant"), task_id=job.get("task_id")
            )
            if task is None or task.task_id != job.get("task_id"):
                raise BridgeError("the staged job task is no longer available", "TASK_UNAVAILABLE")
        if task is None:
            raise BridgeError("the staged job task is no longer available", "TASK_UNAVAILABLE")
        if not bool(getattr(task, "available", True)):
            reason = task.unavailable_reason or "task unavailable"
            code = "TOOLCHAIN_MISSING" if "toolchain" in reason.lower() else "TASK_UNAVAILABLE"
            self.ws._audit("job_start", "DENY", {"code": code, "reason": reason, "job_id": job.get("job_id")})
            raise BridgeError(f"task {task.task_id!r} is unavailable: {reason}", code)
        if plan.get("plan_fingerprint") != job.get("plan_fingerprint"):
            self.ws._audit("job_start", "DENY", {"code": "PLAN_CHANGED", "job_id": job.get("job_id")})
            raise BridgeError("the approved build plan changed before execution; create a new plan", "PLAN_CHANGED")
        rel_parts = project_dir.relative_to(self.ws.root).parts
        if not rel_parts:
            if "." not in self.ws.write_allow:
                raise BridgeError("refusing to write/execute the workspace root", "PATH_DENIED")
        elif self.ws.write_allow and rel_parts[0] not in self.ws.write_allow:
            self.ws._audit("job_start", "DENY", {"code": "WRITE_SCOPE", "path": str(rel_parts[0])})
            raise BridgeError("writes/execution are limited to: " + ", ".join(self.ws.write_allow), "WRITE_SCOPE")
        op = str(job.get("operation"))
        self.runner._require_operation_allowed(op, "job_start")
        self.ws._require_approval("job_start", True, self.ws.relative(project_dir))
        if job.get("manifest_fingerprints") and not _verify_manifests(self.ws.root, job["manifest_fingerprints"]):
            self.ws._audit("job_start", "DENY", {"code": "PLAN_CHANGED", "job_id": job.get("job_id")})
            raise BridgeError("the approved build plan changed before execution; create a new plan", "PLAN_CHANGED")
        wid = str(workflow_id or job.get("workflow_id") or "default")
        run_limit, second_limit = self._budget_limits(budget_seconds, max_runs)
        budget = self._reserve_budget(wid, run_limit, second_limit, "job_start")
        job["approved"] = True
        job["status"] = "queued"
        job["state"] = "queued"
        job["workflow_id"] = wid
        job["budget"] = self._budget_snapshot(wid, run_limit, second_limit)
        if timeout_seconds is not None:
            job["timeout_seconds"] = _limit_timeout(self.ws, timeout_seconds, task.timeout_seconds)
        if run_id is not None:
            job["run_id"] = run_id
        self._save_job(job)
        # Persist updated timeout into the worker spec.
        spec = _read_json(self._spec_path(str(job["job_id"]))) or {}
        spec["timeout_seconds"] = job["timeout_seconds"]
        _atomic_write_json(self._spec_path(str(job["job_id"])), spec)
        if plan_id:
            _update_plan_status(self.ws, str(plan_id), "executing")
        with self._lock:
            launched = self._maybe_launch(job)
        self._ensure_dispatcher()
        return launched if launched is not None else self._load_job(str(job["job_id"]))

    def status(self, job_id: str) -> dict[str, Any]:
        self.ws._require_live("job_status", write=False)
        job = self._load_job(job_id)
        job = self._reconcile_job(job)
        self._charge_budget(job)
        return self._with_pagination_hint(job)

    def get(self, job_id: str) -> dict[str, Any]:
        return self.status(job_id)

    inspect = status

    def list(self, limit: int = 50, project: str | None = None) -> dict[str, Any]:
        self.ws._require_live("job_list", write=False)
        try:
            limit_value = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit_value = 50
        jobs = []
        for job in self._iter_jobs():
            job = self._reconcile_job(job)
            self._charge_budget(job)
            if project is not None and job.get("project") != project:
                continue
            jobs.append(job)
        jobs.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        jobs = jobs[:limit_value]
        self._ensure_dispatcher()
        return {
            "jobs": [self._with_pagination_hint(job) for job in jobs],
            "count": len(jobs),
            "states": list(VALID_JOB_STATES),
            "observed_at": utc_now(),
        }

    def output(
        self,
        job_id: str,
        stream: str = "stdout",
        offset: int = 0,
        max_chars: int = MAX_OUTPUT_CHARS,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        self.ws._require_live("job_output", write=False)
        job = self._load_job(job_id)
        stream_name = str(stream or "stdout").strip().lower()
        if stream_name not in {"stdout", "stderr"}:
            raise BridgeError("stream must be 'stdout' or 'stderr'", "INVALID_ARGUMENT")
        try:
            limit = max(1, min(int(max_chars), MAX_OUTPUT_CHARS))
        except (TypeError, ValueError):
            limit = MAX_OUTPUT_CHARS
        start = 0
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.strip().startswith("chars:"):
                raise BridgeError("cursor must look like chars:<n>", "INVALID_ARGUMENT")
            try:
                start = int(cursor.strip().split(":", 1)[1])
            except ValueError:
                raise BridgeError("invalid output cursor", "INVALID_ARGUMENT") from None
        else:
            try:
                start = int(offset)
            except (TypeError, ValueError):
                start = 0
        if start < 0:
            raise BridgeError("offset must be non-negative", "INVALID_ARGUMENT")
        log_path = self._job_dir(job_id) / f"{stream_name}.log"
        raw = b""
        try:
            if log_path.is_file():
                raw = log_path.read_bytes()
        except OSError:
            raw = b""
        text = raw.decode("utf-8", "replace")
        total_chars = len(text)
        chunk = text[start : start + limit]
        next_start = start + len(chunk)
        has_more = next_start < total_chars
        return {
            "job_id": job_id,
            "stream": stream_name,
            "status": _normalize_state(job.get("status")),
            "output": chunk,
            "content": chunk,
            "chars": len(chunk),
            "total_chars": total_chars,
            "bytes": len(raw),
            "offset": start,
            "next_offset": next_start if has_more else None,
            "next_cursor": f"chars:{next_start}" if has_more else None,
            "has_more": has_more,
            "log_truncated": bool(job.get("logs_truncated")),
            "observed_at": utc_now(),
        }

    def cancel(self, job_id: str, approve: bool = False) -> dict[str, Any]:
        self.ws._require_live("job_cancel", write=True)
        job = self._load_job(job_id)
        self.ws._require_approval(
            "job_cancel",
            approve,
            job_id,
            project=str(job.get("project") or "."),
            operation=job.get("operation"),
            plan_id=job.get("plan_id"),
            plan_fingerprint=job.get("plan_fingerprint"),
            task_id=job.get("task_id"),
        )
        state = _normalize_state(job.get("status"))
        if state in TERMINAL_STATES:
            return {
                "ok": True,
                "job_id": job_id,
                "status": state,
                "already_terminal": True,
                "message": f"job is already {state}",
            }
        if state == "awaiting_approval":
            job["status"] = "cancelled"
            job["state"] = "cancelled"
            job["cancelled"] = True
            job["outcome"] = "cancelled"
            job["finished_at"] = utc_now()
            job["duration_ms"] = 0.0
            self._save_job(job)
            if job.get("plan_id"):
                _update_plan_status(self.ws, str(job["plan_id"]), "cancelled")
            return {"ok": True, "job_id": job_id, "status": "cancelled", "outcome": "cancelled"}

        worker_pid = job.get("worker_pid")
        worker_start = job.get("worker_start_time")
        child_pid = job.get("child_pid")
        child_start = job.get("child_start_time")
        deadline = time.monotonic() + 5.0
        if state == "queued" and not _identity_alive(worker_pid, worker_start):
            job["status"] = "cancelled"
            job["state"] = "cancelled"
            job["approved"] = job.get("approved")
            job["cancelled"] = True
            job["outcome"] = "cancelled"
            job["finished_at"] = utc_now()
            self._save_job(job)
            if job.get("plan_id"):
                _update_plan_status(self.ws, str(job["plan_id"]), "cancelled")
            return {"ok": True, "job_id": job_id, "status": "cancelled", "outcome": "cancelled"}

        # Ask the worker supervisor to cancel; it owns child cleanup.
        if _signal_identity(worker_pid, worker_start, signal.SIGTERM):
            while time.monotonic() < deadline:
                current = _read_json(self._job_path(job_id)) or job
                if _normalize_state(current.get("status")) in TERMINAL_STATES:
                    # Give the OS a moment to reap process identities, then
                    # report what is actually observable rather than assumed.
                    for _ in range(20):
                        if not _identity_alive(child_pid, child_start) and not _identity_alive(
                            worker_pid, worker_start
                        ):
                            break
                        time.sleep(0.05)
                    still_children = _identity_alive(child_pid, child_start)
                    still_worker = _identity_alive(worker_pid, worker_start)
                    if still_children:
                        _signal_group_identity(child_pid, child_start, signal.SIGKILL)
                    if still_worker:
                        _signal_identity(worker_pid, worker_start, signal.SIGKILL)
                    result = self._cancel_result(job_id, current)
                    result["cleanup_verified"] = not (
                        _identity_alive(child_pid, child_start) or _identity_alive(worker_pid, worker_start)
                    )
                    return result
                if not _identity_alive(worker_pid, worker_start):
                    break
                time.sleep(0.05)
        # Escalate only to verified identities.
        if _identity_alive(worker_pid, worker_start):
            _signal_identity(worker_pid, worker_start, signal.SIGKILL)
        if _identity_alive(child_pid, child_start):
            _signal_group_identity(child_pid, child_start, signal.SIGTERM)
            time.sleep(0.2)
        if _identity_alive(child_pid, child_start):
            _signal_group_identity(child_pid, child_start, signal.SIGKILL)
        # Give the OS a moment to reap.
        for _ in range(20):
            if not _identity_alive(child_pid, child_start) and not _identity_alive(worker_pid, worker_start):
                break
            time.sleep(0.05)
        current = _read_json(self._job_path(job_id)) or job
        cleaned = not _identity_alive(child_pid, child_start) and not _identity_alive(worker_pid, worker_start)
        if _normalize_state(current.get("status")) not in TERMINAL_STATES:
            current["status"] = "cancelled"
            current["state"] = "cancelled"
            current["cancelled"] = True
            current["outcome"] = "cancelled"
            current["finished_at"] = utc_now()
            current["cleanup_verified"] = cleaned
            self._save_job(current)
            if current.get("plan_id"):
                _update_plan_status(self.ws, str(current["plan_id"]), "cancelled")
        result = self._cancel_result(job_id, current)
        result["cleanup_verified"] = cleaned
        return result

    def _cancel_result(self, job_id: str, job: dict[str, Any]) -> dict[str, Any]:
        self._charge_budget(job)
        state = _normalize_state(job.get("status"))
        return {
            "ok": state == "cancelled",
            "job_id": job_id,
            "status": state,
            "outcome": job.get("outcome"),
            "cancelled": state == "cancelled",
            "timed_out": bool(job.get("timed_out")),
            "exit_code": job.get("exit_code"),
        }

    def reconcile(self) -> dict[str, Any]:
        """Reconcile durable jobs whose worker/process is no longer alive."""
        self.ws._require_live("job_reconcile", write=False)
        changes: list[dict[str, Any]] = []
        for job in self._iter_jobs():
            before = _normalize_state(job.get("status"))
            after_job = self._reconcile_job(job)
            self._charge_budget(after_job)
            after = _normalize_state(after_job.get("status"))
            if after != before:
                changes.append(
                    {
                        "job_id": after_job.get("job_id"),
                        "from": before,
                        "to": after,
                        "reason": after_job.get("reconcile_reason"),
                    }
                )
        self._ensure_dispatcher()
        return {
            "ok": True,
            "checked": len(list(self._iter_jobs())),
            "changes": changes,
            "observed_at": utc_now(),
        }

    def _reconcile_job(self, job: dict[str, Any]) -> dict[str, Any]:
        state = _normalize_state(job.get("status"))
        if state not in {"queued", "running", "verifying"}:
            return job
        result = _read_json(self._result_path(str(job["job_id"])))
        if result is not None and result.get("status"):
            merged = dict(job)
            merged.update(result)
            merged["reconciled"] = True
            self._save_job(merged)
            return merged
        worker_alive = _identity_alive(job.get("worker_pid"), job.get("worker_start_time"))
        child_alive = _identity_alive(job.get("child_pid"), job.get("child_start_time"))
        if worker_alive or child_alive:
            return job
        if state == "queued":
            # A queued job without a worker is waiting for a slot, not uncertain.
            return job
        job["status"] = "outcome_unknown"
        job["state"] = "outcome_unknown"
        job["outcome"] = "outcome_unknown"
        job["reconcile_reason"] = "worker process is not alive and no result was written"
        job["finished_at"] = utc_now()
        self._save_job(job)
        if job.get("plan_id"):
            _update_plan_status(self.ws, str(job["plan_id"]), "outcome_unknown")
        return job

    # -- dispatch ------------------------------------------------------------
    def _max_concurrent(self) -> int:
        return _clamp_env_int("BRIDGE_JOB_MAX_CONCURRENT", DEFAULT_MAX_CONCURRENT, 1, 8)

    def _active_count(self) -> int:
        count = 0
        for job in self._iter_jobs():
            state = _normalize_state(job.get("status"))
            if state in {"running", "verifying"}:
                if _identity_alive(job.get("worker_pid"), job.get("worker_start_time")) or _identity_alive(
                    job.get("child_pid"), job.get("child_start_time")
                ):
                    count += 1
        return count

    def _ensure_dispatcher(self) -> None:
        with self._lock:
            if self._dispatcher is not None and self._dispatcher.is_alive():
                return
            self._stop_dispatcher.clear()
            thread = threading.Thread(
                target=self._dispatch_loop, name="bridge-job-dispatcher", daemon=True
            )
            self._dispatcher = thread
            thread.start()

    def _dispatch_loop(self) -> None:
        while not self._stop_dispatcher.is_set():
            try:
                with self._lock:
                    for job in self._iter_jobs():
                        if _normalize_state(job.get("status")) != "queued" or not job.get("approved"):
                            continue
                        if self._active_count() >= self._max_concurrent():
                            break
                        self._launch_worker(job)
                    pending = any(
                        _normalize_state(job.get("status")) == "queued" and job.get("approved")
                        for job in self._iter_jobs()
                    )
                    if not pending and self._active_count() == 0:
                        return
            except Exception:  # noqa: BLE001 - dispatcher must stay alive
                pass
            time.sleep(0.15)

    def _maybe_launch(self, job: dict[str, Any]) -> dict[str, Any] | None:
        if self._active_count() >= self._max_concurrent():
            job = self._load_job(str(job["job_id"]))
            job["status"] = "queued"
            job["state"] = "queued"
            job["queue_position"] = self._active_count() + 1
            self._save_job(job)
            return job
        launched = self._launch_worker(job)
        return launched

    def _launch_worker(self, job: dict[str, Any]) -> dict[str, Any] | None:
        job_id = str(job["job_id"])
        spec_path = self._spec_path(job_id)
        spec = _read_json(spec_path)
        if spec is None:
            job["status"] = "failed"
            job["state"] = "failed"
            job["outcome"] = "failed"
            job["error"] = "worker spec is missing"
            job["finished_at"] = utc_now()
            self._save_job(job)
            return job
        lock_path = self._job_dir(job_id) / "launch.lock"
        try:
            lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return self._load_job(job_id)
        try:
            os.close(lock_fd)
            current = self._load_job(job_id)
            if _normalize_state(current.get("status")) != "queued":
                return current
            env = _worker_env(self.ws, spec)
            src_root = str(Path(__file__).resolve().parents[1])
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = src_root + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
            log_dir = self._job_dir(job_id)
            try:
                proc = subprocess.Popen(  # noqa: S603 - fixed interpreter argv
                    [sys.executable, "-m", "bridge.jobs", "--worker", str(spec_path)],
                    cwd=str(self.ws.root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                current["status"] = "failed"
                current["state"] = "failed"
                current["outcome"] = "failed"
                current["error"] = f"cannot launch worker: {type(exc).__name__}: {exc}"
                current["finished_at"] = utc_now()
                self._save_job(current)
                return current
            # Merge with any early worker updates instead of overwriting them.
            fresh = _read_json(self._job_path(job_id)) or current
            fresh["worker_pid"] = proc.pid
            fresh["pid"] = proc.pid
            fresh["worker_start_time"] = fresh.get("worker_start_time") or _proc_start_time(proc.pid)
            if _normalize_state(fresh.get("status")) in {"queued", "running", "awaiting_approval"}:
                fresh["status"] = "running"
                fresh["state"] = "running"
            fresh.setdefault("started_at", utc_now())
            fresh["launch_note"] = f"worker logs in {log_dir}"
            self._save_job(fresh)
            # Reap the detached worker when it exits so it does not linger as a zombie.
            threading.Thread(target=proc.wait, name=f"bridge-job-reap-{job_id}", daemon=True).start()
            self.ws._audit(
                "job_start",
                "ALLOW",
                {"job_id": job_id, "worker_pid": proc.pid, "plan_id": fresh.get("plan_id")},
            )
            return fresh
        finally:
            try:
                lock_path.unlink()
            except OSError:
                pass

    def _with_pagination_hint(self, job: dict[str, Any]) -> dict[str, Any]:
        data = dict(job)
        data["job_id"] = str(job.get("job_id"))
        state = _normalize_state(job.get("status"))
        data["status"] = state
        data["state"] = state
        data["terminal"] = state in TERMINAL_STATES
        data["streams"] = {
            "stdout": {"offset": 0, "max_chars": MAX_OUTPUT_CHARS, "tool": "job_output"},
            "stderr": {"offset": 0, "max_chars": MAX_OUTPUT_CHARS, "tool": "job_output"},
        }
        if state in ACTIVE_STATES and data.get("logs_truncated"):
            data["logs_truncated"] = True
        return data


# -- helpers shared with the worker -----------------------------------------


def shlex_quote(value: Any) -> str:
    import shlex

    return shlex.quote(str(value))


def _verify_manifests(root: Path, fingerprints: dict[str, Any]) -> bool:
    if not isinstance(fingerprints, dict):
        return True
    for rel, expected in fingerprints.items():
        if not isinstance(rel, str) or not isinstance(expected, str):
            return False
        candidate = (root / rel).resolve()
        try:
            if not candidate.is_relative_to(root):
                return False
            current = _sha256_file(candidate)
        except OSError:
            return False
        if current != expected:
            return False
    return True


def _worker_env(ws: Workspace, spec: dict[str, Any]) -> dict[str, str]:
    env = safe_child_env(os.environ)
    env["BRIDGE_DATA_DIR"] = str(ws.data)
    env["BRIDGE_WORKSPACE"] = str(ws.root)
    env["BRIDGE_READ_ONLY"] = "false"
    env["BRIDGE_KILL_SWITCH"] = "false"
    env["BRIDGE_WRITE_ALLOW"] = ",".join(spec.get("write_allow") or ws.write_allow)
    env["PYTHONUNBUFFERED"] = "1"
    return env


class _LogWriter:
    """Bounded UTF-8 log file writer used by the worker stream pumps."""

    def __init__(self, path: Path, limit_bytes: int) -> None:
        self.path = path
        self.limit_bytes = max(1024, int(limit_bytes))
        self._lock = threading.Lock()
        self.total_bytes = 0
        self.written_bytes = 0
        self.truncated = False
        self._handle = path.open("wb")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self.total_bytes += len(chunk)
            room = self.limit_bytes - self.written_bytes
            if room > 0:
                part = chunk[:room]
                self._handle.write(part)
                self._handle.flush()
                self.written_bytes += len(part)
            if len(chunk) > max(0, room):
                self.truncated = True

    def close(self) -> None:
        with self._lock:
            try:
                self._handle.close()
            except OSError:
                pass


def _pump(stream: Any, writer: _LogWriter, worker: "_Worker") -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", "replace")
            writer.feed(chunk)
            worker.bump_progress()
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _terminate_child(proc: subprocess.Popen[bytes]) -> bool:
    if proc.poll() is not None:
        try:
            proc.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return True
    pid = proc.pid
    start = _proc_start_time(pid)
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None or (start is not None and _identity_alive(pid, start)):
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    # Verify no identity-matched process remains in the group.
    if start:
        for _ in range(20):
            if not _identity_alive(pid, start):
                break
            time.sleep(0.05)
    return proc.poll() is not None


class _Worker:
    """Worker supervisor executed in a detached process."""

    def __init__(self, spec_path: Path) -> None:
        self.spec_path = spec_path
        spec = _read_json(spec_path)
        if spec is None:
            raise RuntimeError(f"job spec is missing or invalid: {spec_path}")
        self.spec = spec
        self.job_id = str(spec["job_id"])
        self.root = Path(str(spec["workspace_root"])).resolve()
        data_dir = str(spec["data_dir"])
        os.environ["BRIDGE_DATA_DIR"] = data_dir
        os.environ["BRIDGE_READ_ONLY"] = "false"
        os.environ["BRIDGE_KILL_SWITCH"] = "false"
        os.environ["BRIDGE_WORKSPACE"] = str(self.root)
        os.environ["BRIDGE_WRITE_ALLOW"] = ",".join(spec.get("write_allow") or [])
        self.ws = Workspace(
            root=self.root,
            read_only=False,
            kill_switch=False,
            write_allow=tuple(spec.get("write_allow") or ()),
        )
        self.job_dir = self.ws.data / "jobs" / self.job_id
        self.job_path = self.job_dir / "job.json"
        self.result_path = self.job_dir / "result.json"
        self.job = _read_json(self.job_path) or {
            "job_id": self.job_id,
            "status": "running",
            "state": "running",
            "created_at": utc_now(),
        }
        self.cancel_event = threading.Event()
        self.child: subprocess.Popen[bytes] | None = None
        self.out_writer: _LogWriter | None = None
        self.err_writer: _LogWriter | None = None
        self._last_progress = time.monotonic()
        self._progress_lock = threading.Lock()
        self._pending_progress = False
        self.stdout_bytes = 0
        self.stderr_bytes = 0
        self.truncated = False
        self.started = time.perf_counter()
        self.terminated_by_signal = False

    def bump_progress(self) -> None:
        with self._progress_lock:
            self._pending_progress = True

    def _save(self, **updates: Any) -> None:
        self.job.update(updates)
        self.job["job_id"] = self.job_id
        self.job["updated_at"] = utc_now()
        _atomic_write_json(self.job_path, self.job)

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        self.terminated_by_signal = True
        self.cancel_event.set()

    def _ensure_commands(self) -> None:
        for item in ("argv", "setup_argv"):
            values = self.spec.get(item) or []
            if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
                raise BridgeError(f"job spec has invalid {item}", "INVALID_ARGUMENT")

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        try:
            self._ensure_commands()
            self._save(
                status="running",
                state="running",
                started_at=utc_now(),
                worker_pid=os.getpid(),
                worker_start_time=_proc_start_time(os.getpid()),
            )
            if not _verify_manifests(self.root, self.spec.get("manifest_fingerprints") or {}):
                return self._finish_failure("plan_changed", "manifests changed before execution", stage="verify")
            cwd = self.ws.resolve(str(self.spec.get("cwd") or "."))
            if not cwd.is_dir() or not cwd.is_relative_to(self.root):
                return self._finish_failure("path_denied", "job working directory is unavailable", stage="verify")
            env = _safe_task_env(self.ws, self.spec.get("env") or {})
            write_paths = self._write_paths(cwd)
            timeout = float(self.spec.get("timeout_seconds") or 120)
            deadline = time.monotonic() + max(1.0, timeout)
            log_limit = int(self.spec.get("max_log_bytes") or DEFAULT_LOG_LIMIT_BYTES)
            self.out_writer = _LogWriter(self.job_dir / "stdout.log", log_limit)
            self.err_writer = _LogWriter(self.job_dir / "stderr.log", log_limit)
            setup_result: dict[str, Any] | None = None
            main_result: dict[str, Any] | None = None
            stage = "main"
            try:
                setup_argv = list(self.spec.get("setup_argv") or [])
                if setup_argv:
                    setup_result = self._run_argv(
                        setup_argv, cwd=cwd, env=env, write_paths=write_paths, deadline=deadline, stage="setup"
                    )
                    if setup_result["outcome"] != "ok":
                        stage = "setup"
                if setup_result is None or setup_result["outcome"] == "ok":
                    if self.cancel_event.is_set():
                        main_result = self._cancelled_result("main")
                    elif time.monotonic() >= deadline:
                        main_result = self._timeout_result("main")
                    else:
                        main_result = self._run_argv(
                            list(self.spec.get("argv") or []),
                            cwd=cwd,
                            env=env,
                            write_paths=write_paths,
                            deadline=deadline,
                            stage="main",
                        )
            finally:
                if self.out_writer is not None:
                    self.stdout_bytes = self.out_writer.total_bytes
                    self.truncated = self.truncated or self.out_writer.truncated
                    self.out_writer.close()
                if self.err_writer is not None:
                    self.stderr_bytes = self.err_writer.total_bytes
                    self.truncated = self.truncated or self.err_writer.truncated
                    self.err_writer.close()

            final = main_result if main_result is not None else setup_result
            if final is None:
                final = {
                    "stage": "main",
                    "outcome": "failed",
                    "exit_code": None,
                    "timed_out": False,
                    "cancelled": False,
                    "error": "job produced no step result",
                }
            duration = time.perf_counter() - self.started
            self._save(status="verifying", state="verifying", stage=final.get("stage", stage))
            artifacts = _artifact_report(self.ws, cwd, list(self.spec.get("artifacts") or []))
            diagnostics = _parse_diagnostics(self.ws, self.job_dir, self.root)
            outcome = final["outcome"]
            exit_code = final.get("exit_code")
            timed_out = bool(final.get("timed_out"))
            cancelled = bool(final.get("cancelled"))
            if outcome == "cancelled":
                status = "cancelled"
            elif outcome == "ok" and exit_code == 0:
                status = "completed"
            else:
                status = "failed"
            result = {
                "job_id": self.job_id,
                "status": status,
                "state": status,
                "outcome": outcome,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "cancelled": cancelled,
                "truncated": bool(self.truncated),
                "logs_truncated": bool(self.truncated),
                "stdout_bytes": self.stdout_bytes,
                "stderr_bytes": self.stderr_bytes,
                "duration_ms": round(duration * 1000, 1),
                "artifacts": artifacts,
                "diagnostics": diagnostics,
                "error": final.get("error"),
                "stage": final.get("stage", stage),
                "setup_exit_code": setup_result.get("exit_code") if setup_result else None,
                "setup_outcome": setup_result.get("outcome") if setup_result else None,
                "sandbox": self.job.get("sandbox"),
                "finished_at": utc_now(),
                "plan_id": self.spec.get("plan_id"),
                "plan_fingerprint": self.spec.get("plan_fingerprint"),
                "command": " ".join(shlex_quote(part) for part in (self.spec.get("argv") or [])),
                "cwd": self.spec.get("cwd"),
            }
            _atomic_write_json(self.result_path, result)
            self._save(**{k: result[k] for k in (
                "status", "state", "outcome", "exit_code", "timed_out", "cancelled",
                "truncated", "logs_truncated", "stdout_bytes", "stderr_bytes",
                "duration_ms", "artifacts", "diagnostics", "error", "stage",
                "finished_at",
            )})
            _update_plan_status(self.ws, self.spec.get("plan_id"), status if status in {"completed", "failed", "cancelled"} else "executed")
            try:
                run_record = dict(result)
                run_record.update(
                    {
                        "kind": "job",
                        "project": self.spec.get("project"),
                        "operation": self.spec.get("operation"),
                        "task_id": self.spec.get("task_id"),
                        "variant": self.spec.get("variant"),
                        "run_id": self.job.get("run_id"),
                    }
                )
                self.ws._append(self.ws.runs_path, run_record)
            except Exception:  # noqa: BLE001
                pass
            self.ws._audit(
                "job_run",
                "ALLOW" if status == "completed" else "FAILED",
                {"job_id": self.job_id, "status": status, "exit_code": exit_code, "outcome": outcome},
            )
            return 0 if status in {"completed", "cancelled"} else 1
        except Exception as exc:  # noqa: BLE001 - durable failure receipt
            return self._finish_failure("failed", f"{type(exc).__name__}: {str(exc)[:300]}", stage="worker")

    def _finish_failure(self, outcome: str, message: str, *, stage: str) -> int:
        duration = time.perf_counter() - self.started
        result = {
            "job_id": self.job_id,
            "status": "failed",
            "state": "failed",
            "outcome": outcome,
            "exit_code": None,
            "timed_out": False,
            "cancelled": False,
            "truncated": bool(self.truncated),
            "logs_truncated": bool(self.truncated),
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "duration_ms": round(duration * 1000, 1),
            "artifacts": [],
            "diagnostics": [],
            "error": message,
            "stage": stage,
            "finished_at": utc_now(),
            "plan_id": self.spec.get("plan_id"),
            "plan_fingerprint": self.spec.get("plan_fingerprint"),
        }
        try:
            _atomic_write_json(self.result_path, result)
        except OSError:
            pass
        try:
            self._save(**result)
        except OSError:
            pass
        _update_plan_status(self.ws, self.spec.get("plan_id"), "failed")
        try:
            self.ws._audit(
                "job_run",
                "DENY",
                {"job_id": self.job_id, "code": outcome.upper(), "error": message[:200]},
            )
        except Exception:  # noqa: BLE001
            pass
        return 1

    def _write_paths(self, cwd: Path) -> list[Path]:
        paths: list[Path] = []
        for name in self.ws.write_allow:
            if name in {"", ".", ".."} or "/" in name or "\\" in name:
                continue
            candidate = (self.ws.root / name).resolve()
            if candidate.is_relative_to(self.ws.root) and candidate.is_dir():
                paths.append(candidate)
        if cwd.is_relative_to(self.ws.root) and cwd.is_dir() and cwd not in paths:
            paths.append(cwd)
        return paths

    def _cancelled_result(self, stage: str) -> dict[str, Any]:
        return {
            "stage": stage,
            "outcome": "cancelled",
            "exit_code": None,
            "timed_out": False,
            "cancelled": True,
            "error": "cancelled",
        }

    def _timeout_result(self, stage: str) -> dict[str, Any]:
        return {
            "stage": stage,
            "outcome": "timed_out",
            "exit_code": None,
            "timed_out": True,
            "cancelled": False,
            "error": "timed_out",
        }

    def _run_argv(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        write_paths: list[Path],
        deadline: float,
        stage: str,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        if not argv:
            return {"stage": stage, "outcome": "failed", "exit_code": None, "timed_out": False, "cancelled": False, "error": "empty command"}
        sandbox_handles: list[Any] = []
        try:
            try:
                command = prepare_command(
                    argv,
                    workspace_root=self.ws.root,
                    cwd=cwd,
                    write_paths=write_paths,
                    env=env,
                    allow_unisolated=False,
                    allow_network=False,
                )
            except SandboxError as exc:
                code = getattr(exc, "code", "SANDBOX_UNAVAILABLE")
                raise BridgeError(f"job sandbox unavailable: {getattr(exc, 'message', str(exc))}", str(code)) from exc
            sandbox_handles.append(command)
            sandbox_info = {
                "backend": command.backend,
                "available": True,
                "isolated": bool(command.isolated),
                "network": command.network,
            }
            self._save(sandbox=sandbox_info)
            executable = argv[0]
            check_executable = executable
            if check_executable and ("/" in check_executable or os.sep in check_executable):
                exe_path = Path(check_executable)
                if not exe_path.is_absolute():
                    exe_path = cwd / exe_path
                exe_exists = exe_path.is_file()
            else:
                exe_exists = shutil.which(check_executable, path=env.get("PATH")) is not None
            if not exe_exists:
                raise FileNotFoundError(f"command not found: {executable}")
            proc = subprocess.Popen(  # noqa: S603 - validated adapter argv
                list(command.argv),
                cwd=str(cwd),
                env=dict(command.env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
            )
            self.child = proc
            child_start = _proc_start_time(proc.pid)
            self._save(child_pid=proc.pid, child_start_time=child_start, stage=stage)
            assert self.out_writer is not None and self.err_writer is not None
            threads = [
                threading.Thread(target=_pump, args=(proc.stdout, self.out_writer, self), daemon=True),
                threading.Thread(target=_pump, args=(proc.stderr, self.err_writer, self), daemon=True),
            ]
            for thread in threads:
                thread.start()
            timed_out = False
            cancelled = False
            exit_code: int | None = None
            while True:
                if self.cancel_event.is_set():
                    cancelled = True
                    _terminate_child(proc)
                    break
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    timed_out = True
                    _terminate_child(proc)
                    break
                try:
                    exit_code = proc.wait(timeout=min(0.1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    if self._pending_progress:
                        with self._progress_lock:
                            self._pending_progress = False
                        try:
                            self._save(
                                stdout_bytes=self.out_writer.total_bytes,
                                stderr_bytes=self.err_writer.total_bytes,
                                logs_truncated=bool(self.out_writer.truncated or self.err_writer.truncated),
                            )
                        except OSError:
                            pass
                    continue
                except OSError as exc:
                    raise BridgeError(f"cannot wait for job process: {exc}", "JOB_FAILED") from exc
            if cancelled or timed_out:
                exit_code = proc.poll()
            for thread in threads:
                thread.join(timeout=2.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._save(
                stdout_bytes=self.out_writer.total_bytes,
                stderr_bytes=self.err_writer.total_bytes,
                logs_truncated=bool(self.out_writer.truncated or self.err_writer.truncated),
            )
            if cancelled:
                outcome = "cancelled"
            elif timed_out:
                outcome = "timed_out"
            elif exit_code == 0:
                outcome = "ok"
            else:
                outcome = "nonzero_exit"
            return {
                "stage": stage,
                "outcome": outcome,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "cancelled": cancelled,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": "cancelled" if cancelled else "timed_out" if timed_out else None,
            }
        except FileNotFoundError as exc:
            message = f"command not found: {exc}"
            self._write_error(message)
            return {
                "stage": stage,
                "outcome": "command_missing",
                "exit_code": None,
                "timed_out": False,
                "cancelled": False,
                "error": message,
            }
        except (OSError, BridgeError) as exc:
            message = getattr(exc, "message", None) or f"{type(exc).__name__}: {str(exc)[:200]}"
            self._write_error(message)
            return {
                "stage": stage,
                "outcome": "failed",
                "exit_code": None,
                "timed_out": False,
                "cancelled": False,
                "error": message,
            }
        finally:
            self.child = None
            for handle in sandbox_handles:
                cleanup = getattr(handle, "cleanup", None)
                if callable(cleanup):
                    try:
                        cleanup()
                    except Exception:  # noqa: BLE001
                        pass

    def _write_error(self, message: str) -> None:
        if self.err_writer is not None:
            self.err_writer.feed((message + "\n").encode("utf-8", "replace"))
        else:
            try:
                with (self.job_dir / "stderr.log").open("ab") as handle:
                    handle.write((message + "\n").encode("utf-8", "replace"))
            except OSError:
                pass


def _parse_diagnostics(ws: Workspace, job_dir: Path, root: Path) -> list[dict[str, Any]]:
    try:
        from .build_runner import parse_diagnostics

        parts: list[str] = []
        for name in ("stdout.log", "stderr.log"):
            path = job_dir / name
            if path.is_file():
                try:
                    parts.append(path.read_text(encoding="utf-8", errors="replace")[-200_000:])
                except OSError:
                    pass
        return [item.to_dict() for item in parse_diagnostics("\n".join(parts), root)][:200]
    except Exception:  # noqa: BLE001
        return []


def worker_main(spec_path: Path) -> int:
    try:
        worker = _Worker(spec_path)
    except Exception as exc:  # noqa: BLE001
        try:
            spec = _read_json(spec_path) or {}
            job_id = str(spec.get("job_id") or "")
            if job_id and JOB_ID_RE.match(job_id):
                data_dir = Path(str(spec.get("data_dir") or "")).expanduser()
                if str(data_dir) and data_dir.is_dir():
                    job_path = data_dir / "jobs" / job_id / "job.json"
                    job = _read_json(job_path) or {"job_id": job_id}
                    job.update(
                        {
                            "status": "failed",
                            "state": "failed",
                            "outcome": "failed",
                            "error": f"worker failed to start: {type(exc).__name__}: {str(exc)[:250]}",
                            "finished_at": utc_now(),
                        }
                    )
                    _atomic_write_json(job_path, job)
        except Exception:  # noqa: BLE001
            pass
        print(f"job worker failed: {exc}", file=sys.stderr)
        return 1
    return worker.run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tim MCP bridge durable job worker")
    parser.add_argument("--worker", required=True, help="path to job spec JSON")
    args = parser.parse_args(argv)
    return worker_main(Path(args.worker).expanduser().resolve())


__all__ = ["JobManager", "VALID_JOB_STATES", "TERMINAL_STATES", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
