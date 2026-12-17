"""Adapter registry: discovery, typed task listing, validation and catalog."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable

from ..contracts import (
    AdapterContract,
    BuildTask,
    Operation,
    ProjectInfo,
    ToolchainStatus,
    VerificationStatus,
)
from .base import (
    BaseAdapter,
    MAX_SCAN_DEPTH,
    MAX_SCAN_DIRS,
    SKIP_DIRS,
    TYPED_OPERATIONS,
    project_rel_path,
    validation_errors_for_task,
)
from .builtin import build_builtin_adapters
from .declarative import load_custom_adapters


class AdapterRegistry:
    """One typed registry for all language/framework adapters."""

    def __init__(self, workspace_root: Path | None = None) -> None:
        raw_root = workspace_root
        if raw_root is None:
            env_root = os.environ.get("BRIDGE_WORKSPACE", "").strip()
            raw_root = Path(env_root) if env_root else Path.cwd()
        self.workspace_root = Path(raw_root).expanduser().resolve()
        adapters: list[BaseAdapter] = build_builtin_adapters()
        custom = load_custom_adapters()
        seen = {adapter.id for adapter in adapters}
        for adapter in custom:
            if adapter.id in seen:
                raise ValueError(f"declarative adapter id collides with built-in: {adapter.id}")
            seen.add(adapter.id)
            adapters.append(adapter)
        self.adapters: list[BaseAdapter] = adapters
        for adapter in self.adapters:
            try:
                setattr(adapter, "workspace_root", self.workspace_root)
            except Exception:  # noqa: BLE001 - adapters may be immutable
                pass
        self._by_id = {adapter.id: adapter for adapter in self.adapters}
        self._custom_ids = {adapter.id for adapter in custom}

    # -- project detection --------------------------------------------------
    def _scan_directories(self) -> list[Path]:
        root = self.workspace_root
        if not root.is_dir():
            return []
        found: list[Path] = []
        queue: list[tuple[Path, int]] = [(root, 0)]
        visited: set[Path] = set()
        while queue and len(found) < MAX_SCAN_DIRS:
            current, depth = queue.pop(0)
            try:
                resolved = current.resolve()
            except OSError:
                continue
            if resolved in visited:
                continue
            visited.add(resolved)
            found.append(current)
            if depth >= MAX_SCAN_DEPTH:
                continue
            try:
                children = sorted(current.iterdir(), key=lambda path: path.name.lower())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or child.is_symlink():
                    continue
                lowered = child.name.lower()
                if lowered in SKIP_DIRS or child.name.startswith("."):
                    continue
                if len(found) >= MAX_SCAN_DIRS:
                    break
                queue.append((child, depth + 1))
        return found

    def _adapters_for(self, project_dir: Path) -> list[BaseAdapter]:
        return [
            adapter
            for adapter in self.adapters
            if adapter.implemented and adapter.detect(self.workspace_root, project_dir)
        ]

    def detect_projects(self) -> list[ProjectInfo]:
        projects: list[ProjectInfo] = []
        root = self.workspace_root
        detected_paths: list[str] = []
        candidates = self._scan_directories()
        for directory in candidates:
            adapters = self._adapters_for(directory)
            if not adapters:
                continue
            relative = project_rel_path(root, directory)
            detected_paths.append(relative)
            ecosystems: list[str] = []
            markers: list[str] = []
            verification: dict[str, str] = {}
            for adapter in adapters:
                project_ecosystems = getattr(adapter, "project_ecosystems", None)
                if callable(project_ecosystems):
                    raw_ecosystems = project_ecosystems(directory)
                else:
                    raw_ecosystems = adapter.ecosystems
                for ecosystem in raw_ecosystems:
                    if ecosystem not in ecosystems:
                        ecosystems.append(ecosystem)
                for marker in adapter.markers_present(root, directory):
                    if marker not in markers:
                        markers.append(marker)
                toolchains = adapter.probe(directory)
                verification[adapter.id] = adapter.overall_status(directory, toolchains)
            name = directory.name if relative != "." else root.name or "workspace"
            projects.append(
                ProjectInfo(
                    path=relative,
                    name=name,
                    adapters=[adapter.id for adapter in adapters],
                    ecosystems=sorted(ecosystems),
                    verification=verification,
                    markers=sorted(markers),
                    nested=False,
                )
            )
        root_detected = any(project.path == "." for project in projects)
        for project in projects:
            project.nested = bool("/" in project.path or (root_detected and project.path != "."))
        projects.sort(key=lambda project: (project.path != ".", project.path))
        return projects

    # -- task discovery -----------------------------------------------------
    def _resolve_project(self, project: str | None) -> Path:
        root = self.workspace_root
        if project is None or str(project).strip() in {"", "."}:
            return root
        text = str(project).strip()
        if "\x00" in text:
            raise ValueError("project path contains a NUL byte")
        candidate = Path(text).expanduser()
        target = candidate if candidate.is_absolute() else root / candidate
        target = target.resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"project escapes workspace root: {project}")
        if not target.is_dir():
            raise ValueError(f"project directory not found: {project}")
        return target

    def tasks(self, project: str | None = None, operation: str | None = None) -> list[BuildTask]:
        if operation is not None:
            op_text = operation.value if isinstance(operation, Operation) else str(operation)
            if op_text not in TYPED_OPERATIONS:
                raise ValueError(f"unknown operation: {operation}")
        if project is None:
            directories = [
                (self.workspace_root / info.path).resolve() for info in self.detect_projects()
            ]
        else:
            directories = [self._resolve_project(project)]
        collected: list[BuildTask] = []
        seen_ids: set[str] = set()
        for directory in directories:
            adapters = self._adapters_for(directory)
            if not adapters and project is not None:
                # The project may exist even if detection skipped it; check all
                # adapters directly for explicit project paths.
                adapters = [
                    adapter
                    for adapter in self.adapters
                    if adapter.implemented and adapter.detect(self.workspace_root, directory)
                ]
            for adapter in adapters:
                for task in adapter.tasks(self.workspace_root, directory):
                    if operation is not None:
                        op_value = operation.value if isinstance(operation, Operation) else str(operation)
                        if task.operation != op_value:
                            continue
                    if task.task_id in seen_ids:
                        counter = 2
                        new_id = f"{task.task_id}-{counter}"
                        while new_id in seen_ids:
                            counter += 1
                            new_id = f"{task.task_id}-{counter}"
                        task.task_id = new_id
                    seen_ids.add(task.task_id)
                    collected.append(task)
        collected.sort(key=lambda task: (task.project != ".", task.project, task.operation, task.task_id))
        return collected

    # -- validation ---------------------------------------------------------
    def validate_task(self, task: BuildTask) -> list[str]:
        errors = validation_errors_for_task(task, self.workspace_root)
        adapter = self._by_id.get(task.adapter)
        if adapter is None:
            errors.append(f"unknown adapter: {task.adapter}")
            return errors
        try:
            project_dir = self._resolve_project(task.project)
        except ValueError as exc:
            errors.append(str(exc))
            return errors
        if adapter.implemented and not adapter.detect(self.workspace_root, project_dir):
            errors.append(f"adapter {task.adapter} does not detect project {task.project}")
        specific = adapter.validate_task(project_dir, task)
        for error in specific:
            if error not in errors:
                errors.append(error)
        return errors

    # -- catalog ------------------------------------------------------------
    def catalog(self) -> dict[str, Any]:
        root = self.workspace_root
        projects = self.detect_projects()
        project_paths_by_adapter: dict[str, list[str]] = {adapter.id: [] for adapter in self.adapters}
        for project in projects:
            for adapter_id in project.adapters:
                if adapter_id in project_paths_by_adapter:
                    project_paths_by_adapter[adapter_id].append(project.path)
        entries: list[dict[str, Any]] = []
        for adapter in sorted(self.adapters, key=lambda item: item.id):
            detected = sorted(project_paths_by_adapter.get(adapter.id, []))
            probe_dir = (root / detected[0]).resolve() if detected else root
            if adapter.id in self._custom_ids:
                entry = adapter.catalog_entry(root, probe_dir, detected)
                entry["source"] = "custom"
            else:
                entry = adapter.catalog_entry(root, probe_dir, detected)
            entries.append(entry)
        summary = {status.value: 0 for status in VerificationStatus}
        for entry in entries:
            status = str(entry.get("status"))
            if status in summary:
                summary[status] += 1
        return {
            "workspace_root": str(root),
            "adapters": entries,
            "projects": [project.to_dict() for project in projects],
            "operations": list(TYPED_OPERATIONS),
            "status_summary": summary,
            "declarative_recipe_file": os.environ.get("BRIDGE_ADAPTERS_FILE") or None,
            "custom_adapters": sorted(self._custom_ids),
        }


def detect_projects(workspace_root: Path | None = None) -> list[ProjectInfo]:
    return AdapterRegistry(workspace_root).detect_projects()


def tasks(
    workspace_root: Path | None = None,
    project: str | None = None,
    operation: str | None = None,
) -> list[BuildTask]:
    return AdapterRegistry(workspace_root).tasks(project=project, operation=operation)


def catalog(workspace_root: Path | None = None) -> dict[str, Any]:
    return AdapterRegistry(workspace_root).catalog()


__all__ = ["AdapterRegistry", "catalog", "detect_projects", "tasks"]
