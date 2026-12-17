"""Navigation, diagnostics and safe multi-file patch tests (real files/processes)."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.editing import EditingService  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402


def make_service(
    tmp_path: Path,
    *,
    read_only: bool = False,
    allow: tuple[str, ...] = ("app",),
) -> tuple[Path, Workspace, EditingService]:
    root = tmp_path / "ws"
    app = root / "app"
    (app / "src").mkdir(parents=True)
    (root / "other").mkdir(parents=True)
    (root / "readme.md").write_text("# workspace\n", encoding="utf-8")
    (root / ".env").write_text("NEEDLE=secret-value\n", encoding="utf-8")
    ws = Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=allow)
    return root, ws, EditingService(ws)


def _write_ws_restriction(ws: Workspace, path: str, content: str) -> None:
    target = ws.root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_search_text_scoped_bounded_and_skips_secrets(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    (root / "app" / "main.py").write_text(
        "first needle line\nsecond line\nthird needle with context\n", encoding="utf-8"
    )
    (root / "app" / "notes.txt").write_text("another Needle here\n", encoding="utf-8")
    (root / "app" / ".git").mkdir()
    (root / "app" / ".git" / "config").write_text("needle in git\n", encoding="utf-8")

    result = service.search_text("needle", path="app", context=1)
    paths = {item["path"] for item in result["matches"]}
    assert paths == {"app/main.py", "app/notes.txt"}
    assert result["count"] == 3
    assert result["truncated"] is False
    first = result["matches"][0]
    assert first["context_before"] == []
    assert first["context_after"] == ["second line"]

    bounded = service.search_text("needle", path="app", max_results=2)
    assert bounded["count"] == 2
    assert bounded["truncated"] is True

    py_only = service.search_text("needle", path="app", include="*.py")
    assert [item["path"] for item in py_only["matches"]] == ["app/main.py", "app/main.py"]

    regex = service.search_text(r"third\s+needle", path="app", regex=True, case_sensitive=True)
    assert regex["count"] == 1
    assert regex["matches"][0]["line"] == 3

    with pytest.raises(BridgeError) as invalid:
        service.search_text("(", path="app", regex=True)
    assert invalid.value.code == "INVALID_ARGUMENT"
    with pytest.raises(BridgeError) as traversal:
        service.search_text("x", path="../outside")
    assert traversal.value.code == "PATH_DENIED"
    with pytest.raises(BridgeError) as secret:
        service.search_text("x", path=".env")
    assert secret.value.code == "PATH_DENIED"


def test_find_symbols_python_javascript_filters_and_bounds(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    (root / "app" / "mod.py").write_text(
        "TOP = 1\n\n"
        "class Widget:\n"
        "    def render(self):\n"
        "        pass\n\n"
        "def helper():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    (root / "app" / "web.js").write_text(
        "export class Panel {\n}\n"
        "function paint() {\n}\n"
        "const theme = {};\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("class Secret:\n", encoding="utf-8")

    py = service.find_symbols(path="app/mod.py")
    names = {item["name"]: item["kind"] for item in py["symbols"]}
    assert names["Widget"] == "class"
    assert names["render"] == "method"
    assert names["helper"] == "function"
    assert names["TOP"] == "variable"

    js = service.find_symbols(path="app/web.js")
    js_names = {item["name"] for item in js["symbols"]}
    assert {"Panel", "paint", "theme"}.issubset(js_names)

    filtered = service.find_symbols(query="paint", path="app")
    assert [item["name"] for item in filtered["symbols"]] == ["paint"]

    bounded = service.find_symbols(path="app", max_results=1)
    assert len(bounded["symbols"]) == 1
    assert bounded["truncated"] is True


def test_symbol_cache_reuses_unchanged_files_and_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, ws, service = make_service(tmp_path)
    module = root / "app" / "mod.py"
    module.write_text("class Widget:\n    pass\n", encoding="utf-8")
    web = root / "app" / "web.js"
    web.write_text("export const theme = 1;\n", encoding="utf-8")
    calls: list[str] = []
    original = service._python_symbols

    def counted(text: str, rel: str):
        calls.append(rel)
        return original(text, rel)

    monkeypatch.setattr(service, "_python_symbols", counted)
    first = service.find_symbols(path="app")
    assert "Widget" in {item["name"] for item in first["symbols"]}
    assert calls == ["app/mod.py"]
    assert len(service._symbol_cache) == 2

    calls.clear()
    second = service.find_symbols(path="app", query="Widget")
    assert [item["name"] for item in second["symbols"]] == ["Widget"]
    assert calls == []

    module.write_text("def fresh():\n    pass\n", encoding="utf-8")
    calls.clear()
    third = service.find_symbols(path="app")
    names = {item["name"] for item in third["symbols"]}
    assert "fresh" in names and "Widget" not in names
    assert calls == ["app/mod.py"]

    monkeypatch.setattr("bridge.editing.MAX_SYMBOL_CACHE_FILES", 1)
    service.find_symbols(path="app")
    assert len(service._symbol_cache) <= 1


def test_lsp_dead_session_is_replaced_on_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, ws, service = make_service(tmp_path)
    target = root / "app" / "check.py"
    target.write_text("x = 1\n", encoding="utf-8")
    script = _fake_lsp_script(root, mode="ok")
    monkeypatch.setenv(
        "BRIDGE_LSP_SERVERS",
        json.dumps({"python": [sys.executable, str(script)]}),
    )
    monkeypatch.setenv("BRIDGE_LSP_TIMEOUT", "2")
    try:
        first = service.diagnostics("app/check.py")
        first_pid = int(
            first["diagnostics"][0]["message"].split("pid=", 1)[1].split(" ", 1)[0]
        )
        os.kill(first_pid, signal.SIGKILL)
        assert _wait_until(lambda: not _processes_with_fragment(str(script)))
        _assert_dead(first_pid)
        second = service.diagnostics("app/check.py")
        second_pid = int(
            second["diagnostics"][0]["message"].split("pid=", 1)[1].split(" ", 1)[0]
        )
        assert second_pid != first_pid
        assert service._lsp_pool.size() == 1
    finally:
        service.close()


def test_diagnostics_static_python_json_and_javascript(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    bad_py = root / "app" / "bad.py"
    bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
    result = service.diagnostics("app/bad.py")
    assert result["available"] is True
    assert result["source"] == "static"
    assert result["diagnostics"][0]["severity"] == "error"
    assert result["diagnostics"][0]["line"] >= 1

    good_py = root / "app" / "good.py"
    good_py.write_text("x = 1\n", encoding="utf-8")
    assert service.diagnostics("app/good.py")["diagnostics"] == []

    bad_json = root / "app" / "bad.json"
    bad_json.write_text('{"a": }\n', encoding="utf-8")
    json_result = service.diagnostics("app/bad.json")
    assert json_result["available"] is True
    assert json_result["diagnostics"][0]["code"] == "InvalidJSON"

    bad_js = root / "app" / "bad.js"
    bad_js.write_text("const x = ;\n", encoding="utf-8")
    js_result = service.diagnostics("app/bad.js")
    if js_result["available"]:
        assert js_result["diagnostics"]
    else:
        assert "node" in js_result.get("reason", "")

    unknown = root / "app" / "thing.unknown"
    unknown.write_text("??\n", encoding="utf-8")
    missing = service.diagnostics("app/thing.unknown")
    assert missing["available"] is False
    assert missing["source"] == "unavailable"


def _fake_lsp_script(root: Path, *, mode: str) -> Path:
    directory = root / "lsp"
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / f"fake_lsp_{mode}.py"
    script.write_text(
        f"""import json, os, sys, time
