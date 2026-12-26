"""Real-subprocess tests for the durable asynchronous job runtime."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.jobs import JobManager, _proc_start_time  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="job process-group tests need POSIX")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test,build")
    monkeypatch.setenv("BRIDGE_JOB_MAX_CONCURRENT", "2")
    monkeypatch.setenv("BRIDGE_JOB_MAX_SECONDS", "20")
    monkeypatch.delenv("BRIDGE_JOB_MAX_RUNS", raising=False)
    monkeypatch.delenv("BRIDGE_JOB_BUDGET_SECONDS", raising=False)
    monkeypatch.setenv("BRIDGE_DATA_DIR", "")
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)


def _has_node() -> bool:
    return any(
        os.access(Path(directory) / "node", os.X_OK)
        for directory in os.environ.get("PATH", "").split(os.pathsep)
        if directory
    )


skip_no_node = pytest.mark.skipif(not _has_node(), reason="node is required for job fixture scripts")


def make_workspace(tmp_path: Path, scripts: dict[str, str], *, read_only: bool = False) -> tuple[Path, Workspace]:
    root = tmp_path / "ws"
    app = root / "app"
    app.mkdir(parents=True)
    (app / "package.json").write_text(
        json.dumps({"name": "jobapp", "version": "1.0.0", "scripts": scripts}),
        encoding="utf-8",
    )
    ws = Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=("app",))
    return root, ws


def wait_for_job(jm: JobManager, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = jm.status(job_id)
        if last.get("terminal"):
            return last
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not finish in {timeout}s; last state={last}")


def wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def assert_dead(pid: int, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        time.sleep(0.05)
    pytest.fail(f"process {pid} is still alive")


@skip_no_node
def test_awaiting_approval_does_not_execute_until_explicit_approval(tmp_path: Path) -> None:
    marker = "ran.txt"
    script = f"node -e \"require('fs').writeFileSync('{marker}', 'ran'); console.log('MARKER-RAN')\""
    root, ws = make_workspace(tmp_path, {"test": script})
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    staged = jm.start("app", "test", approve=False, plan_id=plan["plan_id"])
    assert staged["status"] == "awaiting_approval"
    assert staged["approved"] is False
    time.sleep(0.4)
    assert not (root / "app" / marker).exists()
    assert jm.status(staged["job_id"])["status"] == "awaiting_approval"
    job_path = ws.data / "jobs" / staged["job_id"] / "job.json"
    assert stat.S_IMODE((ws.data / "jobs" / staged["job_id"]).stat().st_mode) == 0o700
    assert stat.S_IMODE(job_path.stat().st_mode) == 0o600

    approved = jm.start("app", "test", approve=True, plan_id=plan["plan_id"])
    assert approved["job_id"] == staged["job_id"]
    done = wait_for_job(jm, staged["job_id"])
    assert done["status"] == "completed"
    assert done["outcome"] == "ok"
    assert done["exit_code"] == 0
    assert (root / "app" / marker).read_text(encoding="utf-8") == "ran"


@skip_no_node
def test_approved_job_streams_real_output_and_paginates(tmp_path: Path) -> None:
    script = (
        "node -e \"console.log('STREAM-START'); setInterval(()=>{}, 1000)\""
    )
    root, ws = make_workspace(tmp_path, {"test": script})
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    job = jm.start("app", "test", approve=True, plan_id=plan["plan_id"], timeout_seconds=10)
    assert job["status"] in {"running", "queued"}
    assert wait_until(
        lambda: "STREAM-START" in jm.output(job["job_id"], max_chars=2000)["output"],
        timeout=10.0,
    )
    live = jm.status(job["job_id"])
    assert live["status"] in {"running", "verifying"}
    assert wait_until(lambda: jm.status(job["job_id"]).get("stdout_bytes", 0) > 0, timeout=3.0)

    first = jm.output(job["job_id"], max_chars=6)
    assert first["output"] == "STREAM"
    assert first["has_more"] is True
    assert first["next_cursor"].startswith("chars:")
    second = jm.output(job["job_id"], cursor=first["next_cursor"], max_chars=100)
    assert second["output"].startswith("-START")
    assert second["offset"] == 6
    jm.cancel(job["job_id"], approve=True)
    done = wait_for_job(jm, job["job_id"])
    assert done["status"] == "cancelled"


@skip_no_node
def test_cancel_requires_approval_and_helper_validates_arguments(tmp_path: Path) -> None:
    root, ws = make_workspace(tmp_path, {"test": "node -e \"setTimeout(()=>{}, 2000)\""})
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    job = jm.start("app", "test", approve=True, plan_id=plan["plan_id"])
    try:
        with pytest.raises(BridgeError) as denied:
            jm.cancel(job["job_id"], approve=False)
        assert denied.value.code == "APPROVAL_REQUIRED"
        with pytest.raises(BridgeError) as bad_id:
            jm.status("../escape")
        assert bad_id.value.code == "INVALID_ARGUMENT"
        with pytest.raises(BridgeError) as bad_stream:
            jm.output(job["job_id"], stream="combined")
        assert bad_stream.value.code == "INVALID_ARGUMENT"
    finally:
        jm.cancel(job["job_id"], approve=True)


@skip_no_node
def test_cancel_kills_process_group_without_orphans(tmp_path: Path) -> None:
    long_script = """
