"""Adapter contract tests with real manifests, toolchains and temp fixtures.

No network access or package installation is used. Toolchain-backed tests are
skipped only when the corresponding executable is actually absent; the
catalog tests assert honest statuses for missing/unverified adapters either way.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridge.adapters import AdapterRegistry, catalog, detect_projects, tasks  # noqa: E402
from bridge.contracts import BuildTask, Operation, VerificationStatus  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "toolkit"


def _copy_fixture(tmp_path: Path, name: str) -> tuple[Path, Path]:
    workspace = tmp_path / "ws"
    project = workspace / name
    shutil.copytree(FIXTURES / name, project)
    return workspace, project


def _run_task(project_dir: Path, task: BuildTask, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ)
    run_env.setdefault("CARGO_NET_OFFLINE", "true")
    if env:
        run_env.update(env)
    if task.setup_argv:
        setup = subprocess.run(
            list(task.setup_argv),
            cwd=str(project_dir),
            env=run_env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert setup.returncode == 0, f"setup failed: {setup.stdout}\n{setup.stderr}"
    return subprocess.run(
        list(task.argv),
        cwd=str(project_dir),
        env=run_env,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )


@pytest.fixture(autouse=True)
def _clear_adapter_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_ADAPTERS_FILE", raising=False)


def test_python_adapter_discovers_tests_and_builds_real_zipapp_artifact(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = workspace / "cli_app"
    (app / "cliapp").mkdir(parents=True)
    (app / "tests").mkdir()
    (app / "pyproject.toml").write_text('[project]\nname = "cliapp"\nversion = "0.1.0"\n', encoding="utf-8")
    (app / "cliapp" / "__init__.py").write_text("", encoding="utf-8")
    (app / "cliapp" / "__main__.py").write_text("print('hello from cli')\n", encoding="utf-8")
    (app / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")

    registry = AdapterRegistry(workspace)
    projects = registry.detect_projects()
    assert [(project.path, "python" in project.adapters) for project in projects] == [("cli_app", True)]
    listed = registry.tasks(project="cli_app")
    by_op = {task.operation: task for task in listed}
    assert set(by_op) >= {"test", "build", "package", "lint", "format_check", "type_check"}
    assert by_op["test"].available is True
    assert by_op["build"].available is True
    assert by_op["lint"].available is False
    assert "ruff" in (by_op["lint"].unavailable_reason or "")
    assert registry.validate_task(by_op["test"]) == []

    test_result = _run_task(app, by_op["test"])
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    assert "1 passed" in test_result.stdout

    build_result = _run_task(app, by_op["build"])
    assert build_result.returncode == 0, build_result.stdout + build_result.stderr
    artifact = app / "dist" / "cliapp.pyz"
    assert artifact.is_file() and artifact.stat().st_size > 0
    run_artifact = subprocess.run(
        [sys.executable, str(artifact)],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert run_artifact.returncode == 0
    assert "hello from cli" in run_artifact.stdout

    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "python")
    assert entry["status"] == VerificationStatus.VERIFIED.value
    assert entry["verification"]["python"] == "verified"
    python_tool = next(item for item in entry["toolchains"] if item["name"] == "python")
    assert python_tool["installed"] is True
    assert python_tool["version"]


def test_node_adapter_discovers_scripts_and_builds_web_artifact(tmp_path: Path) -> None:
    if not (shutil.which("node") and shutil.which("npm")):
        pytest.skip("node/npm not installed")
    workspace = tmp_path / "ws"
    app = workspace / "web_app"
    (app / "scripts").mkdir(parents=True)
    (app / "test").mkdir()
    (app / "package.json").write_text(
        json.dumps(
            {
                "name": "web-app",
                "private": True,
                "scripts": {
                    "test": "node --test",
                    "build": "node scripts/build.mjs",
                },
                "dependencies": {"react": "^18.0.0"},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (app / "test" / "app.test.mjs").write_text(
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "test('math', () => assert.equal(1 + 1, 2));\n",
        encoding="utf-8",
    )
    (app / "scripts" / "build.mjs").write_text(
        "import fs from 'node:fs';\n"
        "fs.mkdirSync('dist', {recursive: true});\n"
        "fs.writeFileSync('dist/index.html', '<!doctype html><title>built</title>');\n",
        encoding="utf-8",
    )

    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "web_app" in projects
    assert "node" in projects["web_app"].adapters
    assert {"javascript", "react", "npm"} <= set(projects["web_app"].ecosystems)
    listed = registry.tasks(project="web_app")
    by_op = {task.operation: task for task in listed}
    assert set(by_op) >= {"test", "build"}
    for task in by_op.values():
        assert task.trusted is False
        assert task.requires_approval is True
        assert task.source.startswith("package.json#scripts.")
    assert registry.validate_task(by_op["build"]) == []

    test_result = _run_task(app, by_op["test"])
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    build_result = _run_task(app, by_op["build"])
    assert build_result.returncode == 0, build_result.stdout + build_result.stderr
    built = app / "dist" / "index.html"
    assert built.is_file()
    assert "built" in built.read_text(encoding="utf-8")

    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "node")
    assert entry["status"] == VerificationStatus.VERIFIED.value
    assert entry["verification"]["javascript"] == "verified"
    assert entry["verification"]["typescript"] == "implemented_unverified"
    assert entry["verification"]["react"] == "implemented_unverified"

    # A script that downloads dependencies is marked for explicit approval.
    download_app = workspace / "download_app"
    download_app.mkdir()
    (download_app / "package.json").write_text(
        json.dumps({"name": "dl", "scripts": {"build": "npm install && node build.js"}}),
        encoding="utf-8",
    )
    download_tasks = registry.tasks(project="download_app", operation="build")
    assert download_tasks
    assert download_tasks[0].downloads is True
    assert download_tasks[0].trusted is False
    assert download_tasks[0].requires_approval is True


def test_cpp_cmake_real_build_and_makefile_target_is_untrusted(tmp_path: Path) -> None:
    if not (shutil.which("gcc") and shutil.which("cmake") and shutil.which("make")):
        pytest.skip("gcc/cmake/make not installed")
    workspace = tmp_path / "ws"
    native = workspace / "native_app"
    native.mkdir(parents=True)
    (native / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "project(native_app C)\n"
        "add_executable(native_app main.c)\n",
        encoding="utf-8",
    )
    (native / "main.c").write_text('#include <stdio.h>\nint main(void){puts("native ok");return 0;}\n', encoding="utf-8")

    make_app = workspace / "make_app"
    make_app.mkdir()
    (make_app / "Makefile").write_text("build:\n\t@echo make-build\n\ntest:\n\t@echo make-test\n", encoding="utf-8")
    (make_app / "main.c").write_text("int main(void){return 0;}\n", encoding="utf-8")

    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "cpp" in projects["native_app"].adapters
    assert "cpp" in projects["make_app"].adapters
    cmake_build = next(task for task in registry.tasks(project="native_app", operation="build") if task.adapter == "cpp")
    assert cmake_build.available is True
    assert cmake_build.setup_argv[:3] == ("cmake", "-S", ".")
    assert registry.validate_task(cmake_build) == []
    built = _run_task(native, cmake_build)
    assert built.returncode == 0, built.stdout + built.stderr
    artifact = native / "build" / "native_app"
    assert artifact.is_file() and os.access(artifact, os.X_OK)
    run_native = subprocess.run([str(artifact)], text=True, capture_output=True, timeout=30, check=False)
    assert run_native.returncode == 0
    assert "native ok" in run_native.stdout

    make_tasks = registry.tasks(project="make_app")
    make_build = next(task for task in make_tasks if task.operation == "build")
    assert make_build.argv == ("make", "build")
    assert make_build.trusted is False
    assert make_build.requires_approval is True
    assert make_build.source == "Makefile#build"

    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "cpp")
    assert entry["status"] == VerificationStatus.VERIFIED.value
    assert entry["verification"]["c"] == "verified"
    assert entry["verification"]["cpp"] == "verified"


def test_rust_cargo_discovery_and_real_offline_build(tmp_path: Path) -> None:
    if not (shutil.which("cargo") and shutil.which("rustc")):
        pytest.skip("cargo/rustc not installed")
    workspace = tmp_path / "ws"
    app = workspace / "rust_app"
    (app / "src").mkdir(parents=True)
    (app / "Cargo.toml").write_text(
        '[package]\nname = "rsoffline"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (app / "src" / "main.rs").write_text('fn main() { println!("rust ok"); }\n', encoding="utf-8")

    registry = AdapterRegistry(workspace)
    tasks = registry.tasks(project="rust_app")
    build_variants = {task.variant: task for task in tasks if task.operation == "build"}
    assert {"debug", "release"} <= set(build_variants)
    listed = {task.operation: task for task in tasks if task.operation != "build" or task.variant == "debug"}
    assert set(listed) >= {"test", "build", "package", "lint", "format_check", "type_check"}
    assert listed["build"].artifacts == ("target/debug/rsoffline",)
    assert listed["build"].downloads is False
    assert registry.validate_task(listed["build"]) == []
    result = _run_task(app, listed["build"], env={"CARGO_NET_OFFLINE": "true"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "target" / "debug" / "rsoffline").is_file()
    test_result = _run_task(app, listed["test"], env={"CARGO_NET_OFFLINE": "true"})
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "rust")
    assert entry["status"] == VerificationStatus.VERIFIED.value


def test_dart_adapter_real_compile_and_flutter_unverified(tmp_path: Path) -> None:
    if not shutil.which("dart"):
        pytest.skip("dart not installed")
    workspace = tmp_path / "ws"
    app = workspace / "dart_app"
    (app / "bin").mkdir(parents=True)
    (app / "pubspec.yaml").write_text("name: dartoffline\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\n", encoding="utf-8")
    (app / "bin" / "main.dart").write_text("void main() { print('dart ok'); }\n", encoding="utf-8")
    registry = AdapterRegistry(workspace)
    listed = {task.operation: task for task in registry.tasks(project="dart_app")}
    assert "build" in listed and listed["build"].available is True
    assert registry.validate_task(listed["build"]) == []
    result = _run_task(app, listed["build"])
    assert result.returncode == 0, result.stdout + result.stderr
    artifact = app / "build" / "dartoffline"
    assert artifact.is_file()
    run_art = subprocess.run([str(artifact)], text=True, capture_output=True, timeout=30, check=False)
    assert run_art.returncode == 0
    assert "dart ok" in run_art.stdout
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "dart")
    assert entry["status"] == VerificationStatus.VERIFIED.value
    assert entry["verification"]["dart"] == "verified"
    if shutil.which("flutter"):
        assert entry["verification"]["flutter"] == "verified"
    else:
        assert entry["verification"]["flutter"] == "missing_toolchain"


def test_flutter_fixture_real_widget_test_analysis_and_format(tmp_path: Path) -> None:
    workspace, app = _copy_fixture(tmp_path, "flutter_app")
    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "flutter_app" in projects
    assert "dart" in projects["flutter_app"].adapters
    assert "flutter" in projects["flutter_app"].ecosystems
    by_op = {task.operation: task for task in registry.tasks(project="flutter_app")}
    assert {"lint", "format_check", "test", "build", "package"} <= set(by_op)
    assert by_op["test"].argv == ("flutter", "test")
    assert by_op["test"].downloads is True  # source fixture has no .dart_tool cache
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "dart")
    if not (shutil.which("flutter") and shutil.which("dart")):
        assert entry["verification"]["flutter"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert not any(task.available for task in by_op.values() if task.operation in {"lint", "test", "build", "package"})
        errors = registry.validate_task(by_op["test"])
        assert errors and any("toolchain missing" in error for error in errors)
        pytest.skip("flutter/dart not installed")
    assert registry.validate_task(by_op["test"]) == []

    assert registry.validate_task(by_op["test"]) == []
    test_result = _run_task(app, by_op["test"])
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    # Flutter 3.50 changes its default runner summary in GitHub Actions.
    # Still require the actual named test and a successful completion.
    assert "renders fixture text" in test_result.stdout
    assert ("All tests passed" in test_result.stdout or "1 test passed." in test_result.stdout)
    analyze_result = _run_task(app, by_op["lint"])
    assert analyze_result.returncode == 0, analyze_result.stdout + analyze_result.stderr
    format_result = _run_task(app, by_op["format_check"])
    assert format_result.returncode == 0, format_result.stdout + format_result.stderr
    assert entry["status"] == VerificationStatus.VERIFIED.value
    assert entry["verification"]["flutter"] == "verified"


def test_go_fixture_discovery_and_real_build_when_go_present(tmp_path: Path) -> None:
    workspace, app = _copy_fixture(tmp_path, "go_app")
    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "go_app" in projects and "go" in projects["go_app"].adapters
    by_op = {task.operation: task for task in registry.tasks(project="go_app")}
    assert {"lint", "format_check", "test", "build", "package"} <= set(by_op)
    assert by_op["test"].argv == ("go", "test", "./...")
    assert by_op["package"].artifacts == ("dist/*",)
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "go")
    if not by_op["test"].available:
        assert entry["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert entry["verification"]["go"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert all(not task.available for task in by_op.values())
        errors = registry.validate_task(by_op["test"])
        assert errors and all("toolchain missing" in error for error in errors)
        pytest.skip("usable Go toolchain not installed")

    assert by_op["format_check"].available is bool(shutil.which("gofmt"))
    assert registry.validate_task(by_op["test"]) == []
    test_result = _run_task(app, by_op["test"])
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    package_result = _run_task(app, by_op["package"])
    assert package_result.returncode == 0, package_result.stdout + package_result.stderr
    artifact = app / "dist" / "app"
    assert artifact.is_file()
    run_art = subprocess.run([str(artifact)], text=True, capture_output=True, timeout=30, check=False)
    assert run_art.returncode == 0 and "go fixture ok" in run_art.stdout


def test_jvm_fixture_discovery_and_real_maven_build_when_present(tmp_path: Path) -> None:
    workspace, app = _copy_fixture(tmp_path, "jvm_app")
    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "jvm_app" in projects and "jvm" in projects["jvm_app"].adapters
    by_op = {task.operation: task for task in registry.tasks(project="jvm_app")}
    assert {"test", "build", "package"} <= set(by_op)
    assert by_op["build"].source == "pom.xml"
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "jvm")
    if not (shutil.which("java") and shutil.which("javac") and shutil.which("mvn")):
        assert entry["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert entry["verification"]["java"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert all(not task.available for task in by_op.values())
        errors = registry.validate_task(by_op["build"])
        assert errors and all("toolchain missing" in error for error in errors)
        pytest.skip("java/javac/mvn not installed")

    assert registry.validate_task(by_op["build"]) == []
    test_result = _run_task(app, by_op["test"], env={"MAVEN_OPTS": "-Dmaven.repo.local=" + str(tmp_path / "m2")})
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    package_result = _run_task(app, by_op["package"], env={"MAVEN_OPTS": "-Dmaven.repo.local=" + str(tmp_path / "m2")})
    assert package_result.returncode == 0, package_result.stdout + package_result.stderr
    assert list((app / "target").glob("*.jar"))


def test_dotnet_fixture_discovery_and_real_build_when_present(tmp_path: Path) -> None:
    workspace, app = _copy_fixture(tmp_path, "dotnet_app")
    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "dotnet_app" in projects and "dotnet" in projects["dotnet_app"].adapters
    by_op = {task.operation: task for task in registry.tasks(project="dotnet_app")}
    assert {"test", "build", "package", "lint", "format_check"} <= set(by_op)
    assert by_op["build"].setup_argv == ("dotnet", "restore")
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "dotnet")
    if not shutil.which("dotnet"):
        assert entry["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert entry["verification"]["csharp"] == VerificationStatus.MISSING_TOOLCHAIN.value
        assert all(not task.available for task in by_op.values())
        errors = registry.validate_task(by_op["build"])
        assert errors and all("toolchain missing" in error for error in errors)
        pytest.skip("dotnet not installed")

    assert registry.validate_task(by_op["build"]) == []
    build_result = _run_task(app, by_op["build"])
    assert build_result.returncode == 0, build_result.stdout + build_result.stderr
    assert list(app.glob("**/bin/Release/**/*"))


def test_declarative_fixture_recipe_runs_real_tasks_without_becoming_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, app = _copy_fixture(tmp_path, "recipe_app")
    monkeypatch.setenv("BRIDGE_ADAPTERS_FILE", str(app / "adapters.json"))
    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert "recipe_app" in projects and "recipe_lang" in projects["recipe_app"].adapters
    by_op = {task.operation: task for task in registry.tasks(project="recipe_app")}
    assert set(by_op) == {"test", "build"}
    assert all(task.available for task in by_op.values())
    assert all(registry.validate_task(task) == [] for task in by_op.values())
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "recipe_lang")
    assert entry["source"] == "custom"
    assert entry["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value
    assert entry["verification"] == {"recipe_lang": VerificationStatus.IMPLEMENTED_UNVERIFIED.value}

    test_result = _run_task(app, by_op["test"])
    assert test_result.returncode == 0, test_result.stdout + test_result.stderr
    assert "recipe test ok" in test_result.stdout
    build_result = _run_task(app, by_op["build"])
    assert build_result.returncode == 0, build_result.stdout + build_result.stderr
    assert (app / "dist" / "out.txt").read_text(encoding="utf-8") == "built"
    after = next(item for item in registry.catalog()["adapters"] if item["id"] == "recipe_lang")
    assert after["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value
    assert after["verification"] == {"recipe_lang": VerificationStatus.IMPLEMENTED_UNVERIFIED.value}


def test_bash_and_php_syntax_checks_run(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    shell = workspace / "shell_app"
    (shell / "scripts").mkdir(parents=True)
    (shell / "scripts" / "hello.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho hi\n", encoding="utf-8")
    php = workspace / "php_app"
    php.mkdir()
    (php / "index.php").write_text('<?php echo "ok";\n', encoding="utf-8")

    registry = AdapterRegistry(workspace)
    shell_task = next(task for task in registry.tasks(project="shell_app") if task.operation == "lint")
    assert shell_task.argv == ("bash", "-n", "scripts/hello.sh")
    if shutil.which("bash"):
        result = _run_task(shell, shell_task)
        assert result.returncode == 0, result.stderr
    else:
        assert shell_task.available is False

    php_task = next(task for task in registry.tasks(project="php_app") if task.operation == "lint")
    assert php_task.argv == ("php", "-l", "index.php")
    if shutil.which("php"):
        result = _run_task(php, php_task)
        assert result.returncode == 0, result.stderr
    else:
        assert php_task.available is False

    entries = {item["id"]: item for item in registry.catalog()["adapters"]}
    if shutil.which("bash"):
        assert entries["bash"]["verification"]["bash"] == "verified"
    if shutil.which("php"):
        assert entries["php"]["verification"]["php"] == "verified"


def test_catalog_coverage_and_honest_missing_or_unverified_statuses(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    go_app = workspace / "go_app"
    go_app.mkdir(parents=True)
    (go_app / "go.mod").write_text("module example.com/app\n\ngo 1.22\n", encoding="utf-8")
    jvm_app = workspace / "jvm_app"
    jvm_app.mkdir()
    (jvm_app / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    dotnet_app = workspace / "dotnet_app"
    dotnet_app.mkdir()
    (dotnet_app / "app.csproj").write_text("<Project></Project>\n", encoding="utf-8")
    ps_app = workspace / "ps_app"
    ps_app.mkdir()
    (ps_app / "build.ps1").write_text("Write-Host 'ok'\n", encoding="utf-8")
    xcode_app = workspace / "xcode_app"
    (xcode_app / "Thing.xcodeproj").mkdir(parents=True)

    registry = AdapterRegistry(workspace)
    report = registry.catalog()
    entries = {item["id"]: item for item in report["adapters"]}
    all_ecosystems = {eco for entry in report["adapters"] for eco in entry["ecosystems"]}
    assert {
        "python",
        "javascript",
        "typescript",
        "react",
        "vue",
        "svelte",
        "npm",
        "pnpm",
        "yarn",
        "bun",
        "rust",
        "go",
        "c",
        "cpp",
        "assembly",
        "cmake",
        "make",
        "java",
        "kotlin",
        "scala",
        "groovy",
        "csharp",
        "fsharp",
        "vbnet",
        "dart",
        "flutter",
        "android",
        "swift",
        "tauri",
        "electron",
        "ruby",
        "php",
        "lua",
        "elixir",
        "erlang",
        "haskell",
        "ocaml",
        "julia",
        "r",
        "sql",
        "bash",
        "powershell",
        "zig",
        "perl",
        "fortran",
        "cobol",
        "lisp",
    } <= all_ecosystems
    assert report["status_summary"][VerificationStatus.VERIFIED.value] >= 1
    assert report["status_summary"][VerificationStatus.IMPLEMENTED_UNVERIFIED.value] >= 1
    assert report["status_summary"][VerificationStatus.MISSING_TOOLCHAIN.value] >= 1
    assert report["status_summary"][VerificationStatus.NOT_IMPLEMENTED.value] >= 1

    assert entries["xcode"]["status"] == VerificationStatus.NOT_IMPLEMENTED.value
    for adapter_id in ("go", "jvm", "dotnet", "lua", "ruby", "haskell", "powershell", "swift"):
        assert entries[adapter_id]["status"] != VerificationStatus.VERIFIED.value
    if not shutil.which("go"):
        assert entries["go"]["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
        go_tasks = registry.tasks(project="go_app")
        assert go_tasks and all(not task.available for task in go_tasks)
        assert all("toolchain missing" in (task.unavailable_reason or "") for task in go_tasks)
    if not shutil.which("dotnet"):
        assert entries["dotnet"]["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
    if not shutil.which("pwsh"):
        assert entries["powershell"]["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
    if shutil.which("perl"):
        assert entries["perl"]["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value
    assert entries["sql"]["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value
    assert entries["static-web"]["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value
    assert entries["node"]["package_managers"] == ["npm", "pnpm", "yarn", "bun"]
    assert entries["node"]["toolchains"]
    assert entries["python"]["operations"] == [
        "lint",
        "format_check",
        "type_check",
        "test",
        "build",
        "package",
    ]

    jvm_tasks = registry.tasks(project="jvm_app")
    assert {task.operation for task in jvm_tasks} >= {"test", "build", "package"}
    assert all(not task.available for task in jvm_tasks) == (not (shutil.which("java") and shutil.which("javac")))


def test_monorepo_nested_projects_and_task_filtering(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "package.json").write_text(
        json.dumps({"name": "mono", "private": True, "workspaces": ["packages/*"], "scripts": {"build": "node build.mjs"}}),
        encoding="utf-8",
    )
    pkg_a = workspace / "packages" / "a"
    pkg_a.mkdir(parents=True)
    (pkg_a / "package.json").write_text(
        json.dumps({"name": "pkg-a", "scripts": {"test": "node --test", "build": "node build.mjs"}}),
        encoding="utf-8",
    )
    pkg_b = workspace / "packages" / "b"
    (pkg_b / "tests").mkdir(parents=True)
    (pkg_b / "pyproject.toml").write_text('[project]\nname = "pkg-b"\nversion = "0.1.0"\n', encoding="utf-8")
    (pkg_b / "tests" / "test_b.py").write_text("def test_b():\n    assert True\n", encoding="utf-8")

    registry = AdapterRegistry(workspace)
    projects = {project.path: project for project in registry.detect_projects()}
    assert {"." , "packages/a", "packages/b"} <= set(projects)
    assert projects["."].nested is False
    assert projects["packages/a"].nested is True
    assert projects["packages/b"].nested is True
    assert "node" in projects["packages/a"].adapters
    assert "python" in projects["packages/b"].adapters

    only_a = registry.tasks(project="packages/a", operation="test")
    assert only_a and all(task.project == "packages/a" for task in only_a)
    assert only_a[0].operation == "test"
    all_tests = registry.tasks(operation="test")
    assert {task.project for task in all_tests} == {"packages/a", "packages/b"}
    assert all(task.operation == Operation.TEST.value for task in all_tests)
    builds = registry.tasks(operation="build")
    assert {"." , "packages/a"} <= {task.project for task in builds}
    assert all(task.operation == "build" for task in builds)
    with pytest.raises(ValueError):
        registry.tasks(project="../outside")
    with pytest.raises(ValueError):
        registry.tasks(operation="not-an-operation")


def test_validate_task_rejects_bad_plans(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = workspace / "app"
    (app / "tests").mkdir(parents=True)
    (app / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0.1.0"\n', encoding="utf-8")
    (app / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    registry = AdapterRegistry(workspace)
    valid = registry.tasks(project="app", operation="test")[0]
    assert registry.validate_task(valid) == []

    assert any("argv" in error for error in registry.validate_task(dataclasses.replace(valid, argv=())))
    assert any(
        "escapes" in error or "not exist" in error
        for error in registry.validate_task(dataclasses.replace(valid, project="../escape"))
    )
    assert any(
        "escapes" in error or "does not exist" in error
        for error in registry.validate_task(dataclasses.replace(valid, cwd="../escape"))
    )
    assert any(
        "artifact" in error
        for error in registry.validate_task(dataclasses.replace(valid, artifacts=("../secret",)))
    )
    shell_task = dataclasses.replace(valid, argv=("bash", "-c", "rm -rf /"))
    assert any("unrestricted shell" in error for error in registry.validate_task(shell_task))
    bad_op = dataclasses.replace(valid, operation="shell")
    assert any("unknown operation" in error for error in registry.validate_task(bad_op))
    unavailable = dataclasses.replace(valid, available=False, unavailable_reason="toolchain missing: x")
    assert any("toolchain missing" in error for error in registry.validate_task(unavailable))


def test_declarative_custom_recipe_loads_without_new_mcp_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    project = workspace / "zapp"
    project.mkdir(parents=True)
    (project / "zlang.json").write_text("{}", encoding="utf-8")
    recipes = tmp_path / "recipes.json"
    recipes.write_text(
        json.dumps(
            {
                "adapters": [
                    {
                        "id": "zlang",
                        "name": "Z Language",
                        "ecosystems": ["zlang"],
                        "markers": ["zlang.json", "*.zl"],
                        "toolchains": [
                            {"name": "python", "commands": ["{python}"], "required": True}
                        ],
                        "operations": {
                            "test": {
                                "argv": ["{python}", "-c", "print('zlang ok')"],
                                "label": "zlang test",
                                "trusted": True,
                                "artifacts": ["out/*.z"],
                            }
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_ADAPTERS_FILE", str(recipes))
    registry = AdapterRegistry(workspace)
    projects = {item.path: item for item in registry.detect_projects()}
    assert "zapp" in projects
    assert "zlang" in projects["zapp"].adapters
    report = registry.catalog()
    assert report["custom_adapters"] == ["zlang"]
    entry = next(item for item in report["adapters"] if item["id"] == "zlang")
    assert entry["source"] == "custom"
    assert entry["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value
    assert entry["verification"] == {"zlang": "implemented_unverified"}
    listed = registry.tasks(project="zapp", operation="test")
    assert len(listed) == 1
    task = listed[0]
    assert task.available is True
    assert task.argv[:2] == (sys.executable, "-c")
    assert registry.validate_task(task) == []
    result = _run_task(project, task)
    assert result.returncode == 0, result.stderr
    assert "zlang ok" in result.stdout

    # Invalid recipe file and duplicate IDs are refused clearly.
    bad = tmp_path / "bad_recipes.json"
    bad.write_text("not json", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_ADAPTERS_FILE", str(bad))
    with pytest.raises(ValueError):
        AdapterRegistry(workspace)
    duplicate = tmp_path / "dupe_recipes.json"
    duplicate.write_text(
        json.dumps(
            [
                {
                    "id": "python",
                    "name": "Duplicate",
                    "markers": ["*.py"],
                    "operations": {},
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_ADAPTERS_FILE", str(duplicate))
    with pytest.raises(ValueError):
        AdapterRegistry(workspace)


def test_sql_adapter_runs_files_against_disposable_database(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = workspace / "db_app"
    app.mkdir(parents=True)
    (app / "schema.sql").write_text("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT);\n", encoding="utf-8")
    (app / "seed.sql").write_text("INSERT INTO items(name) VALUES ('one'), ('two');\n", encoding="utf-8")
    registry = AdapterRegistry(workspace)
    listed = registry.tasks(project="db_app", operation="test")
    assert len(listed) == 1
    task = listed[0]
    assert task.available is True
    result = _run_task(app, task)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "executed 2 SQL file(s)" in result.stdout
    entries = {item["id"]: item for item in registry.catalog()["adapters"]}
    assert entries["sql"]["status"] == VerificationStatus.IMPLEMENTED_UNVERIFIED.value


def test_module_level_convenience_helpers(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    site = workspace / "site"
    site.mkdir(parents=True)
    (site / "index.html").write_text("<!doctype html><title>site</title>", encoding="utf-8")
    projects = detect_projects(workspace)
    assert any("static-web" in project.adapters for project in projects)
    assert tasks(workspace, project="site", operation="preview") == []
    report = catalog(workspace)
    assert report["workspace_root"] == str(workspace.resolve())
    assert any(item["id"] == "static-web" for item in report["adapters"])


def test_go_with_broken_version_probe_is_not_reported_as_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _ = _copy_fixture(tmp_path, "go_app")
    bin_only = tmp_path / "bin"
    bin_only.mkdir()
    fake_go = bin_only / "go"
    fake_go.write_text("#!/bin/sh\nprintf '%s\\n' 'Not a working Go toolchain' >&2\nexit 1\n")
    fake_go.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_only))
    registry = AdapterRegistry(workspace)
    entry = next(item for item in registry.catalog()["adapters"] if item["id"] == "go")
    assert entry["status"] == VerificationStatus.MISSING_TOOLCHAIN.value
    assert not registry.tasks("go_app", "build")[0].available
