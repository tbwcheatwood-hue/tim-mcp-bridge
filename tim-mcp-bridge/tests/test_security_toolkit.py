"""Focused security regression tests for imported tools, previews and patches."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.build_runner import BuildRunner  # noqa: E402
from bridge.contracts import BuildTask, Permission, ProjectInfo  # noqa: E402
from bridge.registry import ToolRegistry, validate_arguments  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402
from bridge.editing import EditingService  # noqa: E402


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


def _task(task_id: str, operation: str, argv: list[str], **kwargs) -> BuildTask:
    return BuildTask(
        task_id=task_id,
        project="app",
        adapter="fake",
        operation=operation,
        label=f"app:{operation}",
        argv=tuple(argv),
        cwd="app",
        **kwargs,
    )


def _runner(tmp_path: Path, tasks: list[BuildTask], *, read_only: bool = False):
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    ws = Workspace(root=root, read_only=read_only, kill_switch=False, write_allow=("app",))
    return root, ws, BuildRunner(ws, _FakeAdapters(root, tasks))


def _workspace(tmp_path: Path) -> tuple[Path, Workspace]:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "app" / "hello.txt").write_text("hello\n", encoding="utf-8")
    (root / "readme.md").write_text("# ws\n", encoding="utf-8")
    return root, Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))


# -- imported schema / argument-model fuzzing --------------------------------


def test_imported_argument_model_handles_weird_schemas_and_keys() -> None:
    from bridge.server import _imported_arg_model

    weird_schemas = [
        None,
        {},
        {"type": "object", "properties": []},
        {"type": "object", "properties": None, "required": "text"},
        {"type": "object", "properties": {"text": "not-a-schema"}},
        {"type": "object", "properties": {"": {"type": "string"}}},
        {"type": "object", "properties": {"__proto__": {"type": "string"}}},
        {"type": "object", "properties": {"with space": {"type": "string"}}},
        {"type": "object", "properties": {"class": {"type": "string"}}},
        {"type": "object", "properties": {"a-b": {"type": "string"}}, "required": ["missing"]},
    ]
    for schema in weird_schemas:
        model = _imported_arg_model("fuzz_tool", schema)  # type: ignore[arg-type]
        assert model is not None
        dumped = model.model_validate({"text": "ok", "extra": True}).model_dump_one_level()
        assert dumped["text"] == "ok"
        assert dumped["extra"] is True


def test_imported_argument_model_ignores_malformed_required() -> None:
    from bridge.server import _imported_arg_model

    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": 123}
    model = _imported_arg_model("fuzz_required", schema)  # type: ignore[arg-type]
    dumped = model.model_validate({"text": "ok"}).model_dump_one_level()
    assert dumped["text"] == "ok"


def test_imported_argument_model_alias_fields_do_not_collide() -> None:
    from bridge.server import _imported_arg_model

    collision_schema = {
        "type": "object",
        "properties": {
            "arg_1": {"type": "string"},
            "x-custom": {"type": "string"},
        },
        "required": ["arg_1", "x-custom"],
    }
    model = _imported_arg_model("collision", collision_schema)
    dumped = model.model_validate({"arg_1": "one", "x-custom": "two"}).model_dump_one_level()
    assert dumped["arg_1"] == "one"
    assert dumped["x-custom"] == "two"


def test_validate_arguments_rejects_or_ignores_malformed_schemas_without_crashing() -> None:
    malformed_schemas = [
        None,
        {},
        {"type": "object", "properties": []},
        {"type": "object", "properties": {"a": {"type": ["string", 7]}}},
        {"type": "object", "required": "not-a-list"},
        {"type": "array"},
        {"type": "object", "properties": {"a": {"type": "string", "enum": "not-a-list"}}},
        {"type": "object", "properties": {"a": {"anyOf": [{"type": "string"}]}}, "additionalProperties": False},
    ]
    for schema in malformed_schemas:
        try:
            result = validate_arguments(schema, {"a": "x"}, tool="fuzz")  # type: ignore[arg-type]
        except BridgeError as exc:
            assert exc.code in {"INVALID_ARGUMENT", "INVALID_SCHEMA"}
        else:
            assert result == {"a": "x"}


def test_imported_registration_sanitizes_hostile_names_and_permissions(tmp_path: Path) -> None:
    _root, ws = _workspace(tmp_path)
    registry = ToolRegistry(ws)
    seen: list[dict] = []

    def handler(arguments: dict) -> dict:
        seen.append(arguments)
        return {"arguments": arguments}

    spec = registry.register_imported(
        "../../evil server",
        "../../evil tool\n",
        "fuzz",
        {"type": "object", "properties": {"text": {"type": "string"}}, "additionalProperties": True},
        handler,
        permissions=[Permission.READ],
    )
    assert spec.name.startswith("mcp_")
    assert "/" not in spec.name and "\n" not in spec.name
    assert registry.call(spec.name, {"text": "ok"}) == {"arguments": {"text": "ok"}}
    assert seen == [{"text": "ok"}]

    with pytest.raises(BridgeError) as bad_perm:
        registry.register_imported(
            "demo",
            "bad",
            "bad",
            {"type": "object"},
            handler,
            permissions=["admin"],
        )
    assert bad_perm.value.code == "INVALID_PERMISSION"


# -- imported path-key detection ---------------------------------------------


def test_imported_path_keys_and_nested_objects_are_confined(tmp_path: Path) -> None:
    _root, ws = _workspace(tmp_path)
    registry = ToolRegistry(ws)
    seen: list[dict] = []

    def handler(arguments: dict) -> dict:
        seen.append(arguments)
        return {"arguments": arguments}

    name = registry.register_imported(
        "demo",
        "echo",
        "echo",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "additionalProperties": True,
        },
        handler,
        permissions=[Permission.READ],
    ).name

    hostile_arguments = [
        {"path": "../outside.txt"},
        {"dest": "../outside.txt"},
        {"destination": "../outside.txt"},
        {"output": "../outside.txt"},
        {"output_path": "../outside.txt"},
        {"target_path": "../outside.txt"},
        {"save_path": "../outside.txt"},
        {"cwd": "../outside"},
        {"working_dir": "../outside"},
        {"options": {"destination": "../outside.txt"}},
        {"file": {"path": "../outside.txt"}},
        {"files": [{"path": "../outside.txt", "content": "ok"}]},
        {"source": {"file_path": "../outside.txt"}},
    ]
    for arguments in hostile_arguments:
        with pytest.raises(BridgeError) as denied:
            registry.call(name, arguments)
        assert denied.value.code == "PATH_DENIED", arguments
    assert seen == []

    safe = {
        "path": "app/ok.txt",
        "content": "../not-a-path",
        "body": {"text": "../not-a-path"},
        "nested": {"output_path": "app/out.txt"},
        "files": [{"path": "app/inside.txt", "content": "../not-a-path"}],
    }
    result = registry.call(name, safe)
    assert result["arguments"]["files"][0]["path"] == "app/inside.txt"
    assert seen[-1]["content"] == "../not-a-path"


# -- preview and artifact filtering ------------------------------------------


def test_preview_blocks_protected_files_directories_and_escaping_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ws, runner = _runner(
        tmp_path, [_task("fast", "test", [sys.executable, "-c", "pass"])]
    )
    dist = root / "app" / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("preview-ok", encoding="utf-8")
    (dist / ".env").write_text("SECRET=1", encoding="utf-8")
    (dist / ".env.local").write_text("SECRET=2", encoding="utf-8")
    (dist / ".env.example").write_text("SAFE=1", encoding="utf-8")
    (dist / ".git").mkdir()
    (dist / ".git" / "config").write_text("secret-config", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "leak.txt").write_text("OUTSIDE-SECRET", encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir()
    (assets / "visible.html").write_text("visible", encoding="utf-8")
    (assets / ".env").write_text("SECRET=3", encoding="utf-8")
    (assets / "escape").symlink_to(outside_dir, target_is_directory=True)
    (assets / "link-env").symlink_to(dist / ".env")
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "preview")
    started = runner.preview_start("app", port=0, approve=True)
    try:
        with urllib.request.urlopen(started["url"], timeout=5) as response:
            assert response.read() == b"preview-ok"
        with urllib.request.urlopen(started["url"] + "assets/", timeout=5) as response:
            listing = response.read().decode("utf-8")
        assert "visible.html" in listing
        for blocked_name in (".env", "escape", "link-env"):
            assert blocked_name not in listing
        for path in (
            ".env",
            ".env.local",
            ".git/config",
            "assets/.env",
            "assets/escape/leak.txt",
            "assets/link-env",
        ):
            with pytest.raises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(started["url"] + path, timeout=5)
            assert denied.value.code == 404, path
        with urllib.request.urlopen(started["url"] + ".env.example", timeout=5) as response:
            assert response.read() == b"SAFE=1"
    finally:
        runner.preview_stop(started["preview_id"], approve=True)


def test_artifact_report_skips_protected_files_and_escaping_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
    task = _task(
        "fast",
        "test",
        [sys.executable, "-c", "pass"],
        artifacts=(
            ".env",
            ".env.local",
            ".git/config",
            "leak.txt",
            "link-env.txt",
            "dist/index.html",
        ),
    )
    root, _ws, runner = _runner(tmp_path, [task])
    app = root / "app"
    (app / ".env").write_text("SECRET=1", encoding="utf-8")
    (app / ".env.local").write_text("SECRET=2", encoding="utf-8")
    (app / ".git").mkdir()
    (app / ".git" / "config").write_text("secret-git-config", encoding="utf-8")
    (app / "leak.txt").symlink_to(outside)
    (app / "link-env.txt").symlink_to(app / ".env")
    (app / "dist").mkdir()
    (app / "dist" / "index.html").write_text("public-artifact", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_ALLOWED_OPERATIONS", "test")
    result = runner.run("app", "test", approve=True)
    assert result["ok"] is True, result
    serialized = json.dumps(result)
    assert "OUTSIDE-SECRET" not in serialized
    assert "SECRET=1" not in serialized
    assert "secret-git-config" not in serialized
    by_pattern = {item["pattern"]: item for item in result["artifacts"]}
    for blocked in (".env", ".env.local", ".git/config", "leak.txt", "link-env.txt"):
        assert by_pattern[blocked]["exists"] is False, blocked
        assert by_pattern[blocked].get("sha256") is None
    assert by_pattern["dist/index.html"]["exists"] is True
    assert by_pattern["dist/index.html"]["bytes"] == len("public-artifact")


# -- patch stale checks and path safety --------------------------------------


def test_patch_preview_rejects_weird_paths_and_stale_state(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    ws = Workspace(root=root, read_only=False, kill_switch=False, write_allow=("app",))
    service = EditingService(ws)

    for bad_changes in (
        [{"path": ".env", "new_content": "x"}],
        [{"path": "../outside.txt", "new_content": "x"}],
        [{"path": "app/a.txt", "new_content": "x"}, {"path": "app/a.txt", "new_content": "y"}],
        [{"path": "app/a.txt", "new_content": "x", "delete": True}],
    ):
        with pytest.raises(BridgeError) as denied:
            service.patch_preview(bad_changes)
        assert denied.value.code in {"PATH_DENIED", "INVALID_ARGUMENT", "STALE_PATCH"}

    (root / "app" / "a.txt").write_text("base\n", encoding="utf-8")
    preview = service.patch_preview([{"path": "app/a.txt", "new_content": "changed\n"}])
    # A symlink swap after preview must not let apply overwrite the target.
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (root / "app" / "a.txt").unlink()
    (root / "app" / "a.txt").symlink_to(outside)
    with pytest.raises(BridgeError) as denied_apply:
        service.patch_apply(preview["patch_id"], approve=True)
    assert denied_apply.value.code in {"STALE_PATCH", "PATH_DENIED"}
    assert outside.read_text(encoding="utf-8") == "outside\n"