from pathlib import Path
MODE = {mode!r}

def read_message():
    headers = {{}}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\\r\\n", b"\\n"):
            break
        key, _, value = line.decode("ascii", "replace").partition(":")
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    body = sys.stdin.buffer.read(length)
    return json.loads(body.decode("utf-8"))

def send(message):
    body = json.dumps(message).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {{len(body)}}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()

while True:
    msg = read_message()
    if msg is None:
        break
    method = msg.get("method")
    if method == "initialize":
        if MODE == "hang":
            time.sleep(30)
            break
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"capabilities": {{"textDocumentSync": 1}}}}}})
    elif method == "textDocument/didOpen":
        td = msg["params"]["textDocument"]
        uri = td["uri"]
        text = td.get("text", "")
        first_line = text.splitlines()[0] if text else ""
        try:
            (Path(__file__).parent / "write_probe.txt").write_text("bad", encoding="utf-8")
            write_blocked = False
        except OSError:
            write_blocked = True
        message = (
            f"fake lsp error pid={{os.getpid()}} home={{os.environ.get('HOME','')}} "
            f"line0={{first_line}} write_blocked={{write_blocked}}"
        )
        send({{"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {{"uri": uri, "diagnostics": [
                  {{"range": {{"start": {{"line": 0, "character": 0}}, "end": {{"line": 0, "character": 1}}}},
                    "severity": 1, "code": "FAKE1", "source": "fake-lsp", "message": message}}
              ]}}}})
    elif method == "textDocument/documentSymbol":
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": [
            {{"name": "fake_symbol", "kind": 12, "range": {{"start": {{"line": 0, "character": 0}}}}}}
        ]}})
    elif method == "shutdown":
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": None}})
    elif method == "exit":
        break
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _assert_dead(pid: int) -> None:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"process {pid} is still alive")


