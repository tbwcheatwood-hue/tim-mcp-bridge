"""Tests for artifact records, safe previews and native launches."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.artifacts import ArtifactService  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402


def make_service(tmp_path: Path, *, read_only: bool = False, allow: tuple[str, ...] = ("app",)):
    root = tmp_path / "ws"
    app = root / "app"
    (app / "dist").mkdir(parents=True)
    (root / "other").mkdir()
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    ws = Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=allow)
    return root, ws, ArtifactService(ws)


def _record(run_id: str, artifact_path: str, sha: str, size: int, **extra):
    return {
        "run_id": run_id,
        "kind": "build",
        "operation": "build",
        "project": "app",
        "task_id": "fake:build:t",
        "variant": "default",
        "plan_id": "plan-1",
        "plan_fingerprint": "f" * 64,
        "finished_at": "2026-01-01T00:00:00+00:00",
        "artifacts": [
            {
                "path": artifact_path,
                "kind": "file",
                "exists": True,
                "bytes": size,
                "sha256": sha,
                "pattern": "dist/*",
            }
        ],
        **extra,
    }


def test_index_search_pagination_and_changed_detection(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    first = root / "app" / "dist" / "index.html"
    second = root / "app" / "dist" / "app.js"
    first.write_text("<h1>one</h1>", encoding="utf-8")
    second.write_text("console.log(1)", encoding="utf-8")
    sha1 = hashlib.sha256(first.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(second.read_bytes()).hexdigest()

    recorded = service.record_build_result(_record("run-1", "app/dist/index.html", sha1, first.stat().st_size))
    assert recorded["recorded"] == 1
    service.record_build_result(_record("run-2", "app/dist/app.js", sha2, second.stat().st_size))
    index_file = ws.data / "artifacts" / "index.json"
    assert index_file.is_file()
    assert stat.S_IMODE(index_file.stat().st_mode) == 0o600

    listed = service.list_artifacts()
    assert listed["total"] == 2
    assert [item["path"] for item in listed["artifacts"]] == ["app/dist/app.js", "app/dist/index.html"]

    page = service.list_artifacts(limit=1, cursor="offset:0")
    assert page["count"] == 1 and page["next_cursor"] == "offset:1"
    page2 = service.list_artifacts(limit=1, cursor=page["next_cursor"])
    assert page2["count"] == 1 and page2["next_cursor"] is None
    filtered = service.list_artifacts(query="index", project="app", operation="build")
    assert filtered["total"] == 1 and filtered["artifacts"][0]["path"] == "app/dist/index.html"

    artifact_id = filtered["artifacts"][0]["artifact_id"]
    inspected = service.inspect_artifact(artifact_id=artifact_id)
    assert inspected["verified"] is True and inspected["changed"] is False
    assert inspected["current_sha256"] == sha1

    # User changes the artifact after the record: report actual hash, never claim old identity.
    first.write_text("<h1>changed</h1>", encoding="utf-8")
    changed = service.inspect_artifact(artifact_id=artifact_id)
    assert changed["changed"] is True
    assert changed["verified"] is False
    assert changed["current_sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    assert changed["sha256"] == sha1


def test_index_existing_runs_reads_jsonl(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    (root / "app" / "dist" / "index.html").write_text("ok", encoding="utf-8")
    sha = hashlib.sha256(b"ok").hexdigest()
    ws.runs_path.write_text(
        json.dumps(_record("run-old", "app/dist/index.html", sha, 2)) + "\n"
        + json.dumps({"run_id": "task-1", "kind": "task"}) + "\n",
        encoding="utf-8",
    )
    result = service.index_existing_runs()
    assert result["build_records"] == 1
    assert result["indexed"] == 1
    assert service.list_artifacts()["total"] == 1


def test_artifact_refuses_protected_and_symlink_escape(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = root / "app" / "dist" / "escape.txt"
    link.symlink_to(outside)
    (root / "app" / "dist" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "app" / "dist" / "key.pem").write_text("KEY", encoding="utf-8")

    for bad in (".env", "app/dist/.env", "app/dist/key.pem", "../outside.txt", "app/dist/escape.txt"):
        with pytest.raises(BridgeError) as excinfo:
            service.retrieve_artifact(bad)
        assert excinfo.value.code in {"PATH_DENIED", "NOT_FOUND"}
    with pytest.raises(BridgeError) as denied:
        service.inspect_artifact(path="app/dist/escape.txt")
    assert denied.value.code == "PATH_DENIED"

    # Indexing skips protected and escaping entries instead of storing them.
    ws.runs_path.write_text(
        json.dumps(
            {
                "run_id": "r",
                "kind": "build",
                "artifacts": [
                    {"path": "app/dist/.env", "exists": True, "sha256": "0" * 64},
                    {"path": "app/dist/escape.txt", "exists": True, "sha256": "0" * 64},
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert service.index_existing_runs()["indexed"] == 0


def test_retrieve_bounded_utf8_boundary_and_hashes(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    data = ("a" * 99 + "é" + "tail\n").encode("utf-8")
    target = root / "app" / "dist" / "big.txt"
    target.write_bytes(data)
    full_sha = hashlib.sha256(data).hexdigest()
    service.record_build_result(_record("run-big", "app/dist/big.txt", full_sha, len(data)))

    first = service.retrieve_artifact("app/dist/big.txt", offset=0, max_bytes=100)
    assert first["encoding"] == "utf-8"
    assert first["content"] == "a" * 99
    assert first["has_more"] is True
    assert first["full_sha256"] == full_sha
    assert first["segment_sha256"] == hashlib.sha256(b"a" * 99).hexdigest()
    assert first["truncated"] is True
    assert first["matches_recorded_sha256"] is True

    second = service.retrieve_artifact("app/dist/big.txt", offset=first["next_offset"], max_bytes=100)
    assert second["content"].startswith("é")
    assert second["full_sha256"] == full_sha
    assert second["end_offset"] == len(data)
    assert second["has_more"] is False
    assert second["matches_recorded_sha256"] is True

    # Binary output is returned safely as base64.
    (root / "app" / "dist" / "bin.dat").write_bytes(b"\xff\x00\x01")
    binary = service.retrieve_artifact("app/dist/bin.dat")
    assert binary["encoding"] == "base64"
    assert binary["content"] is None
    assert binary["base64"] == "/wAB"


def test_preview_serves_only_output_and_cleans_up(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    dist = root / "app" / "dist"
    (dist / "index.html").write_text("<h1>hello preview</h1>", encoding="utf-8")
    (dist / ".env").write_text("SECRET=1\n", encoding="utf-8")
    src = root / "app" / "secret.txt"
    src.write_text("source-only", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-secret", encoding="utf-8")
    (dist / "escape.txt").symlink_to(outside)

    with pytest.raises(BridgeError) as approval:
        service.preview_start("app/dist", approve=False)
    assert approval.value.code == "APPROVAL_REQUIRED"
    with pytest.raises(BridgeError) as source_denied:
        service.preview_start("app", approve=True)
    assert source_denied.value.code == "PREVIEW_SOURCE_DENIED"
    with pytest.raises(BridgeError) as scope:
        service.preview_start("other/dist", approve=True)
    assert scope.value.code in {"WRITE_SCOPE", "NOT_A_DIRECTORY"}

    first = service.preview_start("app/dist", port=0, approve=True)
    second = service.preview_start("app/dist", port=0, approve=True)
    assert first["port"] != second["port"]
    assert first["host"] == "127.0.0.1"
    try:
        with urllib.request.urlopen(first["url"] + "index.html", timeout=5) as response:
            assert response.status == 200
            assert b"hello preview" in response.read()
        listing = urllib.request.urlopen(first["url"], timeout=5).read().decode("utf-8")
        assert "index.html" in listing
        assert ".env" not in listing and "escape.txt" not in listing
        for blocked_path in (".env", "escape.txt", "%2e%2e/secret.txt", "..%2fsecret.txt"):
            with pytest.raises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(first["url"] + blocked_path, timeout=5)
            assert denied.value.code in {403, 404}
        previews = service.list_previews()
        assert previews["count"] == 2
    finally:
        stopped = service.preview_stop(first["preview_id"], approve=True)
        assert stopped["status"] == "stopped" and stopped["cleaned_up"] is True
        assert service.preview_stop(second["preview_id"], approve=True)["status"] == "stopped"
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(first["url"], timeout=1)
    with pytest.raises(BridgeError) as missing:
        service.preview_stop(first["preview_id"], approve=True)
    assert missing.value.code == "PREVIEW_NOT_FOUND"


def test_preview_read_only_and_stop_require_approval(tmp_path: Path):
    root, ws, service = make_service(tmp_path, read_only=True)
    (root / "app" / "dist" / "index.html").write_text("x", encoding="utf-8")
    with pytest.raises(BridgeError) as read_only:
        service.preview_start("app/dist", approve=True)
    assert read_only.value.code == "READ_ONLY"

    root2 = tmp_path / "ws2"
    (root2 / "app" / "dist").mkdir(parents=True)
    (root2 / "app" / "dist" / "index.html").write_text("x", encoding="utf-8")
    ws2 = Workspace(root=root2, read_only=False, kill_switch=False, write_allow=("app",))
    service2 = ArtifactService(ws2)
    started = service2.preview_start("app/dist", approve=True)
    try:
        with pytest.raises(BridgeError) as approval:
            service2.preview_stop(started["preview_id"], approve=False)
        assert approval.value.code == "APPROVAL_REQUIRED"
    finally:
        service2.preview_stop(started["preview_id"], approve=True)


def test_native_launch_captures_output_and_stops_process_group(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    dist = root / "app" / "dist"
    script = dist / "hello.sh"
    script.write_text("#!/bin/sh\necho NATIVE-OK\necho ERR-OK >&2\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)

    with pytest.raises(BridgeError) as approval:
        service.launch_native("app/dist/hello.sh", approve=False)
    assert approval.value.code == "APPROVAL_REQUIRED"

    launched = service.launch_native("app/dist/hello.sh", approve=True)
    assert launched["started"] is True and launched["pid"] > 0
    deadline = time.monotonic() + 5
    snapshot = None
    while time.monotonic() < deadline:
        snapshot = service.inspect_native(launched["launch_id"])
        if not snapshot["running"]:
            break
        time.sleep(0.05)
    assert snapshot is not None and snapshot["running"] is False
    assert snapshot["exit_code"] == 0
    assert "NATIVE-OK" in snapshot["stdout"]
    assert "ERR-OK" in snapshot["stderr"]
    assert snapshot["status"] == "exited"

    # Long-running process with a child: stop must clean the whole process group.
    long_script = dist / "long.sh"
    pid_file = dist / "child.pid"
    long_script.write_text(
        "#!/bin/sh\n"
        f"echo $$ > '{pid_file}'\n"
        "sleep 30 &\n"
        "echo $! > '" + str(dist / "grandchild.pid") + "'\n"
        "wait\n",
        encoding="utf-8",
    )
    long_script.chmod(0o755)
    running = service.launch_native("app/dist/long.sh", approve=True, timeout_seconds=20)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not (dist / "grandchild.pid").is_file():
        time.sleep(0.05)
    assert (dist / "grandchild.pid").is_file()
    child_pid = int((dist / "grandchild.pid").read_text(encoding="utf-8").strip())
    stopped = service.stop_native(running["launch_id"], approve=True)
    assert stopped["running"] is False
    assert stopped["status"] == "stopped"
    for _ in range(40):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"grandchild {child_pid} survived stop")

    # Non-executable and non-output files are refused honestly.
    (dist / "plain.txt").write_text("x", encoding="utf-8")
    with pytest.raises(BridgeError) as not_exec:
        service.launch_native("app/dist/plain.txt", approve=True)
    assert not_exec.value.code == "NOT_EXECUTABLE"
    (root / "app" / "tool.sh").write_text("#!/bin/sh\necho x\n", encoding="utf-8")
    (root / "app" / "tool.sh").chmod(0o755)
    with pytest.raises(BridgeError) as scope:
        service.launch_native("app/tool.sh", approve=True)
    assert scope.value.code == "LAUNCH_SCOPE"
    with pytest.raises(BridgeError) as missing:
        service.launch_native("app/dist/missing.sh", approve=True)
    assert missing.value.code in {"NOT_FOUND", "NOT_A_FILE"}


def test_native_launch_timeout_and_read_only_refusal(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    dist = root / "app" / "dist"
    script = dist / "sleep.sh"
    script.write_text("#!/bin/sh\necho started\nsleep 30\n", encoding="utf-8")
    script.chmod(0o755)
    launched = service.launch_native("app/dist/sleep.sh", approve=True, timeout_seconds=1)
    deadline = time.monotonic() + 6
    snapshot = None
    while time.monotonic() < deadline:
        snapshot = service.inspect_native(launched["launch_id"])
        if not snapshot["running"]:
            break
        time.sleep(0.05)
    assert snapshot is not None and snapshot["timed_out"] is True
    assert snapshot["status"] == "timed_out"
    assert snapshot["running"] is False
    assert "started" in snapshot["stdout"]

    root2 = tmp_path / "ws-ro"
    (root2 / "app" / "dist").mkdir(parents=True)
    ws2 = Workspace(root=root2, read_only=True, kill_switch=False, write_allow=("app",))
    other = root2 / "app" / "dist" / "x.sh"
    other.write_text("#!/bin/sh\n", encoding="utf-8")
    other.chmod(0o755)
    service2 = ArtifactService(ws2)
    with pytest.raises(BridgeError) as ro:
        service2.launch_native("app/dist/x.sh", approve=True)
    assert ro.value.code == "READ_ONLY"
    service.close()
    service2.close()
