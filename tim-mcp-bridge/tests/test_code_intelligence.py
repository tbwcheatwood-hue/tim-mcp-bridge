"""Real-file tests for bounded incremental code intelligence."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge import intelligence as intelligence_module  # noqa: E402
from bridge.intelligence import IntelligenceService  # noqa: E402
from bridge.workspace import BridgeError, Workspace  # noqa: E402


@pytest.fixture()
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Workspace, IntelligenceService]:
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path / "data"))
    root = tmp_path / "ws"
    app = root / "app"
    (app / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".env").write_text("SECRET_TOKEN = 'do-not-index'\n", encoding="utf-8")
    (root / ".git" / "config").write_text("token = do-not-index\n", encoding="utf-8")
    (app / "src" / "b.py").write_text("VALUE = 41\n\ndef helper(x):\n    return x + 1\n", encoding="utf-8")
    (app / "src" / "a.py").write_text(
        "from .b import helper\n\nclass BaseThing:\n    def run(self):\n        return 1\n\n"
        "class ChildThing(BaseThing):\n    def run(self):\n        return helper(1)\n",
        encoding="utf-8",
    )
    (app / "web.js").write_text(
        "import { panel } from './lib.js';\nconst p = require('./other.js');\n"
        "class Panel extends BasePanel {}\nfunction paint() { return panel; }\n",
        encoding="utf-8",
    )
    (app / "lib.js").write_text("export const panel = 1;\n", encoding="utf-8")
    (app / "other.js").write_text("module.exports = 2;\n", encoding="utf-8")
    (app / "main.rs").write_text(
        "use crate::util::Thing;\nmod util;\nstruct Thing;\ntrait Draw {}\nimpl Draw for Thing {}\nfn main() {}\n",
        encoding="utf-8",
    )
    (app / "util.rs").write_text("pub struct Thing;\n", encoding="utf-8")
    (app / "go.mod").write_text("module example.com/app\n\ngo 1.22\n", encoding="utf-8")
    (app / "main.go").write_text(
        'package main\n\nimport (\n    "fmt"\n    "example.com/app/lib"\n)\n\nfunc main() { fmt.Println() }\n',
        encoding="utf-8",
    )
    (app / "lib").mkdir()
    (app / "lib" / "lib.go").write_text("package lib\n\nfunc Serve() {}\n", encoding="utf-8")
    ws = Workspace(root=root, read_only=True, kill_switch=False)
    return root, ws, IntelligenceService(ws)


def test_index_incremental_change_detection_and_safety(service):
    root, _ws, svc = service
    first = svc.index()
    assert first["version"] == 1
    assert first["indexed_files"] >= 7
    assert first["updated_files"] == first["indexed_files"] + first.get("skipped_files", 0) or first["updated_files"] >= 1
    paths = {item["path"] for item in first["files"]}
    assert "app/src/a.py" in paths
    assert ".env" not in paths and ".git/config" not in paths
    assert "do-not-index" not in json.dumps(first)

    second = svc.index()
    assert second["reused_files"] >= 1
    assert second["updated_files"] == 0
    assert second["rebuilt"] is False and second["incremental"] is True

    (root / "app" / "src" / "a.py").write_text(
        "from .b import helper\n\nclass ChildThing(BaseThing):\n    def run(self):\n        return helper(2)\n",
        encoding="utf-8",
    )
    third = svc.index()
    assert third["updated_files"] == 1
    assert third["removed_files"] == 0

    (root / "app" / "lib.js").unlink()
    fourth = svc.index()
    assert fourth["removed_files"] == 1
    assert "app/lib.js" not in {item["path"] for item in fourth["files"]}

    index_file = _ws.data / "code_index.json"
    assert index_file.is_file()
    assert stat.S_IMODE(index_file.stat().st_mode) == 0o600
    assert json.loads(index_file.read_text(encoding="utf-8"))["version"] == 1


def test_index_limits_and_symlink_escape(service, tmp_path: Path):
    root, _ws, svc = service
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE-SECRET needle\n", encoding="utf-8")
    (root / "app" / "link.py").symlink_to(outside)
    original = intelligence_module.MAX_INDEX_FILES
    intelligence_module.MAX_INDEX_FILES = 2
    try:
        result = svc.index(rebuild=True)
    finally:
        intelligence_module.MAX_INDEX_FILES = original
    assert result["truncated"] is True
    assert any(item.startswith("files:") for item in result["limits"]["limits_hit"])
    assert result["count"] <= 2
    assert "OUTSIDE-SECRET" not in json.dumps(result)
    assert "app/link.py" not in json.dumps(result)


def test_definitions_references_and_implementations(service):
    _root, _ws, svc = service
    defs = svc.definitions("BaseThing", path="app")
    assert defs["count"] == 1
    item = defs["definitions"][0]
    assert item["path"] == "app/src/a.py"
    assert item["source"] == "python-ast"

    js = svc.definitions("Panel", path="app")
    assert js["count"] >= 1
    assert any(entry["source"] == "regex" for entry in js["definitions"])

    refs = svc.references("helper", path="app", context_lines=1)
    assert refs["source"] == "regex-heuristic"
    lines = {(item["path"], item["line"]) for item in refs["references"]}
    assert ("app/src/a.py", 1) in lines  # import line
    assert ("app/src/a.py", 9) in lines  # call line
    # The definition line itself is excluded.
    assert ("app/src/b.py", 3) not in lines

    impls = svc.implementations("BaseThing", path="app")
    assert impls["source"] == "regex-heuristic"
    assert any(item["name"] == "ChildThing" and item["path"] == "app/src/a.py" for item in impls["implementations"])
    js_impls = svc.implementations("BasePanel", path="app")
    assert any(item["name"] == "Panel" for item in js_impls["implementations"])
    rust_impls = svc.implementations("Draw", path="app")
    assert any(item["path"] == "app/main.rs" for item in rust_impls["implementations"])

    with pytest.raises(BridgeError) as bad:
        svc.definitions("x", path="../outside")
    assert bad.value.code == "PATH_DENIED"
    with pytest.raises(BridgeError) as secret:
        svc.definitions("SECRET", path=".env")
    assert secret.value.code == "PATH_DENIED"


def test_dependency_graph_python_javascript_rust_go(service):
    _root, _ws, svc = service
    deps = svc.dependencies(path="app")
    assert deps["files"] >= 5
    assert deps["internal_graph"]["app/src/a.py"] == ["app/src/b.py"]
    assert set(deps["internal_graph"]["app/web.js"]) == {"app/lib.js", "app/other.js"}
    assert "app/src/a.py" in deps["imports"]
    modules = {item["module"] for item in deps["imports"]["app/main.rs"]}
    assert "crate::util::Thing" in modules and "util" in modules
    assert any("crate::util::Thing" in entry for entry in deps["unresolved"])
    go_deps = svc.dependencies(path="app/main.go")
    assert any(entry["module"] == "fmt" for entry in go_deps["imports"]["app/main.go"])
    assert any(entry["module"] == "example.com/app/lib" for entry in go_deps["imports"]["app/main.go"])


def test_retrieve_is_bounded_utf8_safe_and_continues(service):
    root, _ws, svc = service
    text = "needle café " * 600 + "\n"
    (root / "app" / "long.txt").write_text(text, encoding="utf-8")
    result = svc.retrieve("café", path="app/long.txt", max_files=1, max_chars=800)
    assert result["count"] == 1
    assert result["chars_used"] <= 800
    assert result["truncated"] is True
    chunk = result["chunks"][0]
    chunk["content"].encode("utf-8")
    assert len(chunk["content"].encode("utf-8")) <= 800
    assert chunk["sha256"] and len(chunk["sha256"]) == 64
    assert chunk["start_line"] >= 1
    assert "café" in chunk["content"]

    many = "".join(f"needle line {i}\n" for i in range(1, 20)).encode("utf-8")
    (root / "app" / "many.txt").write_bytes(many)
    first = svc.retrieve("needle", path="app", max_files=1, max_chars=1000)
    assert first["candidate_files"] >= 2
    assert first["has_more"] is True
    assert first["next_cursor"]
    second = svc.retrieve("needle", path="app", max_files=1, max_chars=1000, cursor=first["next_cursor"])
    assert second["count"] >= 1
    assert second["chunks"][0]["path"] != first["chunks"][0]["path"]

    huge = svc.retrieve("needle", path="app", max_files=2, max_chars=1000)
    assert huge["chars_used"] <= 1000

    with pytest.raises(BridgeError) as traversal:
        svc.retrieve("needle", path="../outside")
    assert traversal.value.code == "PATH_DENIED"