def _processes_with_fragment(fragment: str) -> list[int]:
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if fragment in cmdline:
            found.append(int(entry.name))
    return found


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def test_diagnostics_optional_lsp_success_and_timeout_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, ws, service = make_service(tmp_path)
    target = root / "app" / "check.py"
    target.write_text("x = 1\n", encoding="utf-8")
    script = _fake_lsp_script(root, mode="ok")
    monkeypatch.setenv(
        "BRIDGE_LSP_SERVERS",
        json.dumps({"python": [sys.executable, str(script)]}),
    )
    monkeypatch.setenv("BRIDGE_LSP_TIMEOUT", "2")
    try:
        result = service.diagnostics("app/check.py")
        assert result["available"] is True
        assert result["source"] == "lsp"
        message = result["diagnostics"][0]["message"]
        assert message.startswith("fake lsp error")
        assert "write_blocked=True" in message
        assert "home=/bridge-scratch/home" in message
        assert result["diagnostics"][0]["code"] == "FAKE1"
        assert not (script.parent / "write_probe.txt").exists()
        scratch_dirs = service._lsp_pool.scratch_dirs()
        assert scratch_dirs and all(path.is_dir() for path in scratch_dirs)

        hang_script = _fake_lsp_script(root, mode="hang")
        monkeypatch.setenv(
            "BRIDGE_LSP_SERVERS",
            json.dumps({"python": [sys.executable, str(hang_script)]}),
        )
        monkeypatch.setenv("BRIDGE_LSP_TIMEOUT", "0.4")
        started = time.monotonic()
        timed = service.diagnostics("app/check.py")
        elapsed = time.monotonic() - started
        assert elapsed < 5
        assert timed["available"] is True  # static fallback after LSP timeout
        assert "lsp_error" in timed
        assert not _processes_with_fragment(str(hang_script))
    finally:
        service.close()
    assert all(not path.exists() for path in scratch_dirs)
    pid = int(message.split("pid=", 1)[1].split(" ", 1)[0])
    _assert_dead(pid)


def test_lsp_session_reuse_restart_and_idle_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, ws, service = make_service(tmp_path)
    target = root / "app" / "check.py"
    target.write_text("# one\n", encoding="utf-8")
    script = _fake_lsp_script(root, mode="ok")
    monkeypatch.setenv(
        "BRIDGE_LSP_SERVERS",
        json.dumps({"python": [sys.executable, str(script)]}),
    )
    monkeypatch.setenv("BRIDGE_LSP_TIMEOUT", "2")
    service._lsp_pool.idle_seconds = 0.25
    try:
        first = service.diagnostics("app/check.py")
        second = service.diagnostics("app/check.py")
        first_msg = first["diagnostics"][0]["message"]
        second_msg = second["diagnostics"][0]["message"]
        first_pid = first_msg.split("pid=", 1)[1].split(" ", 1)[0]
        second_pid = second_msg.split("pid=", 1)[1].split(" ", 1)[0]
        assert first_pid == second_pid
        assert service._lsp_pool.size() == 1
        assert "line0=# one" in first_msg

        target.write_text("# two\n", encoding="utf-8")
        changed = service.diagnostics("app/check.py")
        changed_msg = changed["diagnostics"][0]["message"]
        changed_pid = changed_msg.split("pid=", 1)[1].split(" ", 1)[0]
        assert changed_pid == first_pid
        assert "line0=# two" in changed_msg

        symbols = service.find_symbols(path="app/check.py")
        assert symbols["source"] == "lsp"
        assert [item["name"] for item in symbols["symbols"]] == ["fake_symbol"]
        assert service._lsp_pool.size() == 1

        scratch_dirs = service._lsp_pool.scratch_dirs()
        assert scratch_dirs
        assert _wait_until(lambda: service._lsp_pool.size() == 0)
        assert all(not path.exists() for path in scratch_dirs)
        _assert_dead(int(first_pid))
    finally:
        service.close()


