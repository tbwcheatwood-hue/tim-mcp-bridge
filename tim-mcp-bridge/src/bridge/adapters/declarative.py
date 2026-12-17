"""Declarative adapter recipes for new languages without new MCP tools.

Recipes are JSON objects with:
    id, name, ecosystems, markers, toolchains, operations, implemented
Toolchains are probed with version commands; operations map a typed operation
name to one task object or a list of task objects:
    {"argv": ["tool", "build"], "setup_argv": [], "label": "...",
     "trusted": false, "downloads": false, "artifacts": ["dist/*"],
     "timeout_seconds": 120, "env": {}}
Placeholders allowed in argv: {python}, {project}, {project_dir}, {workspace},
{name}, {artifact_dir}. argv is always an argument list; shell execution is
never used.

Operator recipes load from BRIDGE_ADAPTERS_FILE (JSON list, or {"adapters": [...]}).
Custom recipes can never mark themselves verified; they report
implemented_unverified, missing_toolchain or not_implemented honestly.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from ..contracts import BuildTask, Operation, ToolchainStatus
from .base import (
    BaseAdapter,
    TYPED_OPERATIONS,
    load_json,
    make_task,
    probe_toolchain,
    project_python,
    which,
)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _string_list(value: Any) -> list[str]:
    return [str(item) for item in _as_list(value) if isinstance(item, (str, int, float))]


def _expand_marker(project_dir: Path, marker: str) -> bool:
    if not marker or "\x00" in marker:
        return False
    candidate = Path(marker)
    if candidate.is_absolute() or ".." in candidate.parts:
        return False
    if any(ch in marker for ch in "*?["):
        try:
            return any(path.exists() for path in project_dir.glob(marker))
        except (OSError, ValueError):
            return False
    return (project_dir / marker).exists()


class DeclarativeAdapter(BaseAdapter):
    """Adapter driven entirely by a JSON recipe."""

    def __init__(self, definition: dict[str, Any], *, source: str = "builtin") -> None:
        if not isinstance(definition, dict):
            raise ValueError("adapter recipe must be an object")
        adapter_id = str(definition.get("id") or "").strip()
        if not adapter_id or not all(ch.isalnum() or ch in "._-" for ch in adapter_id):
            raise ValueError(f"invalid adapter id: {adapter_id!r}")
        self.id = adapter_id
        self.name = str(definition.get("name") or adapter_id)
        self.source = source
        self.ecosystems = tuple(_string_list(definition.get("ecosystems")) or (adapter_id,))
        self.markers = tuple(_string_list(definition.get("markers")))
        self.implemented = bool(definition.get("implemented", True))
        self.verified_ecosystems = ()  # declarative recipes never claim verified
        self._toolchains = [item for item in _as_list(definition.get("toolchains")) if isinstance(item, dict)]
        self._operations_raw: dict[str, list[dict[str, Any]]] = {}
        raw_ops = definition.get("operations") or {}
        if isinstance(raw_ops, dict):
            for op_name, value in raw_ops.items():
                op_key = op_name.value if isinstance(op_name, Operation) else str(op_name)
                if op_key not in TYPED_OPERATIONS:
                    continue
                specs = [item for item in _as_list(value) if isinstance(item, dict)]
                if specs:
                    self._operations_raw[op_key] = specs
        self.operations = tuple(sorted(self._operations_raw))
        self.metadata = {
            "source": source,
            "recipe": definition,
        }

    def markers_present(self, workspace_root: Path, project_dir: Path) -> list[str]:
        found: list[str] = []
        for marker in self.markers:
            if _expand_marker(project_dir, marker):
                found.append(marker)
        return found

    def detect(self, workspace_root: Path, project_dir: Path) -> bool:
        return bool(self.markers_present(workspace_root, project_dir))

    def _probe_spec(self, spec: dict[str, Any], project_dir: Path) -> ToolchainStatus:
        name = str(spec.get("name") or spec.get("command") or "toolchain")
        commands = _string_list(spec.get("commands")) or _string_list(spec.get("command"))
        command = commands[0] if commands else name
        version_args_raw = spec.get("version_args", ["--version"])
        version_args = tuple(_string_list(version_args_raw))
        if command == "{python}":
            python = sys.executable or "python3"
            return ToolchainStatus(
                name=name,
                required=bool(spec.get("required", True)),
                installed=which(python) is not None,
                version=None,
                path=python,
            )
        return probe_toolchain(
            command,
            name=name,
            version_args=version_args,
            required=bool(spec.get("required", True)),
            cwd=project_dir,
        )

    def probe(self, project_dir: Path) -> list[ToolchainStatus]:
        return [self._probe_spec(spec, project_dir) for spec in self._toolchains]

    def supported_operations(self, project_dir: Path) -> tuple[str, ...]:
        return self.operations

    def _expand(self, value: str, workspace_root: Path, project_dir: Path) -> str:
        replacements = {
            "{python}": project_python(workspace_root, project_dir),
            "{project}": ".",
            "{project_dir}": str(project_dir.resolve()),
            "{workspace}": str(workspace_root.resolve()),
            "{name}": project_dir.name,
            "{artifact_dir}": "dist",
        }
        result = value
        for token, replacement in replacements.items():
            result = result.replace(token, replacement)
        return result

    def _validate_argv_template(self, argv: list[str], label: str) -> list[str]:
        errors: list[str] = []
        if not argv:
            errors.append(f"{label}: argv must not be empty")
        for item in argv:
            if not isinstance(item, str) or not item.strip():
                errors.append(f"{label}: empty argv item")
                break
            if any(ch in item for ch in "\x00\n\r"):
                errors.append(f"{label}: control character in argv")
                break
        if argv and any(ch in argv[0] for ch in ";|&><`$"):
            errors.append(f"{label}: shell control characters are not allowed in argv[0]")
        return errors

    def tasks(self, workspace_root: Path, project_dir: Path) -> list[BuildTask]:
        if not self.implemented:
            return []
        project = self._project_path(workspace_root, project_dir)
        toolchains = self.probe(project_dir)
        missing = [tool.name for tool in toolchains if tool.required and not tool.installed]
        unavailable = bool(missing)
        reason = ("toolchain missing: " + ", ".join(missing)) if missing else None
        tasks: list[BuildTask] = []
        for op_key in self.operations:
            specs = self._operations_raw.get(op_key, [])
            for index, spec in enumerate(specs):
                raw_argv = _string_list(spec.get("argv"))
                if not raw_argv and isinstance(spec.get("command"), str):
                    try:
                        raw_argv = shlex.split(str(spec["command"]))
                    except ValueError:
                        raw_argv = []
                argv = [self._expand(item, workspace_root, project_dir) for item in raw_argv]
                raw_setup = _string_list(spec.get("setup_argv"))
                setup_argv = [self._expand(item, workspace_root, project_dir) for item in raw_setup]
                label = str(spec.get("label") or f"{op_key} ({self.name})")
                argv_errors = self._validate_argv_template(argv, f"{self.id}:{op_key}")
                if setup_argv:
                    argv_errors += self._validate_argv_template(setup_argv, f"{self.id}:{op_key}:setup")
                artifacts = _string_list(spec.get("artifacts"))
                downloads = bool(spec.get("downloads", False))
                trusted = bool(spec.get("trusted", False))
                timeout = int(spec.get("timeout_seconds", 120) or 120)
                env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
                env = {str(k): str(v) for k, v in env.items()}
                suffix = str(spec.get("task_suffix") or f"{index}" if len(specs) > 1 else spec.get("task_suffix") or None)
                task = make_task(
                    adapter_id=self.id,
                    project=project,
                    project_dir=project_dir,
                    operation=op_key,
                    label=label,
                    argv=argv if argv else ["__invalid__"],
                    setup_argv=setup_argv,
                    task_suffix=suffix or None,
                    source=f"{self.source}-recipe",
                    trusted=trusted,
                    downloads=downloads,
                    timeout_seconds=timeout,
                    artifacts=artifacts,
                    env=env,
                    available=not unavailable and not argv_errors,
                    unavailable_reason=reason or ("; ".join(argv_errors) if argv_errors else None),
                )
                tasks.append(task)
        return tasks

    def _project_path(self, workspace_root: Path, project_dir: Path) -> str:
        try:
            rel = project_dir.resolve().relative_to(workspace_root.resolve())
        except ValueError:
            return "."
        return "." if rel == Path(".") else rel.as_posix()

    def catalog_entry(self, workspace_root: Path, project_dir: Path, projects_detected: list[str]) -> dict[str, Any]:
        entry = super().catalog_entry(workspace_root, project_dir, projects_detected)
        entry["source"] = self.source
        return entry


def load_custom_adapters(path_value: str | None = None) -> list[DeclarativeAdapter]:
    """Load operator-supplied declarative recipes from BRIDGE_ADAPTERS_FILE."""
    raw_path = path_value if path_value is not None else os.environ.get("BRIDGE_ADAPTERS_FILE", "")
    if not raw_path or not str(raw_path).strip():
        return []
    path = Path(raw_path).expanduser()
    if not path.is_file():
        raise ValueError(f"BRIDGE_ADAPTERS_FILE not found: {path}")
    data = load_json(path)
    if not data and path.suffix:
        # load_json only accepts JSON objects; recipes may be a top-level list.
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid adapter recipe file {path}: {exc}") from exc
        data = {"adapters": parsed}
    raw_adapters = data.get("adapters") if isinstance(data, dict) else data
    if not isinstance(raw_adapters, list):
        raise ValueError("adapter recipe file must be a list or {\"adapters\": [...]}")
    adapters: list[DeclarativeAdapter] = []
    seen: set[str] = set()
    for definition in raw_adapters:
        adapter = DeclarativeAdapter(definition, source="custom")
        if adapter.id in seen:
            raise ValueError(f"duplicate declarative adapter id: {adapter.id}")
        seen.add(adapter.id)
        adapters.append(adapter)
    return adapters


__all__ = ["DeclarativeAdapter", "load_custom_adapters"]
