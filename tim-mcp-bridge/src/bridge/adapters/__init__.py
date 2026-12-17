"""Shared language/framework adapter contract and registry.

Usage from the build runner or server::

    registry = AdapterRegistry(workspace_root)
    projects = registry.detect_projects()
    tasks = registry.tasks(project="app", operation="test")
    report = registry.catalog()
"""

from .base import BaseAdapter
from .builtin import build_builtin_adapters
from .declarative import DeclarativeAdapter, load_custom_adapters
from .registry import AdapterRegistry, catalog, detect_projects, tasks

__all__ = [
    "AdapterRegistry",
    "BaseAdapter",
    "DeclarativeAdapter",
    "build_builtin_adapters",
    "catalog",
    "detect_projects",
    "load_custom_adapters",
    "tasks",
]