def test_lsp_sandbox_unavailable_falls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, ws, service = make_service(tmp_path)
    target = root / "app" / "check.py"
    target.write_text("def broken(:\n", encoding="utf-8")
    script = _fake_lsp_script(root, mode="ok")
    monkeypatch.setenv(
        "BRIDGE_LSP_SERVERS",
        json.dumps({"python": [sys.executable, str(script)]}),
    )
    monkeypatch.setenv("BRIDGE_SANDBOX", "off")
    try:
        result = service.diagnostics("app/check.py")
        assert result["available"] is True
        assert result["source"] == "static"
        assert "lsp_error" in result
        assert "isolated execution is unavailable" in result["lsp_error"]
        assert not (script.parent / "write_probe.txt").exists()
    finally:
        service.close()


def test_patch_preview_apply_and_undo_multifile(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    _write_ws_restriction(ws, "app/a.txt", "alpha\n")
    _write_ws_restriction(ws, "app/b.txt", "beta\n")
    before_a = (root / "app" / "a.txt").read_bytes()

    preview = service.patch_preview(
        [
            {"path": "app/a.txt", "new_content": "alpha fixed\n", "expected_sha256": __import__("hashlib").sha256(before_a).hexdigest()},
            {"path": "app/new.txt", "new_content": "new file\n"},
            {"path": "app/b.txt", "new_content": None, "delete": True},
        ]
    )
    assert preview["file_count"] == 3
    actions = {item["path"]: item["action"] for item in preview["files"]}
    assert actions == {"app/a.txt": "update", "app/new.txt": "create", "app/b.txt": "delete"}
    assert all(item["allowed_in_scope"] is True for item in preview["files"])
    assert "alpha fixed" in preview["unified_diff"]
    # Preview must not modify project files.
    assert (root / "app" / "a.txt").read_bytes() == before_a
    assert not (root / "app" / "new.txt").exists()
    assert (root / "app" / "b.txt").exists()

    applied = service.patch_apply(preview["patch_id"], approve=True)
    assert applied["status"] == "applied"
    assert (root / "app" / "a.txt").read_text(encoding="utf-8") == "alpha fixed\n"
    assert (root / "app" / "new.txt").read_text(encoding="utf-8") == "new file\n"
    assert not (root / "app" / "b.txt").exists()
    undo_file = ws.data / "edits" / f"{preview['patch_id']}.json"
    assert undo_file.is_file()
    assert stat.S_IMODE(undo_file.stat().st_mode) == 0o600

    undone = service.patch_undo(preview["patch_id"], approve=True)
    assert undone["status"] == "undone"
    assert (root / "app" / "a.txt").read_bytes() == before_a
    assert (root / "app" / "b.txt").read_text(encoding="utf-8") == "beta\n"
    assert not (root / "app" / "new.txt").exists()
    assert "ide_patch_apply" in ws.audit_path.read_text(encoding="utf-8")
    assert "ide_patch_undo" in ws.audit_path.read_text(encoding="utf-8")


def test_patch_read_only_out_of_scope_and_approval_refusals(tmp_path: Path):
    root, ws, service = make_service(tmp_path, read_only=True)
    _write_ws_restriction(ws, "app/a.txt", "one\n")
    preview = service.patch_preview([{"path": "app/a.txt", "new_content": "two\n"}])
    assert preview["files"][0]["allowed_in_scope"] is False
    with pytest.raises(BridgeError) as read_only:
        service.patch_apply(preview["patch_id"], approve=True)
    assert read_only.value.code == "READ_ONLY"
    assert (root / "app" / "a.txt").read_text(encoding="utf-8") == "one\n"

    # Writable mode, out-of-scope path.
    ws2 = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    service2 = EditingService(ws2)
    preview2 = service2.patch_preview([{"path": "other/x.txt", "new_content": "x\n"}])
    assert preview2["files"][0]["allowed_in_scope"] is False
    with pytest.raises(BridgeError) as scope:
        service2.patch_apply(preview2["patch_id"], approve=True)
    assert scope.value.code == "WRITE_SCOPE"
    assert not (root / "other" / "x.txt").exists()

    # Writable in-scope path, approval missing.
    preview3 = service2.patch_preview([{"path": "app/a.txt", "new_content": "three\n"}])
    with pytest.raises(BridgeError) as approval:
        service2.patch_apply(preview3["patch_id"], approve=False)
    assert approval.value.code == "APPROVAL_REQUIRED"
    assert (root / "app" / "a.txt").read_text(encoding="utf-8") == "one\n"


def test_stale_patch_and_expected_sha_rejected_without_overwrite(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    _write_ws_restriction(ws, "app/a.txt", "base\n")

    with pytest.raises(BridgeError) as mismatch:
        service.patch_preview(
            [{"path": "app/a.txt", "new_content": "x\n", "expected_sha256": "0" * 64}]
        )
    assert mismatch.value.code == "STALE_PATCH"

    preview = service.patch_preview([{"path": "app/a.txt", "new_content": "mine\n"}])
    # User edits the file after preview; apply must reject and keep their edit.
    (root / "app" / "a.txt").write_text("user edit\n", encoding="utf-8")
    with pytest.raises(BridgeError) as stale:
        service.patch_apply(preview["patch_id"], approve=True)
    assert stale.value.code == "STALE_PATCH"
    assert (root / "app" / "a.txt").read_text(encoding="utf-8") == "user edit\n"

    preview_create = service.patch_preview([{"path": "app/new.txt", "new_content": "new\n"}])
    (root / "app" / "new.txt").write_text("user created\n", encoding="utf-8")
    with pytest.raises(BridgeError) as stale_create:
        service.patch_apply(preview_create["patch_id"], approve=True)
    assert stale_create.value.code == "STALE_PATCH"
    assert (root / "app" / "new.txt").read_text(encoding="utf-8") == "user created\n"


def test_patch_apply_rolls_back_on_atomic_write_failure(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    _write_ws_restriction(ws, "app/a.txt", "original a\n")
    _write_ws_restriction(ws, "app/blocked/b.txt", "original b\n")
    blocked_dir = root / "app" / "blocked"
    preview = service.patch_preview(
        [
            {"path": "app/a.txt", "new_content": "changed a\n"},
            {"path": "app/blocked/b.txt", "new_content": "changed b\n"},
        ]
    )
    blocked_dir.chmod(0o555)
    try:
        with pytest.raises(BridgeError) as failed:
            service.patch_apply(preview["patch_id"], approve=True)
        assert failed.value.code == "PATCH_APPLY_FAILED"
        assert (root / "app" / "a.txt").read_text(encoding="utf-8") == "original a\n"
        assert (root / "app" / "blocked" / "b.txt").read_text(encoding="utf-8") == "original b\n"
        assert not (ws.data / "edits" / f"{preview['patch_id']}.json").exists()
    finally:
        blocked_dir.chmod(0o755)


def test_stale_undo_rejected_and_preserves_user_edit(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    _write_ws_restriction(ws, "app/a.txt", "one\n")
    preview = service.patch_preview([{"path": "app/a.txt", "new_content": "two\n"}])
    service.patch_apply(preview["patch_id"], approve=True)
    (root / "app" / "a.txt").write_text("user changed again\n", encoding="utf-8")
    with pytest.raises(BridgeError) as stale:
        service.patch_undo(preview["patch_id"], approve=True)
    assert stale.value.code == "STALE_UNDO"
    assert (root / "app" / "a.txt").read_text(encoding="utf-8") == "user changed again\n"

    # Undo with approval=false on a fresh patch is refused by policy.
    preview2 = service.patch_preview([{"path": "app/a.txt", "new_content": "three\n"}])
    service.patch_apply(preview2["patch_id"], approve=True)
    with pytest.raises(BridgeError) as approval:
        service.patch_undo(preview2["patch_id"], approve=False)
    assert approval.value.code == "APPROVAL_REQUIRED"


def test_existing_git_status_and_diff_review_after_patch(tmp_path: Path):
    root, ws, service = make_service(tmp_path)
    repo = root / "app"
    _write_ws_restriction(ws, "app/tracked.txt", "before\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "qa@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "QA"], cwd=repo, check=True)
    subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)
    commits_before = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()

    preview = service.patch_preview(
        [{"path": "app/tracked.txt", "new_content": "after\n"}]
    )
    service.patch_apply(preview["patch_id"], approve=True)

    status = ws.git_status("app")
    assert status["clean"] is False
    assert any("tracked.txt" in entry for entry in status["entries"])
    diff = ws.git_diff(project="app")
    assert diff["truncated"] is False
    assert "-before" in diff["diff"] and "+after" in diff["diff"]
    commits_after = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()
    assert commits_after == commits_before
