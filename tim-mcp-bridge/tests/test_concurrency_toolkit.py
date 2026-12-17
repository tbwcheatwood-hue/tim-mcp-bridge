"""Concurrency and race regression tests for the merged toolkit."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge import build_runner as build_runner_module  # noqa: E402
from bridge import editing as editing_module  # noqa: E402
from bridge.build_runner import BuildRunner  # noqa: E402
from bridge.contracts import BuildTask, Permission, ProjectInfo  # noqa: E402
from bridge.editing import EditingService  # noqa: E402
from bridge.mcp_imports import McpImportManager  # noqa: E402
from bridge.registry import ToolRegistry  # noqa: E402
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


class _FakeAdapters:
    def __init__(self, workspace_root: Path, tasks: list[BuildTask]) -> None:
        self.workspace_root = workspace_root
        self._tasks = tasks

    def detect_projects(self) -> list[ProjectInfo]:
        return [ProjectInfo(path="app", name="app", adapters=["fake"], ecosystems=["python"])]

    def tasks(self, project: str | None = None, operation: str | None = None) -> list[BuildTask]:
        result = list(self._tasks)
        if project is not None:
            result = [item for item in result if item.project == project]
        if operation is not None:
            result = [item for item in result if str(item.operation) == operation]
        return result

    def catalog(self) -> dict:
        return {
            "adapters": [
                {"id": "fake", "name": "Fake adapter", "ecosystems": ["python"], "status": "verified"}
            ],
            "toolchains": [{"name": "python", "installed": True, "version": "test"}],
        }

    def validate_task(self, task: BuildTask) -> list[str]:
        return []


def _task(task_id: str, operation: str, argv: list[str]) -> BuildTask:
    return BuildTask(
        task_id=task_id,
        project="app",
        adapter="fake",
        operation=operation,
        label=f"app:{operation}",
        argv=tuple(argv),
        cwd="app",
    )


def _runner(tmp_path: Path, tasks: list[BuildTask]) -> tuple[Path, Workspace, BuildRunner]:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    return root, ws, BuildRunner(ws, _FakeAdapters(root, tasks))


def _run_threads(targets):
    barrier = threading.Barrier(len(targets))
    results: list[object] = [None] * len(targets)
    errors: list[BaseException | None] = [None] * len(targets)

    def run(index: int, target) -> None:
        try:
            barrier.wait(timeout=5)
            results[index] = target()
        except BaseException as exc:  # noqa: BLE001 - captured for assertions
            errors[index] = exc

    threads = [
        threading.Thread(target=run, args=(index, target), daemon=True)
        for index, target in enumerate(targets)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    return results, errors


# -- parallel build runs ------------------------------------------------------


def test_parallel_build_runs_finish_and_clean_active_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = (
        "import os, time\n"
        "time.sleep(0.15)\n"
        "print('parallel-ok')\n"
    )
    task = _task("parallel", "test", [sys.executable, "-c", code])
    _root, _ws, runner = _runner(tmp_path, [task])
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")

    def start(run_id: str):
        def call():
            return runner.run(
                "app",
                "test",
                approve=True,
                timeout_seconds=10,
                run_id=run_id,
            )

        return call

    results, errors = _run_threads([start("parallel-a"), start("parallel-b")])
    assert errors == [None, None]
    for result in results:
        assert isinstance(result, dict)
        assert result["ok"] is True, result
        assert result["exit_code"] == 0
        assert "parallel-ok" in result["stdout"]
    assert {result["run_id"] for result in results} == {"parallel-a", "parallel-b"}
    active = {
        key
        for key in build_runner_module._ACTIVE_RUNS
        if key in {"parallel-a", "parallel-b"}
    }
    assert active == set()

    # A completed run id may be reused after cleanup.
    reused = runner.run("app", "test", approve=True, timeout_seconds=10, run_id="parallel-a")
    assert reused["ok"] is True and reused["exit_code"] == 0


# -- parallel previews --------------------------------------------------------


def test_parallel_preview_start_and_stop_are_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task("fast", "test", [sys.executable, "-c", "pass"])
    root, _ws, runner = _runner(tmp_path, [task])
    dist = root / "app" / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("parallel-preview", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "preview")

    starts, start_errors = _run_threads(
        [
            lambda: runner.preview_start("app", port=0, approve=True),
            lambda: runner.preview_start("app", port=0, approve=True),
            lambda: runner.preview_start("app", port=0, approve=True),
        ]
    )
    assert start_errors == [None, None, None]
    previews = [result for result in starts if isinstance(result, dict)]
    assert len(previews) == 3
    assert len({item["preview_id"] for item in previews}) == 3
    assert len({item["port"] for item in previews}) == 3
    try:
        for item in previews:
            assert item["host"] == "127.0.0.1"
            with urllib.request.urlopen(item["url"], timeout=5) as response:
                assert response.read() == b"parallel-preview"
        stops, stop_errors = _run_threads(
            [
                (lambda preview_id=item["preview_id"]: runner.preview_stop(preview_id, approve=True))
                for item in previews
            ]
        )
        assert stop_errors == [None, None, None]
        assert all(isinstance(item, dict) and item["status"] == "stopped" for item in stops)
        for item in previews:
            with pytest.raises((urllib.error.URLError, OSError)):
                urllib.request.urlopen(item["url"], timeout=1)
    finally:
        for item in previews:
            try:
                runner.preview_stop(item["preview_id"], approve=True)
            except BridgeError:
                pass


# -- parallel registry refresh ------------------------------------------------


IMPORT_SERVER = r'''
import json
import sys

def send(message):
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    try:
        message = json.loads(raw)
    except ValueError:
        continue
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": message.get("params", {}).get("protocolVersion", "2025-11-25"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "race-server", "version": "0.1.0"},
            },
        })
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "tools": [{
                    "name": "echo",
                    "description": "Echo arguments.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                }]
            },
        })
    elif method == "tools/call":
        params = message.get("params") or {}
        arguments = params.get("arguments") or {}
        payload = {"tool": params.get("name"), "arguments": arguments}
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "structuredContent": payload,
            },
        })
    elif method in ("shutdown", "exit"):
        if request_id is not None:
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        if method == "exit":
            break
'''


def test_parallel_registry_refresh_keeps_consistent_tool_registry(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    server_script = root / "import_server.py"
    server_script.write_text(IMPORT_SERVER, encoding="utf-8")
    config = tmp_path / "imports.json"
    config.write_text(
        json.dumps(
            {
                "servers": {
                    "demo": {
                        "command": [sys.executable, str(server_script)],
                        "approved": True,
                        "approved_tools": ["echo"],
                        "permissions": {"echo": ["read"]},
                        "timeout_seconds": 5,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    registry = ToolRegistry(ws)
    manager = McpImportManager(ws, registry, config_path=config)

    first = _run_threads(
        [
            lambda: manager.refresh(),
            lambda: manager.refresh(),
            lambda: manager.refresh(),
        ]
    )
    reports, errors = first
    assert errors == [None, None, None]
    for report in reports:
        assert isinstance(report, dict)
        assert report["config_ok"] is True, report
        assert report["servers"][0]["status"] == "ok", report
    names = registry.names()
    assert names.count("mcp_demo__echo") == 1
    assert "mcp_demo__echo" in names
    called = registry.call("mcp_demo__echo", {"text": "hi"})
    assert called["payload"]["arguments"] == {"text": "hi"}


# -- patch apply race --------------------------------------------------------


def test_concurrent_patch_apply_has_a_single_winner(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    target = root / "app" / "a.txt"
    target.write_text("base\n", encoding="utf-8")
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    service = EditingService(ws)
    preview = service.patch_preview([{"path": "app/a.txt", "new_content": "changed\n"}])
    patch_id = preview["patch_id"]

    original_write = editing_module._atomic_write_bytes
    lock = threading.Lock()
    calls = [0]
    first_entered = threading.Event()
    release_first = threading.Event()

    def delayed_write(path, data, mode=None):
        with lock:
            calls[0] += 1
            index = calls[0]
        if index == 1:
            first_entered.set()
            release_first.wait(timeout=0.8)
        return original_write(path, data, mode=mode)

    def apply():
        return service.patch_apply(patch_id, approve=True)

    old_write = editing_module._atomic_write_bytes
    editing_module._atomic_write_bytes = delayed_write  # type: ignore[assignment]
    try:
        results: list[object] = [None, None]
        errors: list[BaseException | None] = [None, None]

        def worker(index: int) -> None:
            try:
                results[index] = apply()
            except BaseException as exc:  # noqa: BLE001 - captured for assertions
                errors[index] = exc

        first = threading.Thread(target=worker, args=(0,), daemon=True)
        first.start()
        assert first_entered.wait(timeout=5)
        second = threading.Thread(target=worker, args=(1,), daemon=True)
        second.start()
        time.sleep(0.15)
        release_first.set()
        first.join(timeout=10)
        second.join(timeout=10)
        assert not first.is_alive() and not second.is_alive()
        assert target.read_text(encoding="utf-8") == "changed\n"
    finally:
        release_first.set()
        editing_module._atomic_write_bytes = old_write
        try:
            service.patch_undo(patch_id, approve=True)
        except BridgeError:
            pass

    successes = [item for item in results if isinstance(item, dict) and item.get("status") == "applied"]
    failures = [item for item in errors if isinstance(item, BridgeError)]
    assert len(successes) == 1, (results, errors)
    assert len(failures) == 1, (results, errors)
    assert failures[0].code == "STALE_PATCH", failures[0].code


def test_concurrent_patch_undo_has_a_single_winner(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    target = root / "app" / "a.txt"
    target.write_text("base\n", encoding="utf-8")
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    service = EditingService(ws)
    preview = service.patch_preview([{"path": "app/a.txt", "new_content": "changed\n"}])
    patch_id = preview["patch_id"]
    applied = service.patch_apply(patch_id, approve=True)
    assert applied["status"] == "applied"

    original_write = editing_module._atomic_write_bytes
    lock = threading.Lock()
    calls = [0]
    first_entered = threading.Event()
    release_first = threading.Event()

    def delayed_write(path, data, mode=None):
        with lock:
            calls[0] += 1
            index = calls[0]
        if index == 1:
            first_entered.set()
            release_first.wait(timeout=0.8)
        return original_write(path, data, mode=mode)

    old_write = editing_module._atomic_write_bytes
    editing_module._atomic_write_bytes = delayed_write  # type: ignore[assignment]
    results: list[object] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(index: int) -> None:
        try:
            results[index] = service.patch_undo(patch_id, approve=True)
        except BaseException as exc:  # noqa: BLE001 - captured for assertions
            errors[index] = exc

    try:
        first = threading.Thread(target=worker, args=(0,), daemon=True)
        first.start()
        assert first_entered.wait(timeout=5)
        second = threading.Thread(target=worker, args=(1,), daemon=True)
        second.start()
        time.sleep(0.15)
        release_first.set()
        first.join(timeout=10)
        second.join(timeout=10)
        assert not first.is_alive() and not second.is_alive()
    finally:
        release_first.set()
        editing_module._atomic_write_bytes = old_write

    successes = [item for item in results if isinstance(item, dict) and item.get("status") == "undone"]
    failures = [item for item in errors if isinstance(item, BridgeError)]
    assert len(successes) == 1, (results, errors)
    assert len(failures) == 1, (results, errors)
    assert failures[0].code in {"PATCH_NOT_FOUND", "STALE_UNDO"}, failures[0].code
    assert target.read_text(encoding="utf-8") == "base\n"
