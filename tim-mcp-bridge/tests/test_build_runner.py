"""Contract tests for the typed build runner, workflow budget and local preview."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge import build_runner as build_runner_module  # noqa: E402
from bridge.build_runner import BuildRunner, parse_diagnostics  # noqa: E402
from bridge.contracts import BuildTask, ProjectInfo  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "BRIDGE_DATA_DIR",
        "BRIDGE_ALLOWED_OPERATIONS",
        "BRIDGE_ALLOW_OPERATIONS",
        "BRIDGE_TASK_MAX_RUNS",
        "BRIDGE_TASK_BUDGET_SECONDS",
        "BRIDGE_SANDBOX",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "main.py").write_text("print('hello')\n", encoding="utf-8")
    (workspace / "other").mkdir()
    return workspace


class FakeAdapters:
    def __init__(self, workspace_root: Path, tasks: list[BuildTask], validation: dict[str, list[str]] | None = None):
        self.workspace_root = workspace_root
        self._tasks = tasks
        self._validation = validation or {}

    def detect_projects(self) -> list[ProjectInfo]:
        return [ProjectInfo(path="app", name="app", adapters=["fake"], ecosystems=["python"])]

    def tasks(self, project: str | None = None, operation: str | None = None) -> list[BuildTask]:
        result = list(self._tasks)
        if project is not None:
            result = [t for t in result if t.project == project]
        if operation is not None:
            result = [t for t in result if str(t.operation) == operation]
        return result

    def catalog(self) -> dict:
        return {
            "adapters": [
                {
                    "id": "fake",
                    "name": "Fake adapter",
                    "ecosystems": ["python"],
                    "status": "verified",
                }
            ],
            "toolchains": [{"name": "python", "installed": True, "version": "test"}],
        }

    def validate_task(self, task: BuildTask) -> list[str]:
        return list(self._validation.get(task.task_id, []))


def make_task(task_id: str, operation: str, argv: list[str], *, cwd: str = "app", project: str = "app", **kwargs) -> BuildTask:
    return BuildTask(
        task_id=task_id,
        project=project,
        adapter="fake",
        operation=operation,
        label=f"{project}:{operation}",
        argv=tuple(argv),
        cwd=cwd,
        **kwargs,
    )


def make_runner(root: Path, tasks: list[BuildTask], *, read_only: bool = False, allow: tuple[str, ...] = ("app",), validation: dict[str, list[str]] | None = None):
    ws = Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=allow)
    adapters = FakeAdapters(root, tasks, validation)
    return ws, BuildRunner(ws, adapters), adapters


def _wait_for_pidfile(pidfile: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pidfile.is_file() and pidfile.read_text(encoding="utf-8").strip().isdigit():
            return int(pidfile.read_text(encoding="utf-8").strip())
        time.sleep(0.02)
    raise AssertionError("timed-out test child did not write its pid file")


def _assert_dead(pid: int, timeout: float = 3.0) -> None:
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


def test_plan_shows_command_and_cwd_without_executing(root: Path):
    marker = root / "app" / "born.txt"
    code = "from pathlib import Path; Path('born.txt').write_text('x')"
    task = make_task(
        "t1",
        "test",
        [sys.executable, "-c", code],
        setup_argv=(sys.executable, "-c", "print('configure')"),
        trusted=False,
        downloads=True,
    )
    _ws, runner, _adapters = make_runner(root, [task])

    plan = runner.plan("app", "test")
    assert plan["available"] is True
    assert plan["selected_task"] == "t1"
    assert plan["cwd"] == "app"
    assert shlex.split(plan["command"]) == [sys.executable, "-c", code]
    assert shlex.split(plan["setup_command"]) == [sys.executable, "-c", "print('configure')"]
    assert plan["requires_approval"] is True
    assert plan["approval_required"] is True
    assert plan["tasks"][0]["requires_approval"] is True
    assert not marker.exists()


def test_plan_reports_unavailable_toolchain_task(root: Path, monkeypatch: pytest.MonkeyPatch):
    task = make_task(
        "t1",
        "build",
        ["go", "build", "./..."],
        available=False,
        unavailable_reason="toolchain missing: go",
    )
    _ws, runner, _adapters = make_runner(root, [task])
    plan = runner.plan("app", "build")
    assert plan["available"] is False
    assert plan["selected_task"] is None
    assert "toolchain" in plan["tasks"][0]["unavailable_reason"]
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "build")
    with pytest.raises(BridgeError) as excinfo:
        runner.run("app", "build", approve=True)
    assert excinfo.value.code == "TOOLCHAIN_MISSING"


def test_read_only_refuses_build_run(root: Path, monkeypatch: pytest.MonkeyPatch):
    marker = root / "app" / "ran.txt"
    task = make_task("t1", "test", [sys.executable, "-c", "from pathlib import Path; Path('ran.txt').write_text('x')"])
    _ws, runner, _adapters = make_runner(root, [task], read_only=True)
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    with pytest.raises(BridgeError) as excinfo:
        runner.run("app", "test", approve=True)
    assert excinfo.value.code == "READ_ONLY"
    assert not marker.exists()


def test_operation_allowlist_is_required(root: Path, monkeypatch: pytest.MonkeyPatch):
    task = make_task("t1", "test", [sys.executable, "-c", "pass"])
    _ws, runner, _adapters = make_runner(root, [task])

    with pytest.raises(BridgeError) as missing:
        runner.run("app", "test", approve=True)
    assert missing.value.code == "OPERATION_NOT_ALLOWED"
    assert "BRIDGE_ALLOWED_OPERATIONS" in missing.value.message

    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "lint")
    with pytest.raises(BridgeError) as wrong:
        runner.run("app", "test", approve=True)
    assert wrong.value.code == "OPERATION_NOT_ALLOWED"

    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "lint,test")
    result = runner.run("app", "test", approve=True)
    assert result["ok"] is True
    assert result["exit_code"] == 0


def test_approval_required_for_execution(root: Path, monkeypatch: pytest.MonkeyPatch):
    marker = root / "app" / "ran.txt"
    task = make_task("t1", "test", [sys.executable, "-c", "from pathlib import Path; Path('ran.txt').write_text('x')"])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    with pytest.raises(BridgeError) as excinfo:
        runner.run("app", "test", approve=False)
    assert excinfo.value.code == "APPROVAL_REQUIRED"
    assert not marker.exists()


def test_write_scope_denied_outside_allowed_projects(root: Path, monkeypatch: pytest.MonkeyPatch):
    task = make_task(
        "t1",
        "test",
        [sys.executable, "-c", "pass"],
        cwd="other",
        project="other",
    )
    _ws, runner, _adapters = make_runner(root, [task], allow=("app",))
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    with pytest.raises(BridgeError) as excinfo:
        runner.run("other", "test", approve=True)
    assert excinfo.value.code == "WRITE_SCOPE"


def test_run_returns_real_exit_code_diagnostics_and_artifact(root: Path, monkeypatch: pytest.MonkeyPatch):
    fail_code = "import sys; print('app/main.py:3:5: error: broken'); sys.exit(3)"
    fail_task = make_task("fail", "test", [sys.executable, "-c", fail_code])
    _ws, runner, _adapters = make_runner(root, [fail_task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    failed = runner.run("app", "test", approve=True)
    assert failed["status"] == "completed"
    assert failed["outcome"] == "nonzero_exit"
    assert failed["exit_code"] == 3
    assert failed["nonzero_exit"] is True
    assert failed["ok"] is False
    diagnostics = failed["diagnostics"]
    assert diagnostics
    first = diagnostics[0]
    assert first["severity"] == "error"
    assert first["path"] == "app/main.py"
    assert first["line"] == 3
    assert first["column"] == 5
    assert "broken" in first["message"]

    build_code = (
        "from pathlib import Path; "
        "Path('out.txt').write_text('artifact-data'); "
        "print('BUILD-OK')"
    )
    build_task = make_task(
        "build",
        "build",
        [sys.executable, "-c", build_code],
        artifacts=("out.txt",),
    )
    _ws2, runner2, _adapters2 = make_runner(root, [build_task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "build")
    built = runner2.run("app", "build", approve=True)
    assert built["ok"] is True
    assert built["exit_code"] == 0
    assert built["artifacts"]
    artifact = built["artifacts"][0]
    assert artifact["exists"] is True
    assert artifact["bytes"] == len("artifact-data")
    assert artifact["sha256"] == hashlib.sha256(b"artifact-data").hexdigest()
    assert artifact["path"] == "app/out.txt"


def test_run_bounds_output_and_keeps_final_lines(root: Path, monkeypatch: pytest.MonkeyPatch):
    code = (
        "import sys\n"
        "for i in range(30000):\n"
        "    print(f'line-{i:05d}')\n"
        "print('FINAL-LINE-MARKER')\n"
    )
    task = make_task("big", "test", [sys.executable, "-c", code])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    result = runner.run("app", "test", approve=True)
    assert result["ok"] is True
    assert result["truncated"] is True
    assert len(result["stdout"]) <= 20_000
    assert "FINAL-LINE-MARKER" in result["stdout"]
    assert "line-00000" not in result["stdout"]
    assert result["stdout_bytes"] > 20_000


def test_setup_runs_first_and_setup_failure_stops_main(root: Path, monkeypatch: pytest.MonkeyPatch):
    marker = root / "app" / "setup.marker"
    main_marker = root / "app" / "main.marker"
    setup_code = f"from pathlib import Path; Path({str(marker)!r}).write_text('ok')"
    main_code = (
        f"from pathlib import Path; assert Path({str(marker)!r}).is_file(); "
        f"Path({str(main_marker)!r}).write_text('main')"
    )
    task = make_task(
        "setup-ok",
        "build",
        [sys.executable, "-c", main_code],
        setup_argv=(sys.executable, "-c", setup_code),
    )
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "build")
    result = runner.run("app", "build", approve=True)
    assert result["ok"] is True
    assert marker.is_file() and main_marker.is_file()

    fail_setup = make_task(
        "setup-fail",
        "build",
        [sys.executable, "-c", "from pathlib import Path; Path('should-not-exist').write_text('x')"],
        setup_argv=(sys.executable, "-c", "import sys; print('setup exploded'); sys.exit(4)"),
    )
    _ws2, runner2, _adapters2 = make_runner(root, [fail_setup])
    failed = runner2.run("app", "build", approve=True)
    assert failed["ok"] is False
    assert failed["stage"] == "setup"
    assert failed["exit_code"] == 4
    assert failed["setup_exit_code"] == 4
    assert "setup exploded" in failed["stderr"] or "setup exploded" in failed["stdout"]
    assert not (root / "app" / "should-not-exist").exists()


def test_timeout_kills_child_and_keeps_tail(root: Path, monkeypatch: pytest.MonkeyPatch):
    pidfile = root / "app" / "timeout.pid"
    code = (
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "print('started', flush=True)\n"
        "time.sleep(30)\n"
    )
    task = make_task("slow", "test", [sys.executable, "-c", code])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    started = time.monotonic()
    result = runner.run("app", "test", approve=True, timeout_seconds=1)
    elapsed = time.monotonic() - started
    assert result["status"] == "timed_out"
    assert result["timed_out"] is True
    assert result["exit_code"] is None
    assert "started" in result["stdout"]
    assert elapsed < 8
    pid = _wait_for_pidfile(pidfile)
    _assert_dead(pid)


def test_cancel_kills_running_child_and_marks_run_cancelled(root: Path, monkeypatch: pytest.MonkeyPatch):
    pidfile = root / "app" / "cancel.pid"
    code = (
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "print('started', flush=True)\n"
        "time.sleep(30)\n"
    )
    task = make_task("cancellable", "test", [sys.executable, "-c", code])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")

    results: list[dict] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(runner.run("app", "test", approve=True, timeout_seconds=30))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    pid = _wait_for_pidfile(pidfile)
    run_id = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with build_runner_module._ACTIVE_LOCK:
            ids = list(build_runner_module._ACTIVE_RUNS)
        if ids:
            run_id = ids[0]
            break
        time.sleep(0.02)
    assert run_id is not None
    cancelled = runner.cancel(run_id, approve=True)
    assert cancelled["status"] == "cancelled"
    thread.join(timeout=10)
    assert not errors, errors
    assert results
    result = results[0]
    assert result["status"] == "cancelled"
    assert result["cancelled"] is True
    assert result["ok"] is False
    _assert_dead(pid)


def test_missing_command_is_reported_without_spawn(root: Path, monkeypatch: pytest.MonkeyPatch):
    task = make_task("missing", "test", ["definitely-not-a-real-builder-command-xyz"])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    result = runner.run("app", "test", approve=True)
    assert result["status"] == "command_missing"
    assert result["ok"] is False
    assert result["exit_code"] is None


def test_workflow_budget_limits_runs(root: Path, monkeypatch: pytest.MonkeyPatch):
    task = make_task("fast", "test", [sys.executable, "-c", "pass"])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    first = runner.run("app", "test", approve=True, workflow_id="wf", max_runs=1)
    assert first["ok"] is True
    assert first["budget"]["runs_used"] == 1
    assert first["budget"]["max_runs"] == 1
    with pytest.raises(BridgeError) as excinfo:
        runner.run("app", "test", approve=True, workflow_id="wf", max_runs=1)
    assert excinfo.value.code == "BUDGET_EXCEEDED"
    before = time.monotonic()
    assert time.monotonic() - before < 1


def test_workflow_budget_limits_time(root: Path, monkeypatch: pytest.MonkeyPatch):
    task = make_task("fast", "test", [sys.executable, "-c", "pass"])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    first = runner.run("app", "test", approve=True, workflow_id="time-wf", budget_seconds=0.001)
    assert first["ok"] is True
    with pytest.raises(BridgeError) as excinfo:
        runner.run("app", "test", approve=True, workflow_id="time-wf", budget_seconds=0.001)
    assert excinfo.value.code == "BUDGET_EXCEEDED"


def test_preview_binds_loopback_only_and_stops(root: Path, monkeypatch: pytest.MonkeyPatch):
    dist = root / "app" / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<h1>preview-ok</h1>", encoding="utf-8")
    task = make_task("fast", "test", [sys.executable, "-c", "pass"])
    ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "preview")

    with pytest.raises(BridgeError) as denied:
        runner.preview_start("app", port=0, approve=False)
    assert denied.value.code == "APPROVAL_REQUIRED"

    started = runner.preview_start("app", port=0, approve=True)
    assert started["host"] == "127.0.0.1"
    assert started["status"] == "running"
    assert started["url"].startswith("http://127.0.0.1:")
    with urllib.request.urlopen(started["url"], timeout=5) as response:
        assert b"preview-ok" in response.read()
    stopped = runner.preview_stop(started["preview_id"], approve=True)
    assert stopped["status"] == "stopped"
    with pytest.raises((urllib.error.URLError, OSError)):
        urllib.request.urlopen(started["url"], timeout=1)

    ws.read_only = True
    with pytest.raises(BridgeError) as read_only:
        runner.preview_start("app", port=0, approve=True)
    assert read_only.value.code == "READ_ONLY"


def test_preview_blocks_protected_files_and_escaping_symlinks(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    dist = root / "app" / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("preview-ok", encoding="utf-8")
    (dist / ".env").write_text("SECRET=1", encoding="utf-8")
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
    (dist / "leak.txt").symlink_to(outside)
    task = make_task("fast", "test", [sys.executable, "-c", "pass"])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "preview")
    started = runner.preview_start("app", port=0, approve=True)
    try:
        with urllib.request.urlopen(started["url"], timeout=5) as response:
            listing = response.read().decode("utf-8")
        assert "preview-ok" in listing
        assert ".env" not in listing
        assert "leak.txt" not in listing
        for path in (".env", "leak.txt"):
            with pytest.raises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(started["url"] + path, timeout=5)
            assert denied.value.code == 404
    finally:
        runner.preview_stop(started["preview_id"], approve=True)


def test_artifact_report_ignores_protected_and_escaping_symlinks(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
    (root / "app" / "leak.txt").symlink_to(outside)
    (root / "app" / ".env").write_text("SECRET=1", encoding="utf-8")
    task = make_task(
        "fast",
        "test",
        [sys.executable, "-c", "pass"],
        artifacts=(".env", "leak.txt"),
    )
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    result = runner.run("app", "test", approve=True)
    assert result["ok"] is True, result
    artifacts = result["artifacts"]
    assert len(artifacts) == 2
    assert all(item["exists"] is False for item in artifacts)
    assert all(item.get("sha256") is None for item in artifacts)
    assert "OUTSIDE-SECRET" not in json.dumps(result)


def test_preview_requires_named_preview_operation(root: Path, monkeypatch: pytest.MonkeyPatch):
    (root / "app" / "dist").mkdir()
    (root / "app" / "dist" / "index.html").write_text("ok", encoding="utf-8")
    task = make_task("fast", "test", [sys.executable, "-c", "pass"])
    _ws, runner, _adapters = make_runner(root, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    with pytest.raises(BridgeError) as excinfo:
        runner.preview_start("app", port=0, approve=True)
    assert excinfo.value.code == "OPERATION_NOT_ALLOWED"


def test_adapters_catalog_is_read_only(root: Path):
    task = make_task("fast", "test", [sys.executable, "-c", "pass"])
    _ws, runner, _adapters = make_runner(root, [task], read_only=True)
    report = runner.adapters_catalog("app")
    assert report["adapters"][0]["id"] == "fake"
    assert report["projects"][0]["path"] == "app"
    assert report["project"] == "app"
    assert report["tasks"]
    assert "sandbox" in report


def test_parse_diagnostics_patterns():
    text = "\n".join(
        [
            "src/lib.rs: not a location",
            "error[E0308]: mismatched types",
            "  --> src/lib.rs:12:9",
            "src/app.ts(4,7): error TS2322: Type mismatch",
            "web/app.js:2:1 - warning Use const (prefer-const)",
            "FAILED tests/test_x.py::test_bad - AssertionError: boom",
            "C:\\work\\app.c:8:3: fatal error: missing.h: No such file",
        ]
    )
    diags = parse_diagnostics(text)
    codes = {(d.path, d.line, d.code) for d in diags}
    assert ("src/lib.rs", 12, "E0308") in codes
    assert ("src/app.ts", 4, "TS2322") in codes
    assert any(d.code == "prefer-const" for d in diags)
    assert any(d.source == "pytest" for d in diags)