const {spawn} = require('child_process');
const fs = require('fs');
const cp = spawn(process.execPath, ['-e', 'setInterval(()=>{}, 1000)'], {stdio: 'ignore'});
fs.writeFileSync('child.pid', String(cp.pid));
console.log('child-started', cp.pid);
setInterval(() => {}, 1000);
"""
    root, ws = make_workspace(tmp_path, {"test": "node long.js"})
    (root / "app" / "long.js").write_text(long_script, encoding="utf-8")
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    job = jm.start("app", "test", approve=True, plan_id=plan["plan_id"], timeout_seconds=10)
    pid_file = root / "app" / "child.pid"
    assert wait_until(pid_file.exists, timeout=10.0), "child pid file was not written"
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    assert wait_until(
        lambda: "child-started" in jm.output(job["job_id"], max_chars=4000)["output"],
        timeout=10.0,
    )
    result = jm.cancel(job["job_id"], approve=True)
    assert result["status"] == "cancelled"
    assert result["cancelled"] is True
    assert result.get("cleanup_verified") is True
    done = wait_for_job(jm, job["job_id"])
    assert done["status"] == "cancelled"
    assert done["outcome"] == "cancelled"
    assert done["timed_out"] is False
    assert_dead(child_pid)


@skip_no_node
def test_timeout_is_failed_timed_out_and_cleans_child(tmp_path: Path) -> None:
    long_script = """
