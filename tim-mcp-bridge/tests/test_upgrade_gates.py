"""Acceptance gates for the 1.1 upgrade: pagination, variants, workflow, grants."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.build_runner import BuildRunner  # noqa: E402
from bridge.contracts import BuildTask, Operation, ProjectInfo  # noqa: E402
from bridge.editing import EditingService  # noqa: E402
from bridge.grants import GrantManager  # noqa: E402
from bridge.server import build_server  # noqa: E402
from bridge.workspace import BridgeError, MAX_READ_BYTES, Workspace  # noqa: E402


def _ws(root: Path, *, read_only: bool = False) -> Workspace:
    (root / "app").mkdir(parents=True, exist_ok=True)
    return Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=("app",))


# -- A. Large-file reading, hashes, UTF-8 and targeted edits ------------------


def test_large_file_pages_utf8_boundaries_and_full_hash(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    app = root / "app"
    app.mkdir(parents=True)
    # 300 KB source file with a 2-byte UTF-8 character split across the 256 KiB page edge.
    payload = ("# " + "x" * (MAX_READ_BYTES - 3) + "é\n" + "line\n" * 12000).encode("utf-8")
    assert len(payload) > 300_000
    target = app / "big.py"
    target.write_bytes(payload)
    ws = _ws(root)
    full_sha = hashlib.sha256(payload).hexdigest()

    first = ws.read_file("app/big.py")
    assert first["bytes"] == len(payload)
    assert first["sha256"] == full_sha
    assert first["full_sha256"] == full_sha
    assert first["segment_sha256"] != full_sha
    assert first["truncated"] is True
    assert first["has_more"] is True
    assert first["next_cursor"].startswith("bytes:")
    assert first["content"].endswith("x")
    assert first["encoding"] == "utf-8"
    assert first["range"]["start_offset"] == 0
    assert first["range"]["end_offset"] <= MAX_READ_BYTES

    chunks = [first["content"]]
    cursor = first["next_cursor"]
    while cursor:
        page = ws.read_file("app/big.py", cursor=cursor)
        assert page["sha256"] == full_sha
        chunks.append(page["content"])
        cursor = page.get("next_cursor")
    assert "".join(chunks).encode("utf-8") == payload
    assert "é" in "".join(chunks)

    ranged = ws.read_file("app/big.py", start_line=12000, end_line=12001)
    assert ranged["content"] == "line\nline\n"
    assert ranged["range"]["start_line"] == 12000
    assert ranged["range"]["end_line"] == 12001
    assert ranged["truncated"] is True
    assert ranged["total_lines"] == 12001

    # A range that exceeds the byte cap still returns a bounded UTF-8-safe page.
    giant_line = ws.read_file("app/big.py", start_line=1, end_line=2)
    assert giant_line["content"].startswith("# xxxx")
    assert giant_line["content"].endswith("x")
    assert giant_line["truncated"] is True
    assert giant_line["has_more"] is True

    with pytest.raises(BridgeError) as bad_offset:
        ws.read_file("app/big.py", offset=MAX_READ_BYTES)
    assert bad_offset.value.code == "INVALID_ARGUMENT"


def test_targeted_edits_diff_and_stale_hash_rejection(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    app = root / "app"
    app.mkdir(parents=True)
    payload = b"line 1\r\nline 2\r\n" + (b"unchanged bytes\r\n" * 20000) + b"line end\r\n"
    assert len(payload) > MAX_READ_BYTES
    target = app / "big.txt"
    target.write_bytes(payload)
    os.chmod(target, 0o640)
    ws = _ws(root)
    service = EditingService(ws)
    full_sha = hashlib.sha256(payload).hexdigest()

    # The old implementation hashed only the truncated prefix; it must be stale now.
    old_wrong_hash = hashlib.sha256(payload[:MAX_READ_BYTES]).hexdigest()
    with pytest.raises(BridgeError) as stale:
        service.patch_preview(
            [
                {
                    "path": "app/big.txt",
                    "expected_sha256": old_wrong_hash,
                    "edits": [{"start_line": 2, "end_line": 2, "new_text": "line 2 changed\r\n"}],
                }
            ]
        )
    assert stale.value.code == "STALE_PATCH"
    assert target.read_bytes() == payload

    preview = service.patch_preview(
        [
            {
                "path": "app/big.txt",
                "expected_sha256": full_sha,
                "edits": [{"start_line": 2, "end_line": 2, "new_text": "line 2 changed\r\n"}],
            }
        ]
    )
    service.patch_apply(preview["patch_id"], approve=True)
    updated = target.read_bytes()
    assert updated == payload.replace(b"line 2\r\n", b"line 2 changed\r\n", 1)
    assert updated[len(b"line 1\r\nline 2 changed\r\n") : len(updated) - len(b"line end\r\n")] == (
        b"unchanged bytes\r\n" * 20000
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    service.patch_undo(preview["patch_id"], approve=True)
    assert target.read_bytes() == payload

    # Unified diff input.
    small = app / "small.txt"
    small.write_text("one\ntwo\nthree\n", encoding="utf-8")
    small_sha = hashlib.sha256(small.read_bytes()).hexdigest()
    diff = "--- a/app/small.txt\n+++ b/app/small.txt\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n"
    diff_preview = service.patch_preview(
        [{"path": "app/small.txt", "expected_sha256": small_sha, "diff": diff}]
    )
    service.patch_apply(diff_preview["patch_id"], approve=True)
    assert small.read_text(encoding="utf-8") == "one\nTWO\nthree\n"

    # Ambiguous old_text, overlapping line ranges and malformed diffs are rejected.
    small.write_text("same\nsame\n", encoding="utf-8")
    sha = hashlib.sha256(small.read_bytes()).hexdigest()
    with pytest.raises(BridgeError) as ambiguous:
        service.patch_preview(
            [
                {
                    "path": "app/small.txt",
                    "expected_sha256": sha,
                    "edits": [{"old_text": "same", "new_text": "x"}],
                }
            ]
        )
    assert ambiguous.value.code == "AMBIGUOUS_EDIT"
    with pytest.raises(BridgeError) as overlap:
        service.patch_preview(
            [
                {
                    "path": "app/small.txt",
                    "expected_sha256": sha,
                    "edits": [
                        {"start_line": 1, "end_line": 2, "new_text": "a\n"},
                        {"start_line": 2, "end_line": 2, "new_text": "b\n"},
                    ],
                }
            ]
        )
    assert overlap.value.code == "OVERLAPPING_EDITS"
    with pytest.raises(BridgeError) as malformed:
        service.patch_preview(
            [{"path": "app/small.txt", "expected_sha256": sha, "diff": "@@ bad @@\n+x\n"}]
        )
    assert malformed.value.code == "MALFORMED_PATCH"
    assert small.read_text(encoding="utf-8") == "same\nsame\n"
    with pytest.raises(BridgeError) as missing_hash:
        service.patch_preview(
            [{"path": "app/small.txt", "edits": [{"start_line": 1, "new_text": "x\n"}]}]
        )
    assert missing_hash.value.code == "EXPECTED_SHA256_REQUIRED"

    # Non-ASCII text must keep character offsets exact for both range and old_text edits.
    unicode_file = app / "unicode.txt"
    unicode_file.write_text("héllo\nwörld\n", encoding="utf-8")
    unicode_sha = hashlib.sha256(unicode_file.read_bytes()).hexdigest()
    unicode_preview = service.patch_preview(
        [
            {
                "path": "app/unicode.txt",
                "expected_sha256": unicode_sha,
                "edits": [
                    {"old_text": "wörld", "new_text": "wörld!"},
                    {"start_line": 1, "end_line": 1, "new_text": "héllo!\n"},
                ],
            }
        ]
    )
    service.patch_apply(unicode_preview["patch_id"], approve=True)
    assert unicode_file.read_text(encoding="utf-8") == "héllo!\nwörld!\n"
    service.patch_undo(unicode_preview["patch_id"], approve=True)
    assert unicode_file.read_text(encoding="utf-8") == "héllo\nwörld\n"

    binary_file = app / "blob.bin"
    binary_file.write_bytes(b"\xff\xfe\x00")
    binary_sha = hashlib.sha256(binary_file.read_bytes()).hexdigest()
    with pytest.raises(BridgeError) as binary_edit:
        service.patch_preview(
            [
                {
                    "path": "app/blob.bin",
                    "expected_sha256": binary_sha,
                    "edits": [{"old_text": "x", "new_text": "y"}],
                }
            ]
        )
    assert binary_edit.value.code == "INVALID_ARGUMENT"
    assert binary_file.read_bytes() == b"\xff\xfe\x00"


# -- B. Build variants, immutable plans and revalidation ----------------------


class _FakeAdapters:
    def __init__(self, root: Path, tasks: list[BuildTask]) -> None:
        self.workspace_root = root
        self._tasks = tasks

    def detect_projects(self) -> list[ProjectInfo]:
        return [ProjectInfo(path="app", name="app", adapters=["fake"], ecosystems=["python"])]

    def tasks(self, project: str | None = None, operation: str | None = None) -> list[BuildTask]:
        return [
            task
            for task in self._tasks
            if (operation is None or task.operation == operation)
            and (project is None or task.project == project)
        ]

    def validate_task(self, task: BuildTask) -> list[str]:
        if not task.available:
            return [task.unavailable_reason or "unavailable"]
        return []

    def catalog(self) -> dict:
        return {"adapters": [], "projects": []}


def test_build_variant_selection_rejection_and_plan_revalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    app = root / "app"
    app.mkdir(parents=True)
    (app / "package.json").write_text('{"name":"variant-app"}\n', encoding="utf-8")
    marker_debug = app / "debug.flag"
    marker_release = app / "release.flag"
    tasks = [
        BuildTask(
            task_id="fake:build:debug",
            project="app",
            adapter="fake",
            operation="build",
            label="debug build",
            argv=(sys.executable, "-c", f"from pathlib import Path; Path({str(marker_debug)!r}).write_text('d')"),
            cwd="app",
            variant="debug",
            target="debug",
            artifacts=("debug.flag",),
        ),
        BuildTask(
            task_id="fake:build:release",
            project="app",
            adapter="fake",
            operation="build",
            label="release build",
            argv=(sys.executable, "-c", f"from pathlib import Path; Path({str(marker_release)!r}).write_text('r')"),
            cwd="app",
            variant="release",
            target="release",
            artifacts=("release.flag",),
        ),
    ]
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    runner = BuildRunner(ws, _FakeAdapters(root, tasks))
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "build")

    default_plan = runner.plan("app", "build")
    assert default_plan["available"] is True
    assert default_plan["variant"] == "debug"

    release_plan = runner.plan("app", "build", variant="release")
    assert release_plan["selected_task"] == "fake:build:release"
    assert release_plan["variant"] == "release"
    assert release_plan["target"] == "release"
    assert release_plan["plan_id"].startswith("plan-")
    assert release_plan["expected_artifacts"] == ["release.flag"]
    assert release_plan["manifest_fingerprints"]["app/package.json"]
    assert release_plan["immutable"] is True
    assert not marker_release.exists()

    with pytest.raises(BridgeError) as unknown:
        runner.plan("app", "build", variant="nonexistent")
    assert unknown.value.code == "VARIANT_NOT_FOUND"
    assert "debug" in unknown.value.message and "release" in unknown.value.message

    with pytest.raises(BridgeError) as denied:
        runner.run("app", "build", variant="release", approve=False)
    assert denied.value.code == "APPROVAL_REQUIRED"
    assert not marker_release.exists()

    # Manifest change between plan and run invalidates the approved plan.
    (app / "package.json").write_text('{"name":"variant-app","changed":true}\n', encoding="utf-8")
    with pytest.raises(BridgeError) as changed:
        runner.run("app", "build", approve=True, plan_id=release_plan["plan_id"])
    assert changed.value.code == "PLAN_CHANGED"
    assert not marker_release.exists()

    fresh = runner.plan("app", "build", variant="release")
    result = runner.run("app", "build", approve=True, plan_id=fresh["plan_id"])
    assert result["ok"] is True
    assert result["variant"] == "release"
    assert result["plan_id"] == fresh["plan_id"]
    assert marker_release.is_file() and not marker_debug.exists()
    assert result["artifacts"][0]["exists"] is True
    assert result["artifacts"][0]["sha256"] == hashlib.sha256(b"r").hexdigest()

    with pytest.raises(BridgeError) as reused:
        runner.run("app", "build", approve=True, plan_id=fresh["plan_id"])
    assert reused.value.code == "PLAN_ALREADY_USED"

    # Targeted edits reject overlapping insertions at the same boundary.
    (app / "small.txt").write_text("a\nb\n", encoding="utf-8")
    small_sha = hashlib.sha256((app / "small.txt").read_bytes()).hexdigest()
    service = EditingService(ws)
    with pytest.raises(BridgeError) as same_point:
        service.patch_preview(
            [
                {
                    "path": "app/small.txt",
                    "expected_sha256": small_sha,
                    "edits": [
                        {"start_line": 1, "end_line": 0, "new_text": "x\n"},
                        {"start_line": 1, "end_line": 0, "new_text": "y\n"},
                    ],
                }
            ]
        )
    assert same_point.value.code == "OVERLAPPING_EDITS"


# -- Full failing-project cycle: read -> edit -> test fail -> repair -> build -


def test_real_failing_project_diagnosed_patched_retested_and_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    app = root / "app"
    (app / "pkg").mkdir(parents=True)
    (app / "tests").mkdir()
    (app / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    (app / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (app / "pkg" / "__main__.py").write_text(
        "from .core import add\nprint(add(2, 2))\n", encoding="utf-8"
    )
    core = app / "pkg" / "core.py"
    core.write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    (app / "tests" / "test_core.py").write_text(
        "from pkg.core import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n",
        encoding="utf-8",
    )
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    editing = EditingService(ws)
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test,build")
    from bridge.adapters import AdapterRegistry

    runner = BuildRunner(ws, AdapterRegistry(root))

    read = ws.read_file("app/pkg/core.py")
    failed = runner.run("app", "test", approve=True)
    assert failed["ok"] is False
    assert failed["exit_code"] not in (0, None)
    assert failed["diagnostics"], failed

    preview = editing.patch_preview(
        [
            {
                "path": "app/pkg/core.py",
                "expected_sha256": read["full_sha256"],
                "edits": [{"old_text": "return a + b + 1", "new_text": "return a + b"}],
            }
        ]
    )
    editing.patch_apply(preview["patch_id"], approve=True)
    assert "return a + b\n" in core.read_text(encoding="utf-8")

    passed = runner.run("app", "test", approve=True)
    assert passed["ok"] is True, passed
    assert passed["exit_code"] == 0

    built = runner.run("app", "build", approve=True)
    assert built["ok"] is True, built
    artifact = next(item for item in built["artifacts"] if item["exists"] is True)
    assert artifact["exists"] is True
    assert artifact["sha256"] == hashlib.sha256(
        (root / artifact["path"]).read_bytes()
    ).hexdigest()


# -- Operator grants integration and policy refusals --------------------------


def test_operator_grant_replaces_approval_but_not_scope_or_read_only(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    app = root / "app"
    app.mkdir(parents=True)
    target = app / "a.txt"
    target.write_text("base\n", encoding="utf-8")
    ws = _ws(root)
    editing = EditingService(ws)
    sha = hashlib.sha256(target.read_bytes()).hexdigest()
    preview = editing.patch_preview(
        [
            {
                "path": "app/a.txt",
                "expected_sha256": sha,
                "edits": [{"old_text": "base", "new_text": "allowed"}],
            }
        ]
    )

    manager = GrantManager(ws)
    grant = manager.create(
        {
            "project": "app",
            "permissions": ["patch"],
            "allowed_tools": ["ide_patch_apply"],
            "patch_id": preview["patch_id"],
            "max_uses": 1,
            "max_seconds": 60,
        },
        operator=True,
    )
    # Owner denial path remains safe: no approve and no matching grant changes nothing.
    other_preview = editing.patch_preview(
        [{"path": "app/a.txt", "new_content": "other\n", "expected_sha256": sha}]
    )
    with pytest.raises(BridgeError) as denied:
        editing.patch_apply(other_preview["patch_id"], approve=False)
    assert denied.value.code == "APPROVAL_REQUIRED"
    assert target.read_text(encoding="utf-8") == "base\n"

    # Matching scoped grant authorizes exactly this one patch without approve=true.
    applied = editing.patch_apply(preview["patch_id"], approve=False)
    assert applied["status"] == "applied"
    assert target.read_text(encoding="utf-8") == "allowed\n"

    # Revoked grant cannot authorize the next mutation.
    manager.revoke(grant["grant_id"])
    next_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    next_preview = editing.patch_preview(
        [{"path": "app/a.txt", "new_content": "again\n", "expected_sha256": next_sha}]
    )
    with pytest.raises(BridgeError) as revoked:
        editing.patch_apply(next_preview["patch_id"], approve=False)
    assert revoked.value.code == "APPROVAL_REQUIRED"
    assert target.read_text(encoding="utf-8") == "allowed\n"

    # Read-only is enforced before grants can authorize anything.
    ro_ws = _ws(root, read_only=True)
    ro_service = EditingService(ro_ws)
    ro_preview = ro_service.patch_preview([{"path": "app/a.txt", "new_content": "ro\n"}])
    GrantManager(ro_ws).create(
        {
            "project": "app",
            "permissions": ["patch"],
            "allowed_tools": ["ide_patch_apply"],
            "patch_id": ro_preview["patch_id"],
        },
        operator=True,
    )
    with pytest.raises(BridgeError) as read_only:
        ro_service.patch_apply(ro_preview["patch_id"], approve=False)
    assert read_only.value.code == "READ_ONLY"
    assert target.read_text(encoding="utf-8") == "allowed\n"


def test_security_refusals_for_escape_protected_execution_and_network(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    ws = _ws(root)
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (root / "app" / "link.txt").symlink_to(outside)

    for path in ("../outside.txt", ".env", "app/link.txt"):
        with pytest.raises(BridgeError) as denied:
            ws.read_file(path)
        assert denied.value.code == "PATH_DENIED"

    with pytest.raises(BridgeError) as task:
        ws.run_task(project="app", task="rm -rf /", approve=True)
    assert task.value.code == "TASK_NOT_FOUND"

    (root / "app" / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    service = build_server(ws)
    tool = service._tool_manager.get_tool("ide_dependency_plan")
    assert tool is not None
    plan = asyncio.run(tool.fn(project="app"))
    assert plan.get("ok") is True
    # No scaffold/toolchain or artifact call may expose protected files.
    index_tool = service._tool_manager.get_tool("ide_index")
    indexed = asyncio.run(index_tool.fn())
    assert indexed.get("ok") is True
    assert ".env" not in json.dumps(indexed)


def test_server_wires_new_tools_and_compact_groups(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "app" / "mod.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
    ws = _ws(root, read_only=True)
    server = build_server(ws)
    names = set(server._tool_manager._tools)
    assert {"bridge_tool_groups", "job_start", "ide_retrieve", "ide_toolchains", "artifact_list", "bridge_profiles"}.issubset(names)
    groups = asyncio.run(server._tool_manager.get_tool("bridge_tool_groups").fn())
    assert groups["ok"] is True
    assert groups["total_tools"] == 64
    assert any(group["name"] == "jobs" and "job_start" in group["tools"] for group in groups["groups"])
    retrieved = asyncio.run(server._tool_manager.get_tool("ide_retrieve").fn(query="answer"))
    assert retrieved["ok"] is True
    page = asyncio.run(
        server._tool_manager.get_tool("ide_read_file").fn(path="app/mod.py", start_line=1, end_line=1)
    )
    assert page["ok"] is True and page["content"] == "def answer():\n"
