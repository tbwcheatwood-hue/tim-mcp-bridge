"""Bounded repository file tree, reads, and atomic writes."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import NotFoundError, PolicyError, ValidationError
from .security import PathPolicyError, resolve_repo_path

SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".pytest_tmp",
        "target",
        "dist",
        "dist-js",
        "build",
        ".next",
        ".freebuff",
        ".cloud-attachments",
        "data",
        ".idea",
        ".vscode",
        ".cache",
    }
)
BINARY_PROBE_BYTES = 8192


def _iso(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, UTC).isoformat(timespec="seconds")


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class RepoFiles:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.repo_root

    # -- helpers ------------------------------------------------------------
    def _resolve(self, raw: str) -> Path:
        try:
            return resolve_repo_path(self.root, raw)
        except PathPolicyError as exc:
            raise PolicyError(str(exc), exc.code) from exc

    @staticmethod
    def _rel(path: Path, root: Path) -> str:
        return path.relative_to(root).as_posix()

    # -- tree ---------------------------------------------------------------
    def tree(self, subdir: str | None = None) -> dict[str, Any]:
        target_rel = subdir.strip() if isinstance(subdir, str) and subdir.strip() else ""
        if not target_rel:
            target_rel = self.settings.work_dir
        base = self._resolve(target_rel)
        if not base.exists():
            raise NotFoundError(f"directory {target_rel!r} does not exist", "DIR_NOT_FOUND")
        if not base.is_dir():
            raise ValidationError(f"{target_rel!r} is not a directory", "NOT_A_DIRECTORY")

        entries: list[dict[str, Any]] = []
        truncated = False
        stack: list[tuple[Path, int]] = [(base, 0)]
        while stack and not truncated:
            current, depth = stack.pop()
            try:
                children = sorted(
                    os.scandir(current),
                    key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()),
                )
            except OSError:
                continue
            for child in children:
                if len(entries) >= self.settings.max_tree_entries:
                    truncated = True
                    break
                name = child.name
                try:
                    is_dir = child.is_dir(follow_symlinks=False)
                    is_link = child.is_symlink()
                    real = Path(os.path.realpath(child.path))
                    if not real.is_relative_to(self.root):
                        continue
                    if is_link and is_dir:
                        continue
                except OSError:
                    continue
                if is_dir:
                    if name in SKIP_DIRS:
                        continue
                    rel = self._rel(real, self.root)
                    entries.append(
                        {"path": rel, "kind": "dir", "size": 0, "mtime": _iso(real.stat().st_mtime)}
                    )
                    if depth + 1 < self.settings.tree_max_depth:
                        stack.append((real, depth + 1))
                else:
                    if name.endswith((".pyc", ".pyo")):
                        continue
                    rel = self._rel(real, self.root)
                    entries.append(
                        {
                            "path": rel,
                            "kind": "file",
                            "size": _size(real),
                            "mtime": _iso(real.stat().st_mtime),
                        }
                    )

        entries.sort(key=lambda e: (e["kind"] != "dir", e["path"].lower()))
        return {
            "mode": "LIVE",
            "simulated": False,
            "root": str(self.root),
            "dir": self._rel(base, self.root) if base != self.root else ".",
            "entries": entries,
            "file_count": sum(1 for e in entries if e["kind"] == "file"),
            "truncated": truncated,
            "limits": {
                "max_entries": self.settings.max_tree_entries,
                "max_depth": self.settings.tree_max_depth,
            },
            "untrusted_data": True,
        }

    # -- read ---------------------------------------------------------------
    def read(self, raw_path: str) -> dict[str, Any]:
        path = self._resolve(raw_path)
        if not path.exists():
            raise NotFoundError(f"file {raw_path!r} does not exist", "FILE_NOT_FOUND")
        if not path.is_file():
            raise ValidationError(f"{raw_path!r} is not a file", "NOT_A_FILE")
        size = _size(path)
        if size > self.settings.max_file_bytes:
            raise ValidationError(
                f"file exceeds {self.settings.max_file_bytes} bytes", "FILE_TOO_LARGE"
            )
        data = path.read_bytes()
        if b"\x00" in data[:BINARY_PROBE_BYTES]:
            raise ValidationError("binary files cannot be opened in the editor", "BINARY_FILE")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("file is not valid UTF-8 text", "BINARY_FILE") from exc
        return {
            "mode": "LIVE",
            "simulated": False,
            "path": self._rel(path, self.root),
            "content": content,
            "bytes": size,
            "sha256": hashlib.sha256(data).hexdigest(),
            "mtime": _iso(path.stat().st_mtime),
            "untrusted_data": True,
        }

    # -- write --------------------------------------------------------------
    def write(self, raw_path: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str):
            raise ValidationError("content must be a string", "INVALID_CONTENT")
        path = self._resolve(raw_path)
        encoded = content.encode("utf-8")
        if len(encoded) > self.settings.max_file_bytes:
            raise ValidationError(
                f"content exceeds {self.settings.max_file_bytes} bytes", "FILE_TOO_LARGE"
            )
        if path.exists() and path.is_dir():
            raise ValidationError(f"{raw_path!r} is a directory", "IS_A_DIRECTORY")

        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        # Re-validate after mkdir so a symlinked parent cannot slip through.
        parent_real = Path(os.path.realpath(parent))
        if not parent_real.is_relative_to(self.root):
            raise PolicyError("parent directory escapes the repository root", "PATH_OUTSIDE_ROOT")

        before_bytes: bytes | None = None
        before_text = ""
        created = not path.exists()
        if not created:
            try:
                before_bytes = path.read_bytes()
            except OSError:
                before_bytes = None
            if before_bytes is not None and b"\x00" not in before_bytes[:BINARY_PROBE_BYTES]:
                try:
                    before_text = before_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    before_text = ""

        fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=".ide-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if not created:
                try:
                    os.chmod(tmp_name, stat.S_IMODE(path.stat().st_mode))
                except OSError:
                    pass
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        diff = self._diff(before_text, content, created=created)
        return {
            "mode": "LIVE",
            "simulated": False,
            "status": "written",
            "path": self._rel(path, self.root),
            "created": created,
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "mtime": _iso(path.stat().st_mtime),
            "diff": diff,
        }

    @staticmethod
    def _diff(before: str, after: str, *, created: bool) -> dict[str, Any]:
        if created:
            lines = after.splitlines()
            return {
                "created": True,
                "added": len(lines),
                "removed": 0,
                "unified": "\n".join(f"+{line}" for line in lines[:60])
                + ("\n…" if len(lines) > 60 else ""),
                "truncated": len(lines) > 60,
            }
        diff_lines = list(
            difflib.unified_diff(
                before.splitlines(), after.splitlines(), fromfile="before", tofile="after", n=2,
                lineterm="",
            )
        )
        added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
        removed = sum(
            1 for line in diff_lines if line.startswith("-") and not line.startswith("---")
        )
        truncated = len(diff_lines) > 200
        return {
            "created": False,
            "added": added,
            "removed": removed,
            "unified": "\n".join(diff_lines[:200])[:8000],
            "truncated": truncated,
        }