const {spawn} = require('child_process');
const fs = require('fs');
const cp = spawn(process.execPath, ['-e', 'setInterval(()=>{}, 1000)'], {stdio: 'ignore'});
fs.writeFileSync('child.pid', String(cp.pid));
setInterval(() => {}, 1000);
"""
    root, ws = make_workspace(tmp_path, {"test": "node long.js"})
    (root / "app" / "long.js").write_text(long_script, encoding="utf-8")
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    job = jm.start("app", "test", approve=True, plan_id=plan["plan_id"], timeout_seconds=1)
    pid_file = root / "app" / "child.pid"
    assert wait_until(pid_file.exists, timeout=10.0)
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    done = wait_for_job(jm, job["job_id"], timeout=12.0)
    assert done["status"] == "failed"
    assert done["outcome"] == "timed_out"
    assert done["timed_out"] is True
    assert done["cancelled"] is False
    assert done["exit_code"] is not None
    assert_dead(child_pid)


@skip_no_node
def test_reconcile_marks_dead_worker_outcome_unknown_only(tmp_path: Path) -> None:
    root, ws = make_workspace(tmp_path, {"test": "node -e \"console.log('ok')\""})
    jm = JobManager(ws)
    # A durable running job whose recorded worker identity no longer exists.
    dead_id = "job-1000-deadbeef"
    jm._job_dir(dead_id).mkdir(parents=True, exist_ok=True)
    jm._save_job(
        {
            "job_id": dead_id,
            "status": "running",
            "state": "running",
            "worker_pid": 999_999_999,
            "worker_start_time": "12345",
            "created_at": "2026-01-01T00:00:00+00:00",
        }
    )
    reconciled = jm.reconcile()
    assert any(item["job_id"] == dead_id and item["to"] == "outcome_unknown" for item in reconciled["changes"])
    state = jm.status(dead_id)
    assert state["status"] == "outcome_unknown"
    assert state["outcome"] == "outcome_unknown"
    assert state["terminal"] is True

    # A job whose identity matches a live process must not be marked unknown.
    live_id = "job-1000-livecafe"
    jm._job_dir(live_id).mkdir(parents=True, exist_ok=True)
    jm._save_job(
        {
            "job_id": live_id,
            "status": "running",
            "state": "running",
            "worker_pid": os.getpid(),
            "worker_start_time": _proc_start_time(os.getpid()),
            "created_at": "2026-01-01T00:00:00+00:00",
        }
    )
    live = jm.status(live_id)
    assert live["status"] == "running"


@skip_no_node
def test_duplicate_plan_start_does_not_reexecute(tmp_path: Path) -> None:
    script = (
        "node -e \"const fs=require('fs');"
        "let n=0; try{n=+fs.readFileSync('count.txt','utf8')}catch(e){};"
        "fs.writeFileSync('count.txt', String(n+1)); console.log('RUN-'+ (n+1))\""
    )
    root, ws = make_workspace(tmp_path, {"test": script})
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    first = jm.start("app", "test", approve=True, plan_id=plan["plan_id"])
    done = wait_for_job(jm, first["job_id"])
    assert done["status"] == "completed"
    duplicate = jm.start("app", "test", approve=True, plan_id=plan["plan_id"])
    assert duplicate["duplicate"] is True
    assert duplicate["job_id"] == first["job_id"]
    assert duplicate["status"] == "completed"
    time.sleep(0.3)
    assert (root / "app" / "count.txt").read_text(encoding="utf-8") == "1"

    # A client restart with a fresh JobManager must also deduplicate.
    jm2 = JobManager(ws)
    again = jm2.start("app", "test", approve=True, plan_id=plan["plan_id"])
    assert again.get("duplicate") is True
    assert again["job_id"] == first["job_id"]
    assert (root / "app" / "count.txt").read_text(encoding="utf-8") == "1"


@skip_no_node
def test_manifest_change_after_plan_rejected_before_execution(tmp_path: Path) -> None:
    marker = "should-not-run.txt"
    script = f"node -e \"require('fs').writeFileSync('{marker}', 'bad')\""
    root, ws = make_workspace(tmp_path, {"test": script})
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    manifest = root / "app" / "package.json"
    manifest.write_text(manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(BridgeError) as stale:
        jm.start("app", "test", approve=True, plan_id=plan["plan_id"])
    assert stale.value.code == "PLAN_CHANGED"
    time.sleep(0.3)
    assert not (root / "app" / marker).exists()
    assert jm.list()["count"] == 0


@skip_no_node
def test_artifact_identity_and_bounded_logs(tmp_path: Path) -> None:
    script = (
        "node -e \"const fs=require('fs');"
        "fs.mkdirSync('dist',{recursive:true});"
        "fs.writeFileSync('dist/out.txt','artifact-data');"
        "console.log('BUILD-OK')\""
    )
    root, ws = make_workspace(tmp_path, {"build": script})
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "build")
    job = jm.start("app", "build", approve=True, plan_id=plan["plan_id"])
    done = wait_for_job(jm, job["job_id"])
    assert done["status"] == "completed"
    assert done["argv"][0] in {"npm", "node"}
    assert done["cwd"] == "app"
    assert done["sandbox"]["isolated"] is True
    by_path = {item["path"]: item for item in done["artifacts"]}
    artifact = by_path["app/dist/out.txt"]
    assert artifact["exists"] is True
    assert artifact["bytes"] == len("artifact-data")
    assert artifact["sha256"] == hashlib.sha256(b"artifact-data").hexdigest()
    out = jm.output(job["job_id"])
    assert "BUILD-OK" in out["output"]


@skip_no_node
def test_missing_toolchain_is_reported_without_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, ws = make_workspace(tmp_path, {"test": "node -e \"process.exit(0)\""})
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    assert plan["available"] is False
    assert "toolchain missing" in (plan.get("reason") or "").lower() or any(
        "toolchain" in str(entry.get("unavailable_reason") or "").lower() for entry in plan["tasks"]
    )
    with pytest.raises(BridgeError) as missing:
        jm.start("app", "test", approve=True)
    assert missing.value.code == "TOOLCHAIN_MISSING"
    assert jm.list()["count"] == 0


@skip_no_node
def test_budget_persists_across_manager_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_JOB_MAX_RUNS", "1")
    root, ws = make_workspace(tmp_path, {"test": "node -e \"console.log('budget-ok')\""})
    jm = JobManager(ws)
    first_plan = jm.runner.plan("app", "test")
    job = jm.start("app", "test", approve=True, plan_id=first_plan["plan_id"])
    done = wait_for_job(jm, job["job_id"])
    assert done["status"] == "completed"
    budget_file = ws.data / "jobs" / "budget.json"
    assert budget_file.is_file()
    persisted = json.loads(budget_file.read_text(encoding="utf-8"))
    assert persisted["workflows"]["default"]["runs"] >= 1

    jm2 = JobManager(ws)
    second_plan = jm2.runner.plan("app", "test")
    with pytest.raises(BridgeError) as exceeded:
        jm2.start("app", "test", approve=True, plan_id=second_plan["plan_id"])
    assert exceeded.value.code == "BUDGET_EXCEEDED"


@skip_no_node
def test_read_only_refuses_approved_job_and_reconciliation_lists_states(tmp_path: Path) -> None:
    marker = "ro.txt"
    script = f"node -e \"require('fs').writeFileSync('{marker}','x')\""
    root, ws = make_workspace(tmp_path, {"test": script}, read_only=True)
    jm = JobManager(ws)
    plan = jm.runner.plan("app", "test")
    with pytest.raises(BridgeError) as denied:
        jm.start("app", "test", approve=True, plan_id=plan["plan_id"])
    assert denied.value.code == "READ_ONLY"
    assert not (root / "app" / marker).exists()
    staged = jm.start("app", "test", approve=False, plan_id=plan["plan_id"])
    assert staged["status"] == "awaiting_approval"
    listing = jm.list()
    assert "awaiting_approval" in listing["states"]
    assert listing["count"] == 1
