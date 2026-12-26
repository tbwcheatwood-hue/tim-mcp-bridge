"""Built-in language and framework adapters.

Implementations cover the high-priority ecosystems with manifest-driven task
discovery, plus declarative recipes for the broader ecosystem matrix. Probing
only runs toolchain version commands; project code is never executed here.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path
from typing import Any

from ..contracts import (
    BuildTask,
    ToolchainStatus,
    VerificationStatus,
)
from .base import (
    BaseAdapter,
    SKIP_DIRS,
    load_json,
    load_toml,
    make_task,
    module_probe,
    probe_toolchain,
    project_python,
    project_rel_path,
    which,
)
from .declarative import DeclarativeAdapter

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _missing_reason(toolchains: list[ToolchainStatus], names: tuple[str, ...] | None = None) -> str | None:
    wanted = [item.name for item in toolchains if item.required and not item.installed]
    if names is not None:
        installed_by_name = {item.name: item.installed for item in toolchains}
        wanted = [name for name in names if not installed_by_name.get(name, False)]
    return ("toolchain missing: " + ", ".join(wanted)) if wanted else None


def _workspace_root_for(adapter: BaseAdapter, project_dir: Path) -> Path:
    configured = getattr(adapter, "workspace_root", None)
    return Path(configured) if configured is not None else project_dir.parent


class PythonAdapter(BaseAdapter):
    id = "python"
    name = "Python"
    ecosystems = ("python", "pytest")
    operations = ("lint", "format_check", "type_check", "test", "build", "package")
    markers = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "pytest.ini", "tox.ini")
    verified_ecosystems = ("python", "pytest")

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        markers = [marker for marker in self.markers if (project_dir / marker).exists()]
        if (project_dir / "tests").is_dir() and any(project_dir.glob("*.py")):
            markers.append("tests")
        return markers

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def _python(self, project_dir: Path) -> str:
        return project_python(_workspace_root_for(self, project_dir), project_dir)

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        python = self._python(project_dir)
        return [
            probe_toolchain(python, name="python", version_args=("--version",), required=True, cwd=project_dir),
            module_probe(python, "pytest", name="pytest", required=False),
            module_probe(python, "ruff", name="ruff", required=False),
            module_probe(python, "mypy", name="mypy", required=False),
            module_probe(python, "build", name="build", required=False),
            probe_toolchain("pyright", name="pyright", required=False, cwd=project_dir),
        ]

    def _package_main(self, project_dir: Path) -> tuple[str, str] | None:
        candidates: list[tuple[Path, str]] = []
        for file in sorted(project_dir.glob("*/__main__.py")):
            candidates.append((file.parent.relative_to(project_dir), file.parent.name))
        for file in sorted(project_dir.glob("src/*/__main__.py")):
            candidates.append((file.parent.relative_to(project_dir), file.parent.name))
        if (project_dir / "__main__.py").is_file():
            candidates.append((Path("."), project_dir.name))
        for rel, name in candidates:
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._") or "app"
            return (rel.as_posix(), safe_name)
        return None

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        python = self._python(project_dir)
        toolchains = self.probe(project_dir)
        by_name = {item.name: item for item in toolchains}
        python_installed = by_name["python"].installed
        base_unavailable = None if python_installed else "toolchain missing: python"
        pyproject = load_toml(project_dir / "pyproject.toml")
        project_name = str((pyproject.get("project") or {}).get("name") or project_dir.name)
        has_tests = any((project_dir / name).exists() for name in ("tests", "test")) or bool(
            (project_dir / "pytest.ini").is_file()
        ) or "pytest" in (pyproject.get("tool") or {})
        tasks: list[BuildTask] = []
        if has_tests:
            pytest_ok = bool(by_name["pytest"].installed and python_installed)
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="test",
                    label="Run pytest",
                    argv=(python, "-m", "pytest", "-q"),
                    source="pyproject.toml" if (project_dir / "pyproject.toml").is_file() else "project",
                    trusted=True,
                    available=pytest_ok,
                    unavailable_reason=base_unavailable if base_unavailable else (None if pytest_ok else "pytest not installed"),
                )
            )
        ruff_ok = bool(by_name["ruff"].installed and python_installed)
        for op_name, label, args in (
            ("lint", "Ruff lint", ("check", ".")),
            ("format_check", "Ruff format check", ("format", "--check", ".")),
        ):
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation=op_name,
                    label=label,
                    argv=(python, "-m", "ruff", *args),
                    source="pyproject.toml",
                    trusted=True,
                    available=ruff_ok,
                    unavailable_reason=base_unavailable if base_unavailable else (None if ruff_ok else "ruff not installed"),
                )
            )
        mypy_ok = bool(by_name["mypy"].installed and python_installed)
        pyright_ok = bool(by_name.get("pyright") and by_name["pyright"].installed and python_installed)
        if pyright_ok:
            type_argv: tuple[str, ...] = (by_name["pyright"].path or "pyright", ".")
            type_reason = None
        else:
            type_argv = (python, "-m", "mypy", ".")
            type_reason = (
                base_unavailable
                if base_unavailable
                else (None if mypy_ok else "mypy/pyright not installed")
            )
        tasks.append(
            make_task(
                adapter_id=self.id,
                project=project,
                project_dir=project_dir,
                operation="type_check",
                label="Type check",
                argv=type_argv,
                source="pyproject.toml",
                trusted=True,
                available=bool(python_installed and (mypy_ok or pyright_ok)),
                unavailable_reason=type_reason,
            )
        )
        package_main = self._package_main(project_dir)
        build_ok = bool(python_installed)
        if package_main:
            pkg_rel, pkg_name = package_main
            zip_argv = (
                python,
                "-m",
                "zipapp",
                pkg_rel,
                "-o",
                f"dist/{pkg_name}.pyz",
                "-p",
                "/usr/bin/env python3",
            )
            zip_setup = (python, "-c", "import os; os.makedirs('dist', exist_ok=True)")
            artifacts = (f"dist/{pkg_name}.pyz",)
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="build",
                    label=f"Build Python zipapp {pkg_name}.pyz",
                    argv=zip_argv,
                    setup_argv=zip_setup,
                    source="python-package",
                    trusted=True,
                    available=build_ok,
                    unavailable_reason=base_unavailable,
                    artifacts=artifacts,
                )
            )
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="package",
                    label=f"Package Python zipapp {pkg_name}.pyz",
                    argv=zip_argv,
                    setup_argv=zip_setup,
                    source="python-package",
                    trusted=True,
                    available=build_ok,
                    unavailable_reason=base_unavailable,
                    artifacts=artifacts,
                )
            )
        else:
            build_ok = bool(by_name.get("build") and by_name["build"].installed and python_installed)
            if build_ok:
                argv = (python, "-m", "build")
                artifacts = ("dist/*",)
                reason = base_unavailable
            else:
                argv = (python, "-m", "compileall", "-q", ".")
                artifacts = ()
                reason = base_unavailable
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="build",
                    label="Build Python project",
                    argv=argv,
                    source="pyproject.toml",
                    trusted=True,
                    available=bool(python_installed),
                    unavailable_reason=reason,
                    artifacts=artifacts,
                )
            )
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="package",
                    label="Package Python distribution",
                    argv=(python, "-m", "build"),
                    source="pyproject.toml",
                    trusted=True,
                    available=bool(by_name.get("build") and by_name["build"].installed and python_installed),
                    unavailable_reason=base_unavailable or "build module not installed",
                    artifacts=("dist/*",),
                )
            )
        return tasks


class NodeAdapter(BaseAdapter):
    id = "node"
    name = "JavaScript/TypeScript (Node)"
    ecosystems = (
        "javascript",
        "typescript",
        "react",
        "vue",
        "svelte",
        "electron",
        "npm",
        "pnpm",
        "yarn",
        "bun",
    )
    operations = ("lint", "format_check", "type_check", "test", "build", "package", "preview")
    markers = ("package.json",)
    verified_ecosystems = ("javascript", "npm")

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        markers = ["package.json"] if (project_dir / "package.json").exists() else []
        if (project_dir / "tsconfig.json").exists():
            markers.append("tsconfig.json")
        if (project_dir / "index.html").exists():
            markers.append("index.html")
        return markers

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return (project_dir / "package.json").is_file()

    def package_manager(self, project_dir: Path) -> str:
        if (project_dir / "pnpm-lock.yaml").is_file():
            return "pnpm"
        if (project_dir / "yarn.lock").is_file():
            return "yarn"
        if (project_dir / "bun.lock").is_file() or (project_dir / "bun.lockb").is_file():
            return "bun"
        return "npm"

    def project_ecosystems(self, project_dir: Path) -> tuple[str, ...]:
        manifest = load_json(project_dir / "package.json")
        deps: dict[str, Any] = {}
        for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            value = manifest.get(key)
            if isinstance(value, dict):
                deps.update(value)
        ecosystems = ["javascript", self.package_manager(project_dir)]
        if (project_dir / "tsconfig.json").is_file() or "typescript" in deps:
            ecosystems.append("typescript")
        for name, marker in (("react", "react"), ("vue", "vue"), ("svelte", "svelte")):
            if any(dep == marker or dep.startswith(f"{marker}-") or dep.startswith(f"@{marker}/") for dep in deps):
                ecosystems.append(name)
        if "electron" in deps:
            ecosystems.append("electron")
        if (project_dir / "src-tauri").is_dir() or (project_dir / "tauri.conf.json").exists():
            ecosystems.append("tauri")
        seen: list[str] = []
        for item in ecosystems:
            if item not in seen:
                seen.append(item)
        return tuple(seen)

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        manager = self.package_manager(project_dir)
        local_tsc = project_dir / "node_modules" / ".bin" / ("tsc.cmd" if sys.platform == "win32" else "tsc")
        tsc = probe_toolchain(str(local_tsc), name="tsc", required=False, cwd=project_dir) if local_tsc.is_file() else probe_toolchain("tsc", name="tsc", required=False, cwd=project_dir)
        return [
            probe_toolchain("node", name="node", version_args=("--version",), required=True, cwd=project_dir),
            probe_toolchain(manager, name=manager, version_args=("--version",), required=True, cwd=project_dir),
            tsc,
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        manifest = load_json(project_dir / "package.json")
        raw_scripts = manifest.get("scripts") if isinstance(manifest.get("scripts"), dict) else {}
        manager = self.package_manager(project_dir)
        toolchains = self.probe(project_dir)
        installed = {item.name: item.installed for item in toolchains}
        manager_ok = bool(installed.get("node") and installed.get(manager))
        reason = None if manager_ok else "toolchain missing: " + ", ".join(
            name for name in ("node", manager) if not installed.get(name)
        )

        def script_argv(script: str) -> tuple[str, ...]:
            if manager == "npm":
                return ("npm", "run", "--silent", script)
            return (manager, "run", script)

        mapping: dict[str, tuple[str, ...]] = {
            "lint": ("lint",),
            "format_check": ("format:check", "format-check", "fmt:check", "fmt-check"),
            "type_check": ("typecheck", "type-check", "tsc"),
            "test": ("test",),
            "build": ("build",),
            "package": ("pack", "package"),
            "preview": ("preview", "dev", "serve"),
        }
        tasks: list[BuildTask] = []
        script_names = [str(name) for name in raw_scripts if isinstance(raw_scripts.get(name), str)]
        for operation, candidates in mapping.items():
            matched: list[str] = []
            for preferred in candidates:
                ordered = [preferred] + sorted(
                    name
                    for name in script_names
                    if name != preferred
                    and (
                        name.startswith(preferred + ":")
                        or name.startswith(preferred + "-")
                    )
                )
                for name in ordered:
                    if name in script_names and name not in matched:
                        matched.append(name)
            if not matched:
                continue
            for chosen in matched:
                body = str(raw_scripts[chosen])
                downloads = bool(re.search(r"\b(install|ci|fetch|download|pub\s+get)\b", body, re.I))
                artifacts = (
                    ("dist/**/*", "dist/*", "build/**/*", "build/*")
                    if operation in {"build", "package"}
                    else ()
                )
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"{manager} run {chosen}",
                        argv=script_argv(chosen),
                        task_suffix=f"{operation}-{chosen}",
                        source=f"package.json#scripts.{chosen}",
                        trusted=False,
                        downloads=downloads,
                        timeout_seconds=180,
                        artifacts=artifacts,
                        available=manager_ok,
                        unavailable_reason=reason,
                        variant=chosen,
                        target=project,
                    )
                )
        if not any(task.operation == "type_check" for task in tasks) and (project_dir / "tsconfig.json").is_file():
            tsc_status = next((item for item in toolchains if item.name == "tsc"), None)
            tsc_ok = bool(tsc_status and tsc_status.installed and manager_ok)
            tsc_cmd = tsc_status.path if tsc_status and tsc_status.path else "tsc"
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="type_check",
                    label="TypeScript type check (tsc --noEmit)",
                    argv=(tsc_cmd, "--noEmit"),
                    source="tsconfig.json",
                    trusted=True,
                    available=tsc_ok,
                    unavailable_reason=reason or (None if tsc_ok else "typescript/tsc not installed"),
                )
            )
        return tasks

    def catalog_entry(self, workspace_root: Path, project_dir: Path, projects_detected: list[str]) -> dict[str, Any]:
        entry = super().catalog_entry(workspace_root, project_dir, projects_detected)
        entry["package_managers"] = ["npm", "pnpm", "yarn", "bun"]
        return entry


class StaticAdapter(BaseAdapter):
    id = "static-web"
    name = "Static HTML/CSS site"
    ecosystems = ("html", "css", "static-web")
    operations = ("preview",)
    markers = ("index.html",)
    verified_ecosystems = ()

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        markers: list[str] = []
        for name in ("index.html", "styles.css", "style.css"):
            if (project_dir / name).exists():
                markers.append(name)
        return markers

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return (project_dir / "index.html").is_file()

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return []

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        return []


class CargoAdapter(BaseAdapter):
    id = "rust"
    name = "Rust (Cargo)"
    ecosystems = ("rust",)
    operations = ("lint", "format_check", "type_check", "test", "build", "package")
    markers = ("Cargo.toml",)
    verified_ecosystems = ("rust",)

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        markers = ["Cargo.toml"] if (project_dir / "Cargo.toml").is_file() else []
        if (project_dir / "Cargo.lock").is_file():
            markers.append("Cargo.lock")
        return markers

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return (project_dir / "Cargo.toml").is_file()

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [
            probe_toolchain("cargo", name="cargo", version_args=("--version",), required=True, cwd=project_dir),
            probe_toolchain("rustc", name="rustc", version_args=("--version",), required=True, cwd=project_dir),
            probe_toolchain("cargo", name="cargo-clippy", version_args=("clippy", "--version"), required=False, cwd=project_dir, require_success=True),
            probe_toolchain("cargo", name="rustfmt", version_args=("fmt", "--version"), required=False, cwd=project_dir, require_success=True),
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        manifest = load_toml(project_dir / "Cargo.toml")
        package = manifest.get("package") if isinstance(manifest.get("package"), dict) else {}
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(package.get("name") or project_dir.name))
        bins = []
        raw_bins = manifest.get("bin")
        if isinstance(raw_bins, list):
            for entry in raw_bins:
                if isinstance(entry, dict) and entry.get("name"):
                    bins.append(str(entry["name"]))
        if not bins and (project_dir / "src" / "main.rs").is_file():
            bins.append(name)
        artifacts = (f"target/debug/{bins[0]}",) if bins else ("target/debug/*",)
        deps: dict[str, Any] = {}
        for key in ("dependencies", "dev-dependencies", "build-dependencies"):
            value = manifest.get(key)
            if isinstance(value, dict):
                deps.update(value)
        downloads = bool(deps) and not (project_dir / "Cargo.lock").is_file()
        toolchains = self.probe(project_dir)
        by_name = {item.name: item for item in toolchains}
        core_ok = bool(by_name["cargo"].installed and by_name["rustc"].installed)
        base_reason = None if core_ok else "toolchain missing: " + ", ".join(
            item.name for item in toolchains if item.required and not item.installed
        )
        tasks: list[BuildTask] = []
        for operation, argv_template, need, extra in (
            ("lint", ("cargo", "clippy", "--", "-D", "warnings"), "cargo-clippy", {}),
            ("format_check", ("cargo", "fmt", "--", "--check"), "rustfmt", {}),
            ("type_check", ("cargo", "check", "--quiet"), "cargo", {}),
            ("test", ("cargo", "test", "--quiet"), "cargo", {}),
            ("build", ("cargo", "build"), "cargo", {"artifacts": artifacts}),
            ("package", ("cargo", "package", "--offline", "--allow-dirty", "--no-verify"), "cargo", {"artifacts": ("target/package/*.crate",)}),
        ):
            available = bool(core_ok and by_name.get(need) and by_name[need].installed)
            reason = base_reason or (None if available else f"{need} not installed")
            variants: list[tuple[str, tuple[str, ...], dict[str, Any]]] = [
                ("default", argv_template, dict(extra))
            ]
            if operation == "build":
                variants = [
                    (
                        "debug",
                        argv_template,
                        {"artifacts": artifacts, "target": "debug"},
                    ),
                    (
                        "release",
                        ("cargo", "build", "--release"),
                        {
                            "artifacts": (
                                (f"target/release/{bins[0]}",)
                                if bins
                                else ("target/release/*",)
                            ),
                            "target": "release",
                        },
                    ),
                ]
            for variant_name, variant_argv, variant_extra in variants:
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"Cargo {operation.replace('_', ' ')}"
                        + (f" ({variant_name})" if variant_name != "default" else ""),
                        argv=variant_argv,
                        source="Cargo.toml",
                        trusted=not (project_dir / "build.rs").is_file(),
                        downloads=downloads and operation in {"type_check", "test", "build", "package"},
                        available=available,
                        unavailable_reason=reason,
                        variant=variant_name,
                        **variant_extra,
                    )
                )
        return tasks


class GoAdapter(BaseAdapter):
    id = "go"
    name = "Go modules"
    ecosystems = ("go",)
    operations = ("lint", "format_check", "test", "build", "package")
    markers = ("go.mod",)
    verified_ecosystems = ()

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        return ["go.mod"] if (project_dir / "go.mod").is_file() else []

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return (project_dir / "go.mod").is_file()

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [
            probe_toolchain("go", name="go", version_args=("version",), required=True, cwd=project_dir, require_success=True),
            probe_toolchain("gofmt", name="gofmt", version_args=("-h",), required=False, cwd=project_dir),
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        toolchains = self.probe(project_dir)
        by_name = {item.name: item for item in toolchains}
        ok = bool(by_name["go"].installed)
        reason = None if ok else "toolchain missing: go"
        tasks: list[BuildTask] = []
        specs = (
            ("lint", ("go", "vet", "./..."), None),
            ("format_check", ("gofmt", "-l", "."), "gofmt"),
            ("test", ("go", "test", "./..."), None),
            ("build", ("go", "build", "./..."), None),
            ("package", ("go", "build", "-o", "dist/app", "./..."), None),
        )
        for operation, argv, extra_tool in specs:
            available = ok and (extra_tool is None or bool(by_name.get(extra_tool) and by_name[extra_tool].installed))
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation=operation,
                    label=f"Go {operation.replace('_', ' ')}",
                    argv=argv,
                    source="go.mod",
                    trusted=True,
                    artifacts=("dist/*",) if operation == "package" else (),
                    available=available,
                    unavailable_reason=reason or (None if available else f"{extra_tool} not installed"),
                )
            )
        return tasks


class CppAdapter(BaseAdapter):
    id = "cpp"
    name = "C/C++ (CMake/Make/Meson)"
    ecosystems = ("c", "cpp", "cmake", "make", "meson")
    operations = ("lint", "format_check", "test", "build", "package")
    markers = ("CMakeLists.txt", "Makefile", "meson.build")
    verified_ecosystems = ("c", "cpp", "cmake", "make")

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        return [name for name in ("CMakeLists.txt", "Makefile", "meson.build") if (project_dir / name).is_file()]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        markers = self.markers_present(project_dir.parent, project_dir)
        require_cmake = "CMakeLists.txt" in markers or not markers
        require_make = "Makefile" in markers or not markers
        require_meson = "meson.build" in markers
        return [
            probe_toolchain("gcc", name="gcc", version_args=("--version",), required=True, cwd=project_dir),
            probe_toolchain("cmake", name="cmake", version_args=("--version",), required=require_cmake, cwd=project_dir),
            probe_toolchain("make", name="make", version_args=("--version",), required=require_make, cwd=project_dir),
            probe_toolchain("meson", name="meson", version_args=("--version",), required=require_meson, cwd=project_dir),
            probe_toolchain("ninja", name="ninja", version_args=("--version",), required=False, cwd=project_dir),
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        toolchains = self.probe(project_dir)
        by_name = {item.name: item for item in toolchains}
        installed = {name: bool(item.installed) for name, item in by_name.items()}
        base_reason = None if installed.get("gcc") else "toolchain missing: gcc"
        tasks: list[BuildTask] = []
        if (project_dir / "CMakeLists.txt").is_file():
            cmake_ok = installed.get("gcc") and installed.get("cmake")
            reason = base_reason if not installed.get("gcc") else (None if installed.get("cmake") else "toolchain missing: cmake")
            text = (project_dir / "CMakeLists.txt").read_text(encoding="utf-8", errors="replace")
            has_tests = "enable_testing(" in text.lower() or "add_test(" in text.lower()
            targets = re.findall(
                r"add_executable\s*\(\s*([A-Za-z0-9_.-]+)", text, re.IGNORECASE
            )
            cmake_artifacts = tuple(f"build/{target}" for target in targets) or ("build/*",)
            specs: list[tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = [
                ("build", ("cmake", "-S", ".", "-B", "build"), ("cmake", "--build", "build"), cmake_artifacts),
            ]
            if has_tests:
                specs.append(
                    (
                        "test",
                        ("cmake", "-S", ".", "-B", "build"),
                        ("cmake", "--build", "build", "--target", "test"),
                        (),
                    )
                )
            for operation, setup_argv, argv, artifacts in specs:
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"CMake {operation}",
                        argv=argv,
                        setup_argv=setup_argv,
                        task_suffix=f"cmake-{operation}",
                        source="CMakeLists.txt",
                        trusted=True,
                        available=bool(cmake_ok),
                        unavailable_reason=reason,
                        artifacts=artifacts,
                    )
                )
        if (project_dir / "Makefile").is_file():
            make_ok = bool(installed.get("gcc") and installed.get("make"))
            reason = base_reason if not installed.get("gcc") else (None if installed.get("make") else "toolchain missing: make")
            text = (project_dir / "Makefile").read_text(encoding="utf-8", errors="replace")
            targets = set(re.findall(r"^([A-Za-z0-9][A-Za-z0-9_.-]*):(?!=)", text, re.M))
            mapping = {
                "lint": ("lint", "fmt-check", "format-check"),
                "format_check": ("format-check", "fmt-check", "format"),
                "test": ("test", "tests", "check"),
                "build": ("build", "all"),
                "package": ("package", "dist", "release"),
            }
            for operation, candidates in mapping.items():
                chosen = next((name for name in candidates if name in targets), None)
                if chosen is None:
                    continue
                artifacts = ("bin/*", "build/*", "dist/*") if operation in {"build", "package"} else ()
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"make {chosen}",
                        argv=("make", chosen),
                        task_suffix=f"make-{chosen}",
                        source=f"Makefile#{chosen}",
                        trusted=False,
                        requires_approval=True,
                        available=make_ok,
                        unavailable_reason=reason,
                        artifacts=artifacts,
                    )
                )
        if (project_dir / "meson.build").is_file():
            meson_ok = bool(installed.get("gcc") and installed.get("meson") and installed.get("ninja"))
            reason = None if meson_ok else "toolchain missing: " + ", ".join(
                name for name in ("gcc", "meson", "ninja") if not installed.get(name)
            )
            for operation, argv, artifacts in (
                ("build", ("meson", "compile", "-C", "build"), ("build/*",)),
                ("test", ("meson", "test", "-C", "build"), ()),
                ("package", ("meson", "install", "-C", "build", "--destdir", "dist"), ("dist/**/*",)),
            ):
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"Meson {operation}",
                        argv=argv,
                        setup_argv=("meson", "setup", "build"),
                        task_suffix=f"meson-{operation}",
                        source="meson.build",
                        trusted=True,
                        available=meson_ok,
                        unavailable_reason=reason,
                        artifacts=artifacts,
                    )
                )
        return tasks


class JvmAdapter(BaseAdapter):
    id = "jvm"
    name = "JVM (Maven/Gradle/sbt)"
    ecosystems = ("java", "kotlin", "scala", "groovy", "maven", "gradle", "sbt")
    operations = ("lint", "format_check", "type_check", "test", "build", "package")
    markers = ("pom.xml", "build.gradle", "build.gradle.kts", "build.sbt", "settings.gradle", "settings.gradle.kts")
    verified_ecosystems = ()

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        return [name for name in self.markers if (project_dir / name).is_file()]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [
            probe_toolchain("java", name="java", version_args=("-version",), required=True, cwd=project_dir),
            probe_toolchain("javac", name="javac", version_args=("-version",), required=True, cwd=project_dir),
            probe_toolchain("mvn", name="mvn", version_args=("--version",), required=False, cwd=project_dir),
            probe_toolchain("gradle", name="gradle", version_args=("--version",), required=False, cwd=project_dir),
            probe_toolchain("sbt", name="sbt", version_args=("--version",), required=False, cwd=project_dir),
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        toolchains = self.probe(project_dir)
        installed = {item.name: item for item in toolchains}
        base_missing = [name for name in ("java", "javac") if not installed.get(name) or not installed[name].installed]
        tasks: list[BuildTask] = []
        if (project_dir / "pom.xml").is_file():
            ok = not base_missing and bool(installed.get("mvn") and installed["mvn"].installed)
            reason = None if ok else "toolchain missing: " + ", ".join(base_missing + ([] if installed.get("mvn") and installed["mvn"].installed else ["mvn"]))
            for operation, argv, artifacts in (
                ("test", ("mvn", "-q", "test"), ()),
                ("build", ("mvn", "-q", "package", "-DskipTests"), ("target/*.jar",)),
                ("package", ("mvn", "-q", "package", "-DskipTests"), ("target/*.jar",)),
            ):
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"Maven {operation}",
                        argv=argv,
                        task_suffix=f"maven-{operation}",
                        source="pom.xml",
                        trusted=True,
                        downloads=True,
                        available=ok,
                        unavailable_reason=reason,
                        artifacts=artifacts,
                    )
                )
        gradle_marker = any((project_dir / name).is_file() for name in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"))
        if gradle_marker:
            wrapper = project_dir / ("gradlew.bat" if sys.platform == "win32" else "gradlew")
            gradle_cmd = str(wrapper) if wrapper.is_file() else "gradle"
            gradle_installed = bool(wrapper.is_file() or (installed.get("gradle") and installed["gradle"].installed))
            ok = not base_missing and gradle_installed
            reason = None if ok else "toolchain missing: " + ", ".join(base_missing + ([] if gradle_installed else ["gradle"]))
            for operation, argv, artifacts in (
                ("test", (gradle_cmd, "test"), ()),
                ("build", (gradle_cmd, "build"), ("build/libs/*.jar",)),
                ("package", (gradle_cmd, "build"), ("build/libs/*.jar",)),
            ):
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"Gradle {operation}",
                        argv=argv,
                        task_suffix=f"gradle-{operation}",
                        source="build.gradle",
                        trusted=not wrapper.is_file(),
                        downloads=True,
                        available=ok,
                        unavailable_reason=reason,
                        artifacts=artifacts,
                    )
                )
        if (project_dir / "build.sbt").is_file():
            ok = not base_missing and bool(installed.get("sbt") and installed["sbt"].installed)
            reason = None if ok else "toolchain missing: " + ", ".join(base_missing + ([] if installed.get("sbt") and installed["sbt"].installed else ["sbt"]))
            for operation, argv, artifacts in (
                ("test", ("sbt", "test"), ()),
                ("build", ("sbt", "package"), ("target/**/*.jar",)),
                ("package", ("sbt", "package"), ("target/**/*.jar",)),
            ):
                tasks.append(
                    make_task(
                        adapter_id=self.id,
                        project=project,
                        project_dir=project_dir,
                        operation=operation,
                        label=f"sbt {operation}",
                        argv=argv,
                        task_suffix=f"sbt-{operation}",
                        source="build.sbt",
                        trusted=True,
                        downloads=True,
                        available=ok,
                        unavailable_reason=reason,
                        artifacts=artifacts,
                    )
                )
        return tasks


class DotnetAdapter(BaseAdapter):
    id = "dotnet"
    name = ".NET (dotnet CLI)"
    ecosystems = ("csharp", "fsharp", "vbnet", ".net")
    operations = ("lint", "format_check", "test", "build", "package")
    markers = ("*.sln", "*.csproj", "*.fsproj", "*.vbproj")
    verified_ecosystems = ()

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        found: list[str] = []
        for pattern in self.markers:
            try:
                found.extend(sorted(path.name for path in project_dir.glob(pattern)))
            except OSError:
                continue
        return found[:20]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [
            probe_toolchain("dotnet", name="dotnet", version_args=("--version",), required=True, cwd=project_dir)
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        dotnet = self.probe(project_dir)[0]
        reason = None if dotnet.installed else "toolchain missing: dotnet"
        tasks: list[BuildTask] = []
        for operation, setup_argv, argv, artifacts in (
            ("test", ("dotnet", "restore"), ("dotnet", "test", "--no-restore"), ()),
            ("build", ("dotnet", "restore"), ("dotnet", "build", "--no-restore", "-c", "Release"), ("**/bin/Release/**/*",)),
            ("package", ("dotnet", "restore"), ("dotnet", "pack", "--no-restore", "-c", "Release", "-o", "dist"), ("dist/*.nupkg",)),
            ("lint", (), ("dotnet", "format", "--verify-no-changes"), ()),
            ("format_check", (), ("dotnet", "format", "--verify-no-changes"), ()),
        ):
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation=operation,
                    label=f"dotnet {operation.replace('_', ' ')}",
                    argv=argv,
                    setup_argv=setup_argv,
                    source="dotnet",
                    trusted=True,
                    downloads=bool(setup_argv),
                    available=dotnet.installed,
                    unavailable_reason=reason,
                    artifacts=artifacts,
                )
            )
        return tasks


class DartFlutterAdapter(BaseAdapter):
    id = "dart"
    name = "Dart/Flutter"
    ecosystems = ("dart", "flutter")
    operations = ("lint", "format_check", "test", "build", "package")
    markers = ("pubspec.yaml",)
    verified_ecosystems = ("dart", "flutter")

    def verification_map(
        self,
        project_dir: Path,
        toolchains: list[ToolchainStatus] | None = None,
    ) -> dict[str, str]:
        statuses = toolchains if toolchains is not None else self.probe(project_dir)
        result = super().verification_map(project_dir, statuses)
        flutter = next((item for item in statuses if item.name == "flutter"), None)
        if flutter is not None and not flutter.installed:
            result["flutter"] = VerificationStatus.MISSING_TOOLCHAIN.value
        return result

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        return ["pubspec.yaml"] if (project_dir / "pubspec.yaml").is_file() else []

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return (project_dir / "pubspec.yaml").is_file()

    def _manifest(self, project_dir: Path) -> dict[str, str]:
        data: dict[str, str] = {}
        try:
            text = (project_dir / "pubspec.yaml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return data
        for line in text.splitlines():
            if line.strip().startswith("name:"):
                data["name"] = line.split(":", 1)[1].strip().strip("'\"")
            if line.strip() == "flutter:" or "sdk: flutter" in line:
                data["flutter"] = "1"
        return data

    def _is_flutter(self, project_dir: Path) -> bool:
        return "flutter" in self._manifest(project_dir)

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        flutter = self._is_flutter(project_dir)
        return [
            probe_toolchain("dart", name="dart", version_args=("--version",), required=True, cwd=project_dir),
            probe_toolchain("flutter", name="flutter", version_args=("--version", "--suppress-analytics"), required=flutter, cwd=project_dir),
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        manifest = self._manifest(project_dir)
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", manifest.get("name") or project_dir.name)
        flutter = "flutter" in manifest
        toolchains = self.probe(project_dir)
        by_name = {item.name: item for item in toolchains}
        dart_ok = bool(by_name["dart"].installed)
        flutter_ok = bool(by_name["flutter"].installed)
        base_reason = None if dart_ok else "toolchain missing: dart"
        if flutter and not flutter_ok:
            base_reason = (base_reason + "; " if base_reason else "") + "toolchain missing: flutter"
        tasks: list[BuildTask] = []
        if flutter:
            has_tests = (project_dir / "test").is_dir()
            downloads = not (project_dir / ".dart_tool" / "package_config.json").is_file()
            specs: list[tuple[str, tuple[str, ...], tuple[str, ...], bool]] = [
                ("lint", ("flutter", "analyze"), (), False),
                ("format_check", ("dart", "format", "--output=none", "--set-exit-if-changed", "."), (), False),
            ]
            if has_tests:
                specs.append(("test", ("flutter", "test"), (), downloads))
            specs.extend(
                [
                    ("build", ("flutter", "build", "apk", "--debug"), ("build/app/outputs/**/*",), downloads),
                    ("package", ("flutter", "build", "appbundle", "--release"), ("build/app/outputs/**/*",), downloads),
                ]
            )
        else:
            entries = sorted((project_dir / "bin").glob("*.dart")) if (project_dir / "bin").is_dir() else []
            entry = None
            if entries:
                preferred = project_dir / "bin" / f"{name}.dart"
                entry = preferred if preferred.is_file() else entries[0]
            has_tests = (project_dir / "test").is_dir()
            downloads = not (project_dir / ".dart_tool" / "package_config.json").is_file()
            specs = [
                ("lint", ("dart", "analyze"), (), False),
                ("format_check", ("dart", "format", "--output=none", "--set-exit-if-changed", "."), (), False),
            ]
            if has_tests:
                specs.append(("test", ("dart", "test"), (), downloads))
            if entry is not None:
                build_argv = ("dart", "compile", "exe", entry.relative_to(project_dir).as_posix(), "-o", f"build/{name}")
                specs.append(("build", build_argv, ("build/*",), False, (sys.executable, "-c", "import os; os.makedirs('build', exist_ok=True)")))
                specs.append(("package", build_argv, ("build/*",), False, (sys.executable, "-c", "import os; os.makedirs('build', exist_ok=True)")))
        for spec in specs:
            operation, argv, artifacts, downloads = spec[:4]
            setup_argv = spec[4] if len(spec) > 4 else ()
            available = dart_ok and (flutter_ok if flutter else True)
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation=operation,
                    label=f"{'Flutter' if flutter else 'Dart'} {operation.replace('_', ' ')}",
                    argv=argv,
                    setup_argv=setup_argv,
                    source="pubspec.yaml",
                    trusted=True,
                    downloads=downloads,
                    available=available,
                    unavailable_reason=base_reason,
                    artifacts=artifacts,
                )
            )
        return tasks


class BashAdapter(BaseAdapter):
    id = "bash"
    name = "Bash/Shell syntax check"
    ecosystems = ("bash", "shell")
    operations = ("lint",)
    markers = ("*.sh", "*.bash")
    verified_ecosystems = ("bash", "shell")

    def _scripts(self, project_dir: Path) -> list[Path]:
        files: list[Path] = []
        try:
            files.extend(sorted(project_dir.glob("*.sh")))
            files.extend(sorted(project_dir.glob("*.bash")))
            scripts = project_dir / "scripts"
            if scripts.is_dir():
                files.extend(sorted(scripts.glob("*.sh")))
                files.extend(sorted(scripts.glob("*.bash")))
        except OSError:
            pass
        result: list[Path] = []
        for file in files:
            if file.is_file() and file not in result:
                result.append(file)
        return result[:20]

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        return [file.relative_to(project_dir).as_posix() for file in self._scripts(project_dir)]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self._scripts(project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [
            probe_toolchain("bash", name="bash", version_args=("--version",), required=True, cwd=project_dir)
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        bash = self.probe(project_dir)[0]
        reason = None if bash.installed else "toolchain missing: bash"
        tasks: list[BuildTask] = []
        for script in self._scripts(project_dir):
            rel = script.relative_to(project_dir).as_posix()
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="lint",
                    label=f"bash -n {rel}",
                    argv=("bash", "-n", rel),
                    task_suffix=f"bash-n-{rel}",
                    source="shell-script",
                    trusted=True,
                    available=bash.installed,
                    unavailable_reason=reason,
                )
            )
        return tasks


class PowerShellAdapter(BaseAdapter):
    id = "powershell"
    name = "PowerShell syntax check"
    ecosystems = ("powershell",)
    operations = ("lint",)
    markers = ("*.ps1",)
    verified_ecosystems = ()

    def _scripts(self, project_dir: Path) -> list[Path]:
        try:
            return [path for path in sorted(project_dir.glob("*.ps1")) if path.is_file()][:20]
        except OSError:
            return []

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        return [path.name for path in self._scripts(project_dir)]

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self._scripts(project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [probe_toolchain("pwsh", name="pwsh", version_args=("--version",), required=True, cwd=project_dir)]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        pwsh = self.probe(project_dir)[0]
        reason = None if pwsh.installed else "toolchain missing: pwsh"
        tasks: list[BuildTask] = []
        for script in self._scripts(project_dir):
            rel = script.name
            escaped = rel.replace("'", "''")
            command = (
                "$e=$null;$t=$null;"
                f"[void][System.Management.Automation.Language.Parser]::ParseFile('{escaped}',[ref]$t,[ref]$e);"
                "if($e.Count -gt 0){$e; exit 1}"
            )
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="lint",
                    label=f"pwsh parse {rel}",
                    argv=("pwsh", "-NoProfile", "-NonInteractive", "-Command", command),
                    task_suffix=f"pwsh-{rel}",
                    source="powershell-script",
                    trusted=True,
                    available=pwsh.installed,
                    unavailable_reason=reason,
                )
            )
        return tasks


class PhpAdapter(BaseAdapter):
    id = "php"
    name = "PHP/Composer"
    ecosystems = ("php",)
    operations = ("lint", "test", "build", "package")
    markers = ("composer.json", "*.php")
    verified_ecosystems = ("php",)

    def _php_files(self, project_dir: Path) -> list[Path]:
        files: list[Path] = []
        try:
            files.extend(sorted(project_dir.glob("*.php")))
            src = project_dir / "src"
            if src.is_dir():
                files.extend(sorted(src.glob("**/*.php")))
        except OSError:
            pass
        result: list[Path] = []
        for file in files:
            if file.is_file() and not any(part in SKIP_DIRS for part in file.relative_to(project_dir).parts):
                if file not in result:
                    result.append(file)
        return result[:10]

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        found: list[str] = []
        if (project_dir / "composer.json").is_file():
            found.append("composer.json")
        found.extend(file.name for file in self._php_files(project_dir))
        return found

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        composer_required = (project_dir / "composer.json").is_file()
        return [
            probe_toolchain("php", name="php", version_args=("--version",), required=True, cwd=project_dir),
            probe_toolchain("composer", name="composer", version_args=("--version",), required=composer_required, cwd=project_dir),
        ]

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        project = project_rel_path(workspace_root, project_dir)
        toolchains = self.probe(project_dir)
        by_name = {item.name: item for item in toolchains}
        php_ok = bool(by_name["php"].installed)
        composer_ok = bool(by_name.get("composer") and by_name["composer"].installed)
        tasks: list[BuildTask] = []
        for file in self._php_files(project_dir):
            rel = file.relative_to(project_dir).as_posix()
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation="lint",
                    label=f"php -l {rel}",
                    argv=("php", "-l", rel),
                    task_suffix=f"php-l-{rel}",
                    source="php-source",
                    trusted=True,
                    available=php_ok,
                    unavailable_reason=None if php_ok else "toolchain missing: php",
                )
            )
        composer = load_json(project_dir / "composer.json")
        scripts = composer.get("scripts") if isinstance(composer.get("scripts"), dict) else {}
        mapping = {"test": ("test",), "build": ("build",), "package": ("package",)}
        for operation, candidates in mapping.items():
            chosen = next((name for name in candidates if isinstance(scripts.get(name), (str, list))), None)
            if chosen is None:
                continue
            tasks.append(
                make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation=operation,
                    label=f"composer run-script {chosen}",
                    argv=("composer", "run-script", chosen),
                    task_suffix=f"composer-{operation}-{chosen}",
                    source=f"composer.json#scripts.{chosen}",
                    trusted=False,
                    requires_approval=True,
                    downloads=True,
                    available=composer_ok,
                    unavailable_reason=None if composer_ok else "toolchain missing: composer",
                )
            )
        return tasks


class NotImplementedAdapter(BaseAdapter):
    """Explicit placeholder for platform-only support that is not implemented."""

    implemented = False
    operations: tuple[str, ...] = ()

    def __init__(self, adapter_id: str, name: str, ecosystems: tuple[str, ...], markers: tuple[str, ...], reason: str) -> None:
        self.id = adapter_id
        self.name = name
        self.ecosystems = ecosystems
        self.markers = markers
        self.reason = reason

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        found: list[str] = []
        for marker in self.markers:
            if any(ch in marker for ch in "*?["):
                try:
                    if any(path.exists() for path in project_dir.glob(marker)):
                        found.append(marker)
                except (OSError, ValueError):
                    continue
            elif (project_dir / marker).exists():
                found.append(marker)
        return found

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return []

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        return []

    def catalog_entry(self, workspace_root: Path, project_dir: Path, projects_detected: list[str]) -> dict[str, Any]:
        entry = super().catalog_entry(workspace_root, project_dir, projects_detected)
        entry["detail"] = self.reason
        return entry


def declarative_builtin_definitions() -> list[dict[str, Any]]:
    """Declarative recipes for the wider ecosystem matrix."""
    sql_runner = (
        "import glob,os,sqlite3,sys;"
        "root=sys.argv[1] if len(sys.argv)>1 else '.';"
        "files=sorted(f for f in glob.glob(os.path.join(root,'**','*.sql'),recursive=True) "
        "if '.venv' not in f and 'node_modules' not in f);"
        "con=sqlite3.connect(':memory:');"
        "[con.executescript(open(p,encoding='utf-8').read()) for p in files];"
        "con.close();"
        "print('executed',len(files),'SQL file(s) against a disposable SQLite database')"
    )
    return [
        {
            "id": "sql",
            "name": "SQL (disposable SQLite test databases)",
            "ecosystems": ["sql"],
            "markers": ["*.sql"],
            "toolchains": [{"name": "python", "commands": ["{python}"], "required": True}],
            "operations": {
                "test": {
                    "argv": ["{python}", "-c", sql_runner, "."],
                    "label": "Run SQL files against an in-memory SQLite database",
                    "trusted": True,
                    "artifacts": [],
                }
            },
        },
        {
            "id": "ruby",
            "name": "Ruby/Bundler",
            "ecosystems": ["ruby", "bundler"],
            "markers": ["Gemfile", "Rakefile", "*.gemspec"],
            "toolchains": [
                {"name": "ruby", "commands": ["ruby"], "version_args": ["--version"], "required": True},
                {"name": "bundle", "commands": ["bundle"], "version_args": ["--version"], "required": False},
            ],
            "operations": {
                "lint": {"argv": ["bundle", "exec", "rubocop"], "label": "RuboCop", "trusted": False, "downloads": True},
                "test": {"argv": ["bundle", "exec", "rake", "test"], "label": "Rake test", "trusted": False, "downloads": True},
                "build": {"argv": ["gem", "build", "*.gemspec"], "label": "Build gem", "trusted": False, "downloads": True},
            },
        },
        {
            "id": "lua",
            "name": "Lua/LuaRocks",
            "ecosystems": ["lua", "luarocks"],
            "markers": ["*.rockspec", "*.lua"],
            "toolchains": [
                {"name": "lua", "commands": ["lua"], "version_args": ["-v"], "required": True},
                {"name": "luarocks", "commands": ["luarocks"], "version_args": ["--version"], "required": False},
            ],
            "operations": {
                "lint": {"argv": ["luac", "-p", "init.lua"], "label": "Lua syntax check", "trusted": True},
                "test": {"argv": ["luarocks", "test"], "label": "LuaRocks test", "trusted": False, "downloads": True},
                "build": {"argv": ["luarocks", "make"], "label": "LuaRocks build", "trusted": False, "downloads": True},
            },
        },
        {
            "id": "elixir",
            "name": "Elixir/Mix",
            "ecosystems": ["elixir", "mix"],
            "markers": ["mix.exs"],
            "toolchains": [{"name": "mix", "commands": ["mix"], "version_args": ["--version"], "required": True}],
            "operations": {
                "format_check": {"argv": ["mix", "format", "--check-formatted"], "label": "Mix format check", "trusted": True},
                "test": {"argv": ["mix", "test"], "label": "Mix test", "trusted": True, "downloads": True},
                "build": {"argv": ["mix", "compile"], "label": "Mix compile", "trusted": True, "downloads": True},
            },
        },
        {
            "id": "erlang",
            "name": "Erlang/rebar3",
            "ecosystems": ["erlang", "rebar3"],
            "markers": ["rebar.config"],
            "toolchains": [{"name": "rebar3", "commands": ["rebar3"], "version_args": ["version"], "required": True}],
            "operations": {
                "test": {"argv": ["rebar3", "eunit"], "label": "rebar3 eunit", "trusted": True, "downloads": True},
                "build": {"argv": ["rebar3", "compile"], "label": "rebar3 compile", "trusted": True, "downloads": True},
            },
        },
        {
            "id": "haskell",
            "name": "Haskell (Cabal/Stack)",
            "ecosystems": ["haskell", "cabal", "stack"],
            "markers": ["*.cabal", "stack.yaml", "cabal.project"],
            "toolchains": [
                {"name": "cabal", "commands": ["cabal"], "version_args": ["--numeric-version"], "required": True},
                {"name": "stack", "commands": ["stack"], "version_args": ["--version"], "required": False},
            ],
            "operations": {
                "test": {"argv": ["cabal", "test", "all"], "label": "Cabal test", "trusted": True, "downloads": True},
                "build": {"argv": ["cabal", "build", "all"], "label": "Cabal build", "trusted": True, "downloads": True},
            },
        },
        {
            "id": "ocaml",
            "name": "OCaml/Dune",
            "ecosystems": ["ocaml", "dune"],
            "markers": ["dune-project"],
            "toolchains": [{"name": "dune", "commands": ["dune"], "version_args": ["--version"], "required": True}],
            "operations": {
                "test": {"argv": ["dune", "runtest"], "label": "Dune runtest", "trusted": True, "downloads": True},
                "build": {"argv": ["dune", "build"], "label": "Dune build", "trusted": True, "downloads": True},
            },
        },
        {
            "id": "julia",
            "name": "Julia",
            "ecosystems": ["julia"],
            "markers": ["Project.toml", "JuliaProject.toml"],
            "toolchains": [{"name": "julia", "commands": ["julia"], "version_args": ["--version"], "required": True}],
            "operations": {
                "test": {"argv": ["julia", "--project=.", "-e", "using Pkg; Pkg.test()"], "label": "Pkg.test", "trusted": True, "downloads": True},
                "build": {"argv": ["julia", "--project=.", "-e", "using Pkg; Pkg.build()"], "label": "Pkg.build", "trusted": True, "downloads": True},
            },
        },
        {
            "id": "r",
            "name": "R",
            "ecosystems": ["r"],
            "markers": ["DESCRIPTION", "*.Rproj"],
            "toolchains": [{"name": "Rscript", "commands": ["Rscript"], "version_args": ["--version"], "required": True}],
            "operations": {
                "test": {"argv": ["Rscript", "-e", "testthat::test_local()"], "label": "testthat", "trusted": True, "downloads": True},
                "build": {"argv": ["Rscript", "-e", "devtools::build()"], "label": "devtools::build", "trusted": True, "downloads": True},
            },
        },
        {
            "id": "zig",
            "name": "Zig",
            "ecosystems": ["zig"],
            "markers": ["build.zig"],
            "toolchains": [{"name": "zig", "commands": ["zig"], "version_args": ["version"], "required": True}],
            "operations": {
                "test": {"argv": ["zig", "build", "test"], "label": "zig build test", "trusted": True},
                "build": {"argv": ["zig", "build"], "label": "zig build", "trusted": True, "artifacts": ["zig-out/*"]},
            },
        },
        {
            "id": "swift",
            "name": "Swift/SwiftPM",
            "ecosystems": ["swift", "swiftpm"],
            "markers": ["Package.swift"],
            "toolchains": [{"name": "swift", "commands": ["swift"], "version_args": ["--version"], "required": True}],
            "operations": {
                "test": {"argv": ["swift", "test"], "label": "swift test", "trusted": True, "downloads": True},
                "build": {"argv": ["swift", "build"], "label": "swift build", "trusted": True, "downloads": True, "artifacts": [".build/debug/*"]},
            },
        },
        {
            "id": "android",
            "name": "Android Gradle",
            "ecosystems": ["android", "kotlin", "mobile"],
            "markers": ["AndroidManifest.xml", "app/src/main/AndroidManifest.xml"],
            "toolchains": [
                {"name": "java", "commands": ["java"], "version_args": ["-version"], "required": True},
                {"name": "gradle", "commands": ["gradle"], "version_args": ["--version"], "required": True},
            ],
            "operations": {
                "test": {"argv": ["./gradlew", "test"], "label": "Gradle test", "trusted": False, "downloads": True},
                "build": {"argv": ["./gradlew", "assembleDebug"], "label": "Gradle assembleDebug", "trusted": False, "downloads": True, "artifacts": ["app/build/outputs/**/*"]},
                "package": {"argv": ["./gradlew", "assembleRelease"], "label": "Gradle assembleRelease", "trusted": False, "downloads": True, "artifacts": ["app/build/outputs/**/*"]},
            },
        },
        {
            "id": "tauri",
            "name": "Tauri",
            "ecosystems": ["tauri", "desktop"],
            "markers": ["src-tauri/tauri.conf.json", "tauri.conf.json"],
            "toolchains": [
                {"name": "cargo", "commands": ["cargo"], "version_args": ["--version"], "required": True},
                {"name": "node", "commands": ["node"], "version_args": ["--version"], "required": True},
            ],
            "operations": {
                "build": {"argv": ["cargo", "build", "--manifest-path", "src-tauri/Cargo.toml"], "label": "Tauri Rust build", "trusted": True, "artifacts": ["src-tauri/target/debug/*", "dist/**/*"]},
                "preview": {"argv": ["npm", "run", "tauri", "--", "dev"], "label": "Tauri dev", "trusted": False, "downloads": True},
            },
        },
        {
            "id": "asm",
            "name": "Assembly (project-declared toolchains)",
            "ecosystems": ["assembly", "asm"],
            "markers": ["*.s", "*.S", "*.asm", "Makefile.asm"],
            "toolchains": [
                {"name": "as", "commands": ["as"], "version_args": ["--version"], "required": True},
                {"name": "nasm", "commands": ["nasm"], "version_args": ["-v"], "required": False},
            ],
            "operations": {
                "build": {
                    "argv": ["as", "-o", "build/main.o", "main.s"],
                    "setup_argv": ["{python}", "-c", "import os; os.makedirs('build', exist_ok=True)"],
                    "label": "Assemble main.s",
                    "trusted": True,
                    "artifacts": ["build/*"],
                }
            },
        },
        {
            "id": "lisp",
            "name": "Lisp (SBCL)",
            "ecosystems": ["lisp", "common-lisp"],
            "markers": ["*.asd", "*.lisp"],
            "toolchains": [{"name": "sbcl", "commands": ["sbcl"], "version_args": ["--version"], "required": True}],
            "operations": {
                "build": {"argv": ["sbcl", "--non-interactive", "--eval", "(compile-file \"main.lisp\")"], "label": "SBCL compile", "trusted": True, "artifacts": ["*.fasl"]},
            },
        },
        {
            "id": "perl",
            "name": "Perl",
            "ecosystems": ["perl"],
            "markers": ["*.pl", "*.pm", "Makefile.PL"],
            "toolchains": [{"name": "perl", "commands": ["perl"], "version_args": ["-v"], "required": True}],
            "operations": {
                "lint": {"argv": ["perl", "-c", "main.pl"], "label": "perl -c", "trusted": True},
                "test": {"argv": ["prove", "-l", "t/"], "label": "prove", "trusted": True},
            },
        },
        {
            "id": "fortran",
            "name": "Fortran",
            "ecosystems": ["fortran"],
            "markers": ["*.f90", "*.f95", "*.f"],
            "toolchains": [{"name": "gfortran", "commands": ["gfortran"], "version_args": ["--version"], "required": True}],
            "operations": {
                "build": {"argv": ["gfortran", "-fsyntax-only", "main.f90"], "label": "gfortran syntax check", "trusted": True},
            },
        },
        {
            "id": "cobol",
            "name": "COBOL",
            "ecosystems": ["cobol"],
            "markers": ["*.cob", "*.cbl"],
            "toolchains": [{"name": "cobc", "commands": ["cobc"], "version_args": ["--version"], "required": True}],
            "operations": {
                "build": {"argv": ["cobc", "-fsyntax-only", "main.cob"], "label": "cobc syntax check", "trusted": True},
            },
        },
    ]


def build_builtin_adapters() -> list[BaseAdapter]:
    adapters: list[BaseAdapter] = [
        PythonAdapter(),
        NodeAdapter(),
        StaticAdapter(),
        CargoAdapter(),
        GoAdapter(),
        CppAdapter(),
        JvmAdapter(),
        DotnetAdapter(),
        DartFlutterAdapter(),
        BashAdapter(),
        PowerShellAdapter(),
        PhpAdapter(),
        NotImplementedAdapter(
            "xcode",
            "Xcode",
            ("xcode", "macos", "ios"),
            ("*.xcodeproj", "*.xcworkspace"),
            "Xcode project builds require macOS/Xcode and are not implemented on this platform",
        ),
    ]
    for definition in declarative_builtin_definitions():
        adapters.append(DeclarativeAdapter(definition, source="builtin"))
    return adapters


__all__ = ["build_builtin_adapters", "declarative_builtin_definitions"]
