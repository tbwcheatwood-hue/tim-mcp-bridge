"""Deadline, cleanup and stage-error tests for scripts/mcp_probe.py."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE = REPO_ROOT / "scripts" / "mcp_probe.py"
VENV_PYTHON = REPO_ROOT / "tim-mcp-bridge" / ".venv" / "bin" / "python"


def _make_fake_server(tmp_path: Path, mode: str) -> tuple[Path, Path]:
    pid_file = tmp_path / f"{mode}.pid"
    script = tmp_path / f"fake_{mode}.py"
    source = f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
MODE = {mode!r}


def send(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


if MODE == "exit_early":
    sys.stderr.write("fake startup failure\\n")
    sys.stderr.flush()
    sys.exit(2)

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    try:
        message = json.loads(line)
    except ValueError:
        continue
    method = message.get("method")
    message_id = message.get("id")
    if method == "initialize":
        if MODE == "hang_init":
            continue
        send(
            {{
                "jsonrpc": "2.0",
                "id": message_id,
                "result": {{
                    "protocolVersion": "2025-11-25",
                    "capabilities": {{"tools": {{}}}},
                    "serverInfo": {{"name": "fake-bridge", "version": "0.0.1"}},
                }},
            }}
        )
    elif method == "tools/list":
        if MODE == "hang_list":
            continue
        send(
            {{
                "jsonrpc": "2.0",
                "id": message_id,
                "result": {{
                    "tools": [
                        {{
                            "name": "bridge_capabilities",
                            "inputSchema": {{"type": "object", "properties": {{}}}},
                        }}
                    ]
                }},
            }}
        )
    elif method == "tools/call":
        if MODE == "hang_call":
            continue
        payload = {{
            "ok": True,
            "mode": "LIVE",
            "simulated": False,
            "supported_tools": [],
            "read_only_mode": True,
            "kill_switch": False,
        }}
        send(
            {{
                "jsonrpc": "2.0",
                "id": message_id,
                "result": {{
                    "content": [{{"type": "text", "text": json.dumps(payload)}}]
                }},
            }}
        )
"""
    script.write_text(source, encoding="utf-8")
    script.chmod(0o755)
    return script, pid_file


def _probe_env(tmp_path: Path) -> dict[str, str]:
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    home = tmp_path / "home"
    workspace.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "BRIDGE_WORKSPACE": str(workspace),
        "BRIDGE_DATA_DIR": str(state),
        "BRIDGE_IDE_URL": "http://127.0.0.1:9",
    }


def _run_probe(
    tmp_path: Path, args: list[str], *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    merged = _probe_env(tmp_path)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(PROBE), *args],
        cwd=str(REPO_ROOT),
        env=merged,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _assert_dead(pid: int) -> None:
    for _ in range(60):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"child process {pid} survived the probe timeout")


def test_missing_server_reports_startup_stage(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, ["--server", str(tmp_path / "missing-server")])
    assert result.returncode == 2, result.stdout + result.stderr
    assert "[FAIL] startup:" in result.stdout


def test_early_exit_reports_startup_stage(tmp_path: Path) -> None:
    script, pid_file = _make_fake_server(tmp_path, "exit_early")
    result = _run_probe(tmp_path, ["--server", str(script), "--timeout", "2"])
    assert result.returncode == 2, result.stdout + result.stderr
    assert "[FAIL] startup:" in result.stdout
    assert pid_file.is_file()
    _assert_dead(int(pid_file.read_text(encoding="utf-8")))


def test_hanging_initialize_times_out_and_cleans_up_child(tmp_path: Path) -> None:
    script, pid_file = _make_fake_server(tmp_path, "hang_init")
    result = _run_probe(
        tmp_path,
        [
            "--server",
            str(script),
            "--startup-timeout",
            "3",
            "--init-timeout",
            "0.35",
        ],
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "[FAIL] initialize: timed out after 0.35s" in result.stdout
    assert pid_file.is_file()
    _assert_dead(int(pid_file.read_text(encoding="utf-8")))


def test_hanging_tools_list_times_out_and_cleans_up_child(tmp_path: Path) -> None:
    script, pid_file = _make_fake_server(tmp_path, "hang_list")
    result = _run_probe(
        tmp_path,
        [
            "--server",
            str(script),
            "--startup-timeout",
            "3",
            "--init-timeout",
            "3",
            "--list-timeout",
            "0.35",
        ],
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "[ OK ] initialize:" in result.stdout
    assert "[FAIL] tools/list: timed out after 0.35s" in result.stdout
    assert pid_file.is_file()
    _assert_dead(int(pid_file.read_text(encoding="utf-8")))


def test_hanging_tool_call_times_out_and_cleans_up_child(tmp_path: Path) -> None:
    script, pid_file = _make_fake_server(tmp_path, "hang_call")
    result = _run_probe(
        tmp_path,
        [
            "--server",
            str(script),
            "--startup-timeout",
            "3",
            "--init-timeout",
            "3",
            "--list-timeout",
            "3",
            "--call-timeout",
            "0.35",
            "--call",
            "bridge_capabilities",
        ],
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "[ OK ] tools/list: 1 tools" in result.stdout
    assert "[FAIL] tools/call bridge_capabilities: timed out after 0.35s" in result.stdout
    assert pid_file.is_file()
    _assert_dead(int(pid_file.read_text(encoding="utf-8")))


def _snapshot(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.mark.skipif(
    not (VENV_PYTHON.is_file() and os.access(VENV_PYTHON, os.X_OK)),
    reason=f"bridge venv not installed at {VENV_PYTHON}",
)
def test_real_probe_uses_disposable_state(tmp_path: Path) -> None:
    root_data = REPO_ROOT / "data"
    bridge_data = REPO_ROOT / "tim-mcp-bridge" / "data"
    before = (_snapshot(root_data), _snapshot(bridge_data))
    result = _run_probe(
        tmp_path,
        [
            "--startup-timeout",
            "5",
            "--init-timeout",
            "10",
            "--list-timeout",
            "10",
            "--call-timeout",
            "10",
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[ OK ] initialize: tim-mcp-bridge" in result.stdout
    count_match = re.search(r"\[ OK \] tools/list: (\d+) tools", result.stdout)
    assert count_match is not None, result.stdout
    assert int(count_match.group(1)) >= 33, result.stdout
    for required_tool in (
        "ide_patch_preview",
        "ide_patch_apply",
        "ide_search_text",
        "bridge_registry_list",
        "build_plan",
        "build_run",
        "build_adapters",
    ):
        assert required_tool in result.stdout, result.stdout
    assert "[ OK ] bridge_capabilities: live=LIVE simulated=False" in result.stdout
    assert "RESULT: handshake, discovery and every call succeeded" in result.stdout
    after = (_snapshot(root_data), _snapshot(bridge_data))
    assert after == before
    state = tmp_path / "state"
    assert state.is_dir()
