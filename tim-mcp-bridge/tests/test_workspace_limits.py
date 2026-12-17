"""Regression tests for bounded subprocess output, log rotation and degraded health."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.workspace import MAX_OUTPUT_CHARS, Workspace  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_state_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_LOG_MAX_BYTES", raising=False)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    (workspace / "app").mkdir(parents=True)
    (workspace / "readme.md").write_text("# ws\n", encoding="utf-8")
    return workspace


def make_workspace(root: Path, *, read_only: bool = False) -> Workspace:
    return Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=("app",))


def test_execute_bounds_streams_and_preserves_final_lines(root: Path) -> None:
    ws = make_workspace(root)
    code = (
        "import sys\n"
        "for i in range(30000):\n"
        "    print('out-%05d' % i)\n"
        "    sys.stderr.write('err-%05d\\n' % i)\n"
        "print('OUT-FINAL-MARKER')\n"
        "sys.stderr.write('ERR-FINAL-MARKER\\n')\n"
    )
    result = ws._execute(
        [sys.executable, "-c", code],
        cwd=root / "app",
        timeout=30,
        label="app:big-output",
        tool="ide_run_task",
        kind="task",
    )
    assert result["status"] == "completed"
    assert result["outcome"] == "ok"
    assert result["exit_code"] == 0
    assert result["nonzero_exit"] is False
    assert result["timed_out"] is False
    assert result["truncated"] is True
    assert result["stdout_truncated"] is True
    assert result["stderr_truncated"] is True
    assert len(result["stdout"]) <= MAX_OUTPUT_CHARS
    assert len(result["stderr"]) <= MAX_OUTPUT_CHARS
    assert "OUT-FINAL-MARKER" in result["stdout"]
    assert "ERR-FINAL-MARKER" in result["stderr"]
    assert "out-00000" not in result["stdout"]
    assert "err-00000" not in result["stderr"]
    assert result["stdout_bytes"] > MAX_OUTPUT_CHARS
    assert result["stderr_bytes"] > MAX_OUTPUT_CHARS


def test_execute_distinguishes_nonzero_exit(root: Path) -> None:
    ws = make_workspace(root)
    code = (
        "import sys\n"
        "print('stdout-before-fail')\n"
        "print('ERR-FINAL', file=sys.stderr)\n"
        "sys.exit(3)\n"
    )
    result = ws._execute(
        [sys.executable, "-c", code],
        cwd=root / "app",
        timeout=10,
        label="app:nonzero",
        tool="ide_run_task",
        kind="task",
    )
    assert result["status"] == "completed"
    assert result["outcome"] == "nonzero_exit"
    assert result["exit_code"] == 3
    assert result["nonzero_exit"] is True
    assert result["timed_out"] is False
    assert "stdout-before-fail" in result["stdout"]
    assert "ERR-FINAL" in result["stderr"]


def test_execute_timeout_kills_child_and_keeps_tail(root: Path) -> None:
    ws = make_workspace(root)
    pidfile = root / "app" / "child.pid"
    code = (
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "print('started', flush=True)\n"
        "time.sleep(30)\n"
    )
    started = time.monotonic()
    result = ws._execute(
        [sys.executable, "-c", code],
        cwd=root / "app",
        timeout=1,
        label="app:sleeping",
        tool="ide_run_task",
        kind="task",
    )
    elapsed = time.monotonic() - started
    assert result["status"] == "timed_out"
    assert result["outcome"] == "timed_out"
    assert result["timed_out"] is True
    assert result["exit_code"] is None
    assert "started" in result["stdout"]
    assert elapsed < 8
    pid = int(pidfile.read_text(encoding="utf-8"))
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"timed-out child process {pid} is still alive")


def test_read_output_tails_huge_server_log(root: Path) -> None:
    ws = make_workspace(root, read_only=True)
    logs = ws.data / "servers"
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / "run-huge.log"
    log_path.write_text(("x" * 80_000) + "SERVER-FINAL\n", encoding="utf-8")
    ws._append(
        ws.runs_path,
        {"run_id": "run-huge", "kind": "server", "label": "app:server", "pid": 1},
    )
    record = ws.read_output("run-huge")
    assert len(record["log"]) <= MAX_OUTPUT_CHARS
    assert record["log"].endswith("SERVER-FINAL\n")


def test_log_rotation_preserves_existing_content(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_workspace(root, read_only=True)
    old_content = '{"marker":"OLD-AUDIT-LINE"}\n' + ("z" * 400) + "\n"
    ws.audit_path.write_text(old_content, encoding="utf-8")
    monkeypatch.setenv("BRIDGE_LOG_MAX_BYTES", "300")

    ws.read_file("readme.md")

    backups = list(ws.data.glob("bridge_audit.jsonl.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == old_content
    active = ws.audit_path.read_text(encoding="utf-8")
    assert "OLD-AUDIT-LINE" not in active
    assert "ide_read_file" in active

    # Below the threshold no further rotation happens.
    monkeypatch.setenv("BRIDGE_LOG_MAX_BYTES", "100000")
    ws.read_file("readme.md")
    assert len(list(ws.data.glob("bridge_audit.jsonl.*"))) == 1


def test_runs_log_rotation_preserves_existing_content(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_workspace(root)
    old_content = '{"marker":"OLD-RUN-LINE"}\n' + ("y" * 400) + "\n"
    ws.runs_path.write_text(old_content, encoding="utf-8")
    monkeypatch.setenv("BRIDGE_LOG_MAX_BYTES", "300")

    result = ws._execute(
        [sys.executable, "-c", "print('ok')"],
        cwd=root / "app",
        timeout=10,
        label="app:ok",
        tool="ide_run_task",
        kind="task",
    )
    backups = list(ws.data.glob("bridge_runs.jsonl.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == old_content
    active = ws.runs_path.read_text(encoding="utf-8")
    assert "OLD-RUN-LINE" not in active
    assert result["run_id"] in active


def test_audit_failure_exposes_degraded_health_without_secrets(root: Path) -> None:
    ws = make_workspace(root, read_only=True)
    ws.audit_path.mkdir(parents=True, exist_ok=True)
    result = ws.read_file("readme.md")
    assert result["content"] == "# ws\n"
    health = ws.health()
    assert health["status"] == "degraded"
    assert health["degraded"] is True
    assert health["audit_write_failures"] >= 1
    assert health["last_error"]
    assert "IsADirectoryError" in health["last_error"] or "OSError" in health["last_error"]
    serialized = json.dumps(health)
    assert str(root) not in serialized
    assert "sk-" not in serialized


def _payload(result: object) -> dict[str, object]:
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        inner = structured.get("result", structured)
        return inner if isinstance(inner, dict) else structured
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise AssertionError("tool result had no JSON payload")


def test_bridge_health_and_capabilities_report_degraded_state(root: Path) -> None:
    ws = make_workspace(root, read_only=True)
    ws.audit_path.mkdir(parents=True, exist_ok=True)
    src = Path(__file__).resolve().parents[1] / "src"
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env.update(
        {
            "PYTHONPATH": str(src),
            "BRIDGE_WORKSPACE": str(root),
            "BRIDGE_DATA_DIR": str(ws.data),
            "BRIDGE_READ_ONLY": "true",
        }
    )

    async def _call() -> tuple[dict[str, object], dict[str, object]]:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "bridge.server"],
            env=env,
            cwd=str(root),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=15)
                await asyncio.wait_for(
                    session.call_tool("ide_read_file", {"path": "readme.md"}),
                    timeout=15,
                )
                health_result = await asyncio.wait_for(
                    session.call_tool("bridge_health", {}), timeout=15
                )
                caps_result = await asyncio.wait_for(
                    session.call_tool("bridge_capabilities", {}), timeout=15
                )
                return _payload(health_result), _payload(caps_result)

    health_payload, caps_payload = asyncio.run(_call())
    assert health_payload["status"] == "degraded"
    health = health_payload["health"]
    assert isinstance(health, dict)
    assert health["status"] == "degraded"
    assert health["degraded"] is True
    assert int(health["audit_write_failures"]) >= 1
    assert str(root) not in json.dumps(health)
    assert "sk-" not in json.dumps(health)
    caps_health = caps_payload["health"]
    assert isinstance(caps_health, dict)
    assert caps_health["status"] == "degraded"
