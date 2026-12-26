"""Bounded incremental code intelligence for the Tim MCP bridge.

The service builds a small, explicitly limited repository index under the
bridge data directory, reuses unchanged file records, extracts symbols and
module imports with standard-library AST/regex parsers, and answers targeted
questions (definitions, references, implementations, dependencies and bounded
retrieval). Every result labels its source honestly and never reads protected
files or paths outside the workspace.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

from .editing import EXT_LANGUAGE
from .workspace import SKIP_DIRS, BridgeError, Workspace, is_protected, utc_now

MAX_INDEX_FILES = 2_000
MAX_INDEX_FILE_BYTES = 512 * 1024
MAX_INDEX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_INDEX_DEPTH = 8
MAX_RETRIEVE_FILES = 50
MAX_CHARS_LIMIT = 64_000
MAX_REFERENCE_FILES = 5_000
MAX_REFERENCE_FILE_BYTES = 512 * 1024
MAX_REFERENCE_TOTAL_BYTES = 8 * 1024 * 1024
MAX_REFERENCE_RESULTS = 1_000
MAX_DEFINITION_RESULTS = 1_000
INDEX_VERSION = 1

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(low, min(parsed, high))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _language_for(path: Path) -> str | None:
    return EXT_LANGUAGE.get(path.suffix) or EXT_LANGUAGE.get(path.suffix.lower())


def _trim_utf8(data: bytes) -> bytes:
    while data:
        try:
            data.decode("utf-8")
            return data
        except UnicodeDecodeError:
            data = data[:-1]
    return b""


def _line_at(text: str, offset: int) -> tuple[int, int]:
    line = text.count("\n", 0, offset) + 1
    line_start = text.rfind("\n", 0, offset) + 1
    return line, offset - line_start + 1


def _read_text(path: Path, max_bytes: int = MAX_INDEX_FILE_BYTES) -> str | None:
    try:
        size = path.stat().st_size
        if size > max_bytes:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


class IntelligenceService:
    """Bounded repository index and lightweight static code intelligence."""

    def __init__(self, ws: Workspace, editing: Any | None = None) -> None:
        self.ws = ws
        self.editing = editing
        self._index_cache: dict[str, Any] | None = None
        self._index_lock = __import__("threading").RLock()

    # -- paths and persistence ------------------------------------------------
    @property
    def index_path(self) -> Path:
        return self.ws.data / "code_index.json"

    def _rel(self, path: Path) -> str:
        rel = path.relative_to(self.ws.root)
        return "." if str(rel) == "." else rel.as_posix()

    def _load_index(self) -> dict[str, Any] | None:
        if self._index_cache is not None:
            return self._index_cache
        path = self.index_path
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
            return None
        if not isinstance(data.get("files"), dict):
            return None
        self._index_cache = data
        return data

    def _save_index(self, index: dict[str, Any]) -> None:
        path = self.index_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(index, indent=2, sort_keys=True) + "\n"
            temp = path.with_name(f".{path.name}.{os.urandom(3).hex()}.tmp")
            temp.write_text(data, encoding="utf-8")
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            os.replace(temp, path)
        except OSError:
            pass
        self._index_cache = index

    # -- safe walking ---------------------------------------------------------
    def _iter_files(self, base: Path, *, max_files: int, max_depth: int = MAX_INDEX_DEPTH) -> tuple[list[Path], bool]:
        if base.is_file():
            return ([base], False)
        if not base.is_dir():
            raise BridgeError(f"path not found: {self.ws.relative(base)}", "NOT_FOUND")
        found: list[Path] = []
        truncated = False
        for root, dirs, files in os.walk(base, followlinks=False):
            current = Path(root)
            try:
                depth = len(current.relative_to(base).parts)
            except ValueError:
                continue
            dirs[:] = sorted(
                name
                for name in dirs
                if name not in SKIP_DIRS
                and not (current / name).is_symlink()
                and not is_protected((current / name).relative_to(self.ws.root).parts)
            )
            if depth >= max_depth:
                dirs[:] = []
            for name in sorted(files):
                candidate = current / name
                if candidate.is_symlink():
                    continue
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(self.ws.root):
                    continue
                rel_parts = resolved.relative_to(self.ws.root).parts
                if is_protected(rel_parts):
                    continue
                found.append(candidate)
                if len(found) >= max_files:
                    truncated = True
                    return found, truncated
        return found, truncated

    # -- parsing --------------------------------------------------------------
    def _python_parse(self, text: str, rel: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            symbols = self._regex_symbols(text, rel, "python")
            imports = self._generic_imports(text, "python")
            return symbols, imports, "regex-fallback"
        symbols: list[dict[str, Any]] = []
        imports: list[dict[str, Any]] = []

        def add_symbol(name: str, kind: str, node: ast.AST, container: str | None) -> None:
            symbols.append(
                {
                    "name": name,
                    "kind": kind,
                    "line": getattr(node, "lineno", 1),
                    "column": getattr(node, "col_offset", 0) + 1,
                    "container": container,
                    "language": "python",
                    "source": "python-ast",
                }
            )

        def visit(body: list[ast.stmt], container: str | None = None) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    add_symbol(node.name, "class", node, container)
                    visit(node.body, node.name)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add_symbol(node.name, "method" if container else "function", node, container)
                    visit(node.body, node.name)
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            add_symbol(target.id, "variable", node, container)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    add_symbol(node.target.id, "variable", node, container)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imports.append(
                                {
                                    "module": alias.name,
                                    "line": node.lineno,
                                    "kind": "import",
                                    "source": "python-ast",
                                }
                            )
                    else:
                        base = "." * int(node.level or 0) + (node.module or "")
                        seen_modules: set[str] = set()
                        for alias in node.names:
                            if node.module:
                                module = base
                            else:
                                module = base + alias.name
                            if module in seen_modules:
                                continue
                            seen_modules.add(module)
                            imports.append(
                                {
                                    "module": module,
                                    "line": node.lineno,
                                    "kind": "from",
                                    "source": "python-ast",
                                }
                            )
                else:
                    for child in getattr(node, "body", []) or []:
                        if isinstance(child, ast.stmt):
                            visit([child], container)

        visit(tree.body)
        return symbols, imports, "python-ast"

    def _regex_symbols(self, text: str, rel: str, language: str) -> list[dict[str, Any]]:
        patterns: list[tuple[str, str]] = []
        if language in {"javascript", "typescript"}:
            patterns = [
                ("class", r"\bclass\s+([A-Za-z_$][\w$]*)"),
                ("function", r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("),
                ("variable", r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*="),
                ("interface", r"\binterface\s+([A-Za-z_$][\w$]*)"),
                ("type", r"\btype\s+([A-Za-z_$][\w$]*)\s*="),
                ("enum", r"\benum\s+([A-Za-z_$][\w$]*)"),
                ("function", r"^\s*(?:export\s+)?(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{"),
            ]
        elif language == "go":
            patterns = [
                ("method", r"\bfunc\s+\([^)]*\)\s*([A-Za-z_]\w*)\s*\("),
                ("function", r"\bfunc\s+([A-Za-z_]\w*)\s*\("),
                ("type", r"\btype\s+([A-Za-z_]\w*)\b"),
                ("variable", r"\b(?:var|const)\s+([A-Za-z_]\w*)\b"),
            ]
        elif language == "rust":
            patterns = [
                ("function", r"\b(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),
                ("struct", r"\b(?:pub\s+)?struct\s+([A-Za-z_]\w*)"),
                ("enum", r"\b(?:pub\s+)?enum\s+([A-Za-z_]\w*)"),
                ("trait", r"\b(?:pub\s+)?trait\s+([A-Za-z_]\w*)"),
                ("impl", r"\bimpl(?:<[^>]*>)?\s+([A-Za-z_]\w*)"),
                ("macro", r"\bmacro_rules!\s+([A-Za-z_]\w*)"),
                ("constant", r"\b(?:const|static)\s+([A-Za-z_]\w*)"),
            ]
        elif language in {"c", "cpp"}:
            patterns = [
                ("class", r"\b(?:class|struct|union)\s+([A-Za-z_]\w*)"),
                ("enum", r"\benum\s+(?:class\s+)?([A-Za-z_]\w*)"),
                ("macro", r"^\s*#\s*define\s+([A-Za-z_]\w*)"),
            ]
        elif language in {"java", "kotlin", "csharp", "scala", "groovy", "dart"}:
            patterns = [
                ("class", r"\b(?:class|interface|enum|record|object|mixin)\s+([A-Za-z_]\w*)"),
                ("method", r"^\s*(?:public|private|protected|internal|static|virtual|override|final|suspend|async|\s)*[\w<>\[\],.?]+\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*\{"),
            ]
        elif language == "ruby":
            patterns = [
                ("class", r"^\s*class\s+([A-Za-z_]\w*)"),
                ("module", r"^\s*module\s+([A-Za-z_]\w*)"),
                ("method", r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[!?=]?)"),
            ]
        elif language == "php":
            patterns = [
                ("class", r"\b(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)"),
                ("function", r"\bfunction\s+([A-Za-z_]\w*)\s*\("),
            ]
        else:
            patterns = [
                ("class", r"\b(?:class|struct|interface|trait|module)\s+([A-Za-z_]\w*)"),
                ("function", r"\b(?:def|fn|func|function)\s+([A-Za-z_]\w*)"),
            ]
        symbols: list[dict[str, Any]] = []
        seen: set[tuple[str, int, int, str]] = set()
        for kind, pattern_text in patterns:
            try:
                compiled = re.compile(pattern_text, re.MULTILINE)
            except re.error:
                continue
            for match in compiled.finditer(text):
                name = match.group(1)
                line, column = _line_at(text, match.start())
                key = (name, line, column, kind)
                if key in seen:
                    continue
                seen.add(key)
                symbols.append(
                    {
                        "name": name,
                        "kind": kind,
                        "line": line,
                        "column": column,
                        "language": language,
                        "source": "regex",
                    }
                )
        return symbols

    def _generic_imports(self, text: str, language: str) -> list[dict[str, Any]]:
        imports: list[dict[str, Any]] = []
        if language == "python":
            for match in re.finditer(r"^\s*(?:from\s+([.\w]+)\s+import|import\s+([\w.,\s]+))", text, re.M):
                module = (match.group(1) or match.group(2) or "").strip()
                line, _ = _line_at(text, match.start())
                imports.append({"module": module.split(",")[0].strip(), "line": line, "kind": "regex", "source": "regex"})
            return imports
        if language in {"javascript", "typescript"}:
            patterns = [
                r"""\bimport\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]""",
                r"""\brequire\s*\(\s*['"]([^'"]+)['"]\s*\)""",
                r"""\bexport\s+[^'"]*?\s+from\s+['"]([^'"]+)['"]""",
                r"""\bimport\s*\(\s*['"]([^'"]+)['"]\s*\)""",
            ]
            seen: set[tuple[str, int]] = set()
            for pattern in patterns:
                for match in re.finditer(pattern, text):
                    module = match.group(1)
                    line, _ = _line_at(text, match.start())
                    if (module, line) in seen:
                        continue
                    seen.add((module, line))
                    imports.append({"module": module, "line": line, "kind": "import", "source": "regex"})
            imports.sort(key=lambda item: item["line"])
            return imports
        if language == "rust":
            for match in re.finditer(r"^\s*(?:pub\s+)?use\s+([^;]+);", text, re.M):
                module = match.group(1).strip()
                line, _ = _line_at(text, match.start())
                imports.append({"module": module, "line": line, "kind": "use", "source": "regex"})
            for match in re.finditer(r"^\s*(?:pub\s+)?mod\s+([A-Za-z_]\w*)\s*;", text, re.M):
                module = match.group(1)
                line, _ = _line_at(text, match.start())
                imports.append({"module": module, "line": line, "kind": "mod", "source": "regex"})
            return imports
        if language == "go":
            # Block imports.
            for match in re.finditer(r"import\s*\((.*?)\)", text, re.S):
                block = match.group(1)
                block_offset = match.start(1)
                for item in re.finditer(r"""(?:[A-Za-z_.]\w*\s+)?"([^"]+)" """.strip(), block):
                    module = item.group(1)
                    line, _ = _line_at(text, block_offset + item.start())
                    imports.append({"module": module, "line": line, "kind": "import", "source": "regex"})
            for match in re.finditer(r'^\s*import\s+(?:[A-Za-z_.]\w*\s+)?"([^"]+)"', text, re.M):
                module = match.group(1)
                line, _ = _line_at(text, match.start())
                if not any(entry["module"] == module and entry["line"] == line for entry in imports):
                    imports.append({"module": module, "line": line, "kind": "import", "source": "regex"})
            imports.sort(key=lambda item: item["line"])
            return imports
        return imports

    def _extract_file(self, candidate: Path) -> dict[str, Any] | None:
        try:
            stat_result = candidate.stat()
        except OSError:
            return None
        if not candidate.is_file() or candidate.is_symlink():
            return None
        rel = self._rel(candidate)
        language = _language_for(candidate)
        record: dict[str, Any] = {
            "path": rel,
            "size": stat_result.st_size,
            "mtime_ns": stat_result.st_mtime_ns,
            "sha256": None,
            "language": language,
            "indexed": False,
            "source": "metadata-only",
            "symbols": [],
            "imports": [],
        }
        if stat_result.st_size > MAX_INDEX_FILE_BYTES:
            record["skipped_reason"] = "file exceeds index byte limit"
            try:
                record["sha256"] = _sha256_file(candidate)
            except OSError:
                pass
            return record
        try:
            raw = candidate.read_bytes()
        except OSError:
            return None
        record["sha256"] = _sha256_bytes(raw)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            record["skipped_reason"] = "not UTF-8 text"
            return record
        record["indexed"] = True
        record["lines"] = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        if language == "python":
            symbols, imports, source = self._python_parse(text, rel)
        elif language in {"javascript", "typescript", "go", "rust"}:
            symbols = self._regex_symbols(text, rel, language)
            imports = self._generic_imports(text, language)
            source = "regex"
        elif language is not None:
            symbols = self._regex_symbols(text, rel, language)
            imports = []
            source = "regex"
        else:
            symbols, imports, source = [], [], "unparsed"
        record["symbols"] = symbols
        record["imports"] = imports
        record["source"] = source
        return record

    def _resolve_import(self, source_rel: str, module: str, known_files: set[str]) -> str | None:
        source_path = Path(source_rel)
        language = _language_for(source_path)
        candidates: list[str] = []
        if language == "python":
            if module.startswith("."):
                dots = len(module) - len(module.lstrip("."))
                rest = module[dots:]
                base = source_path.parent
                for _ in range(max(0, dots - 1)):
                    base = base.parent
                if rest:
                    parts = rest.split(".")
                    stem = (base / Path(*parts)).as_posix()
                    candidates.extend([f"{stem}.py", f"{stem}/__init__.py"])
                else:
                    stem = base.as_posix()
                    candidates.append(f"{stem}/__init__.py")
            else:
                parts = module.split(".")
                stem = "/".join(parts)
                for base in (".", source_path.parent.as_posix()):
                    prefix = "" if base in {"", "."} else base.rstrip("/") + "/"
                    candidates.extend([f"{prefix}{stem}.py", f"{prefix}{stem}/__init__.py"])
                    candidates.append(f"{prefix}{parts[-1]}.py")
        elif language in {"javascript", "typescript"}:
            if module.startswith("."):
                base = (source_path.parent / module).as_posix()
                # Normalize simple ../ segments without leaving the workspace.
                base = os.path.normpath(base)
                if base.startswith(".."):
                    return None
                for ext in ("", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".json"):
                    candidates.append(base + ext)
                    if not Path(base).suffix:
                        candidates.append(base + "/index" + ext)
            elif module.startswith("@/") or module.startswith("~/"):
                base = module[2:]
                for ext in (".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js"):
                    candidates.append(base + ext)
        elif language == "rust":
            clean = module.split("{", 1)[0]
            for prefix in ("crate::", "super::", "self::"):
                if clean.startswith(prefix):
                    clean = clean[len(prefix) :]
            last = clean.split("::")[-1] if clean else module
            base = source_path.parent.as_posix()
            if module == last and not "::" in module:
                # mod name; lives beside the file or in a module directory.
                candidates.extend(
                    [
                        (source_path.parent / f"{last}.rs").as_posix(),
                        (source_path.parent / last / "mod.rs").as_posix(),
                    ]
                )
            else:
                branch = source_path.parent / clean.replace("::", "/")
                candidates.extend(
                    [
                        os.path.normpath((branch.with_suffix(".rs")).as_posix()),
                        os.path.normpath((branch / "mod.rs").as_posix()),
                    ]
                )
            candidates.append((Path(base) / f"{last}.rs").as_posix())
        elif language == "go":
            suffix = module.strip('"')
            for known in known_files:
                if known.endswith(".go") and known.rsplit("/", 1)[0].endswith(suffix):
                    return known
            return None
        for candidate in candidates:
            normalized = os.path.normpath(candidate).replace("\\", "/")
            if normalized.startswith("../") or normalized.startswith("/"):
                continue
            if normalized in known_files:
                return normalized
        return None

    def _project_list(self) -> list[dict[str, Any]]:
        try:
            from .adapters import AdapterRegistry

            return [project.to_dict() for project in AdapterRegistry(self.ws.root).detect_projects()]
        except Exception as exc:  # noqa: BLE001 - discovery is best-effort and labeled
            return [{"error": f"{type(exc).__name__}: {str(exc)[:200]}"}]

    # -- index ----------------------------------------------------------------
    def index(self, rebuild: bool = False) -> dict[str, Any]:
        self.ws._require_live("ide_index", write=False)
        with self._index_lock:
            previous = None if rebuild else self._load_index()
            old_files = previous.get("files", {}) if isinstance(previous, dict) else {}
            candidates, file_truncated = self._iter_files(self.ws.root, max_files=MAX_INDEX_FILES)
            limits_hit: list[str] = []
            if file_truncated:
                limits_hit.append(f"files:{MAX_INDEX_FILES}")
            files: dict[str, Any] = {}
            total_bytes = 0
            reused = 0
            updated = 0
            skipped = 0
            truncated = file_truncated
            for candidate in candidates:
                try:
                    stat_result = candidate.stat()
                except OSError:
                    continue
                rel = self._rel(candidate)
                cached = old_files.get(rel)
                if (
                    not rebuild
                    and isinstance(cached, dict)
                    and cached.get("size") == stat_result.st_size
                    and cached.get("mtime_ns") == stat_result.st_mtime_ns
                    and cached.get("indexed") is not None
                ):
                    files[rel] = cached
                    reused += 1
                    if cached.get("indexed"):
                        total_bytes += int(cached.get("size") or 0)
                    if total_bytes > MAX_INDEX_TOTAL_BYTES:
                        limits_hit.append(f"total_bytes:{MAX_INDEX_TOTAL_BYTES}")
                        truncated = True
                        break
                    continue
                if total_bytes + stat_result.st_size > MAX_INDEX_TOTAL_BYTES:
                    limits_hit.append(f"total_bytes:{MAX_INDEX_TOTAL_BYTES}")
                    truncated = True
                    break
                record = self._extract_file(candidate)
                if record is None:
                    skipped += 1
                    continue
                files[rel] = record
                updated += 1
                total_bytes += int(record.get("size") or 0)
            known = set(files)
            edges: list[dict[str, Any]] = []
            graph: dict[str, list[str]] = {}
            for rel, record in sorted(files.items()):
                if not record.get("indexed"):
                    continue
                internal: list[str] = []
                for entry in record.get("imports", []):
                    module = str(entry.get("module") or "")
                    target = self._resolve_import(rel, module, known)
                    edges.append(
                        {
                            "from": rel,
                            "module": module,
                            "line": entry.get("line"),
                            "to": target,
                            "resolved": target is not None,
                            "source": entry.get("source", "unknown"),
                        }
                    )
                    if target and target not in internal:
                        internal.append(target)
                graph[rel] = internal
            removed = len([rel for rel in old_files if rel not in files and not rebuild])
            generated_at = utc_now()
            result = {
                "version": INDEX_VERSION,
                "workspace_root": str(self.ws.root),
                "generated_at": generated_at,
                "rebuilt": bool(rebuild or previous is None),
                "incremental": bool(previous is not None and not rebuild),
                "files": files,
                "count": len(files),
                "indexed_files": sum(1 for record in files.values() if record.get("indexed")),
                "skipped_files": skipped,
                "reused_files": reused,
                "updated_files": updated,
                "removed_files": removed,
                "edges": edges,
                "graph": graph,
                "projects": self._project_list(),
                "limits": {
                    "max_files": MAX_INDEX_FILES,
                    "max_file_bytes": MAX_INDEX_FILE_BYTES,
                    "max_total_bytes": MAX_INDEX_TOTAL_BYTES,
                    "max_depth": MAX_INDEX_DEPTH,
                    "limits_hit": sorted(set(limits_hit)),
                },
                "bytes_indexed": total_bytes,
                "truncated": truncated,
                "sources": {
                    "symbols": "python-ast for Python; regex for other languages",
                    "imports": "python-ast for Python; regex for JS/TS/Rust/Go",
                    "resolution": "static path resolution; unresolved imports are labeled resolved=false",
                },
            }
            self._save_index(result)
        self.ws._audit(
            "ide_index",
            "ALLOW",
            {"count": result["count"], "indexed": result["indexed_files"], "reused": reused, "updated": updated},
        )
        # Return a compact response without the full files map (bounded output).
        return {
            key: value
            for key, value in result.items()
            if key not in {"files", "edges", "graph"}
        } | {
            "file_count": result["count"],
            "edge_count": len(edges),
            "files": [
                {
                    "path": rel,
                    "size": record.get("size"),
                    "sha256": record.get("sha256"),
                    "language": record.get("language"),
                    "indexed": bool(record.get("indexed")),
                    "source": record.get("source"),
                    "skipped_reason": record.get("skipped_reason"),
                }
                for rel, record in sorted(files.items())
            ][:200],
            "files_truncated": len(files) > 200,
            "graph_summary": {
                rel: targets for rel, targets in sorted(graph.items()) if targets
            },
        }

    def _ensure_index(self) -> dict[str, Any]:
        """Incrementally refresh the persisted index and return its raw form."""
        with self._index_lock:
            self.index(rebuild=False)
            loaded = self._load_index()
        if loaded is None:
            raise BridgeError("code index is unavailable", "INDEX_UNAVAILABLE")
        return loaded

    # -- retrieval ------------------------------------------------------------
    def retrieve(
        self,
        query: str,
        path: str | None = None,
        max_files: int = 8,
        max_chars: int = 16_000,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_retrieve", write=False)
        if not isinstance(query, str) or not query.strip():
            raise BridgeError("query must be a non-empty string", "INVALID_ARGUMENT")
        file_limit = _clamp(max_files, 1, MAX_RETRIEVE_FILES, 8)
        char_limit = _clamp(max_chars, 500, MAX_CHARS_LIMIT, 16_000)
        base = self.ws.resolve(path)
        index = self._ensure_index()
        files = index.get("files", {})
        tokens = [token.lower() for token in _WORD_RE.findall(query) if len(token) >= 2]
        if not tokens:
            tokens = [query.strip().lower()]
        start_index = 0
        if cursor is not None:
            match = re.fullmatch(r"file:(\d+)", str(cursor))
            if not match:
                raise BridgeError("cursor must look like file:<n>", "INVALID_ARGUMENT")
            start_index = int(match.group(1))
        scored: list[tuple[float, str, list[int]]] = []
        base_rel = self._rel(base) if base.is_dir() else self._rel(base)
        for rel, record in sorted(files.items()):
            if not record.get("indexed"):
                continue
            if base.is_file() and rel != base_rel:
                continue
            if base.is_dir() and base_rel != "." and not rel.startswith(base_rel.rstrip("/") + "/"):
                continue
            target = self.ws.root / rel
            try:
                resolved = target.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(self.ws.root) or is_protected(resolved.relative_to(self.ws.root).parts):
                continue
            text = _read_text(target)
            if text is None:
                continue
            lowered = text.lower()
            lines = text.splitlines()
            match_lines: list[int] = []
            score = 0.0
            for token in tokens:
                if token in rel.lower():
                    score += 8.0
                if token in Path(rel).stem.lower():
                    score += 6.0
                for symbol in record.get("symbols", []):
                    if token in str(symbol.get("name", "")).lower():
                        score += 4.0
                for index_line, line in enumerate(lines, 1):
                    if token in line.lower():
                        score += 1.0
                        if len(match_lines) < 8 and index_line not in match_lines:
                            match_lines.append(index_line)
            if score <= 0 or not match_lines:
                continue
            scored.append((score, rel, sorted(match_lines)))
        scored.sort(key=lambda item: (-item[0], item[1]))
        selected = scored[start_index : start_index + file_limit]
        chunks: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for score, rel, match_lines in selected:
            target = self.ws.root / rel
            text = _read_text(target)
            if text is None:
                continue
            lines = text.splitlines()
            record = files.get(rel, {})
            language = record.get("language")
            context_radius = 3
            first_line = max(1, match_lines[0] - context_radius)
            last_line = min(len(lines), match_lines[-1] + context_radius)
            # Keep chunks bounded; expand from the first matching line.
            chosen_lines: list[str] = []
            start_line = first_line
            partial_line = False
            for line_no in range(first_line, last_line + 1):
                candidate = lines[line_no - 1]
                used_for_lines = sum(len(item.encode("utf-8")) + 1 for item in chosen_lines)
                remaining_for_line = char_limit - used - used_for_lines
                candidate_bytes = candidate.encode("utf-8")
                if len(candidate_bytes) + 1 > remaining_for_line:
                    if not chosen_lines and remaining_for_line > 0:
                        part = _trim_utf8(candidate_bytes[:remaining_for_line]).decode("utf-8")
                        if part:
                            chosen_lines.append(part)
                            partial_line = True
                    truncated = True
                    break
                chosen_lines.append(candidate)
            if not chosen_lines:
                truncated = True
                break
            content = "\n".join(chosen_lines)
            if not partial_line and (last_line > start_line or text.endswith("\n")):
                content += "\n"
            raw_content = content.encode("utf-8")
            remaining = char_limit - used
            if len(raw_content) > remaining:
                raw_content = _trim_utf8(raw_content[:remaining])
                content = raw_content.decode("utf-8", "ignore")
                truncated = True
            used += len(raw_content)
            end_line = start_line + len(chosen_lines) - 1
            chunks.append(
                {
                    "path": rel,
                    "start_line": start_line,
                    "end_line": end_line,
                    "content": content,
                    "sha256": record.get("sha256"),
                    "language": language,
                    "score": round(score, 2),
                    "match_lines": match_lines,
                    "source": "indexed-text-search",
                }
            )
            if used >= char_limit:
                truncated = True
                break
        next_index = start_index + len(selected)
        has_more = next_index < len(scored)
        result = {
            "query": query,
            "path": self._rel(base),
            "chunks": chunks,
            "count": len(chunks),
            "max_files": file_limit,
            "max_chars": char_limit,
            "chars_used": used,
            "candidate_files": len(scored),
            "truncated": truncated,
            "has_more": has_more,
            "next_cursor": f"file:{next_index}" if has_more else None,
            "encoding": "utf-8",
            "observed_at": utc_now(),
        }
        self.ws._audit(
            "ide_retrieve",
            "ALLOW",
            {"query": query[:120], "path": result["path"], "count": len(chunks), "truncated": truncated},
        )
        return result

    # -- definitions ----------------------------------------------------------
    def definitions(
        self,
        name: str,
        path: str | None = None,
        language: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_definitions", write=False)
        if not isinstance(name, str) or not name.strip():
            raise BridgeError("name must be a non-empty string", "INVALID_ARGUMENT")
        result_limit = _clamp(limit, 1, MAX_DEFINITION_RESULTS, 100)
        base = self.ws.resolve(path)
        index = self._ensure_index()
        base_rel = self._rel(base)
        language_filter = language.strip().lower() if isinstance(language, str) and language.strip() else None
        wanted = name.strip().lower()
        results: list[dict[str, Any]] = []
        truncated = False
        for rel, record in sorted(index.get("files", {}).items()):
            if base.is_file() and rel != base_rel:
                continue
            if base.is_dir() and base_rel != "." and not rel.startswith(base_rel.rstrip("/") + "/"):
                continue
            if language_filter and str(record.get("language") or "").lower() != language_filter:
                continue
            for symbol in record.get("symbols", []):
                symbol_name = str(symbol.get("name") or "")
                if wanted not in symbol_name.lower():
                    continue
                results.append(
                    {
                        "name": symbol_name,
                        "kind": symbol.get("kind"),
                        "path": rel,
                        "line": symbol.get("line"),
                        "column": symbol.get("column"),
                        "container": symbol.get("container"),
                        "language": record.get("language"),
                        "source": symbol.get("source", record.get("source", "static")),
                        "file_sha256": record.get("sha256"),
                    }
                )
                if len(results) >= result_limit:
                    truncated = True
                    break
            if truncated:
                break
        results.sort(key=lambda item: (item["path"], int(item.get("line") or 0), int(item.get("column") or 0)))
        output = {
            "name": name,
            "path": base_rel,
            "language": language_filter,
            "definitions": results,
            "count": len(results),
            "truncated": truncated,
            "source": "static-index",
            "observed_at": utc_now(),
        }
        self.ws._audit(
            "ide_definitions",
            "ALLOW",
            {"name": name, "path": base_rel, "count": len(results), "truncated": truncated},
        )
        return output

    # -- references -----------------------------------------------------------
    def references(
        self,
        name: str,
        path: str | None = None,
        limit: int = 200,
        context_lines: int = 1,
        language: str | None = None,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_references", write=False)
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", name):
            raise BridgeError("name must be an identifier", "INVALID_ARGUMENT")
        result_limit = _clamp(limit, 1, MAX_REFERENCE_RESULTS, 200)
        ctx = _clamp(context_lines, 0, 3, 1)
        base = self.ws.resolve(path)
        index = self._ensure_index()
        files = index.get("files", {})
        base_rel = self._rel(base)
        language_filter = language.strip().lower() if isinstance(language, str) and language.strip() else None
        pattern = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])")
        candidates, walk_truncated = self._iter_files(base, max_files=MAX_REFERENCE_FILES)
        results: list[dict[str, Any]] = []
        files_scanned = 0
        bytes_scanned = 0
        truncated = walk_truncated
        for candidate in candidates:
            if len(results) >= result_limit:
                truncated = True
                break
            rel = self._rel(candidate)
            record = files.get(rel)
            if record is not None and not record.get("indexed"):
                continue
            if language_filter:
                detected = record.get("language") if record else _language_for(candidate)
                if detected != language_filter:
                    continue
            try:
                size = candidate.stat().st_size
            except OSError:
                continue
            if size > MAX_REFERENCE_FILE_BYTES:
                truncated = True
                continue
            if bytes_scanned + size > MAX_REFERENCE_TOTAL_BYTES:
                truncated = True
                break
            try:
                raw = candidate.read_bytes()
            except OSError:
                continue
            bytes_scanned += len(raw)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            files_scanned += 1
            lines = text.splitlines()
            definition_lines: dict[str, set[int]] = {}
            for record_entry in [record] if record else []:
                for symbol in record_entry.get("symbols", []):
                    if str(symbol.get("name")) == name:
                        definition_lines.setdefault(rel, set()).add(int(symbol.get("line") or 0))
            definition_line_set = definition_lines.get(rel, set())
            for line_no, line in enumerate(lines, 1):
                line_matches = list(pattern.finditer(line))
                for match in line_matches:
                    if len(results) >= result_limit:
                        truncated = True
                        break
                    is_definition = line_no in definition_line_set
                    if is_definition:
                        continue
                    entry: dict[str, Any] = {
                        "path": rel,
                        "line": line_no,
                        "column": match.start() + 1,
                        "text": line[:500],
                        "is_definition": False,
                        "source": "regex-heuristic",
                    }
                    if ctx:
                        entry["context_before"] = lines[max(0, line_no - 1 - ctx) : line_no - 1]
                        entry["context_after"] = lines[line_no : line_no + ctx]
                    results.append(entry)
                if len(results) >= result_limit:
                    truncated = True
                    break
        output = {
            "name": name,
            "path": base_rel,
            "language": language_filter,
            "references": results,
            "count": len(results),
            "truncated": truncated,
            "files_scanned": files_scanned,
            "bytes_scanned": bytes_scanned,
            "source": "regex-heuristic",
            "note": "References are static text matches with definition lines excluded where detectable; dynamic dispatch is not resolved.",
            "observed_at": utc_now(),
        }
        self.ws._audit(
            "ide_references",
            "ALLOW",
            {"name": name, "path": base_rel, "count": len(results), "truncated": truncated},
        )
        return output

    # -- implementations ------------------------------------------------------
    def implementations(
        self, name: str, limit: int = 100, path: str | None = None
    ) -> dict[str, Any]:
        self.ws._require_live("ide_implementations", write=False)
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", name):
            raise BridgeError("name must be an identifier", "INVALID_ARGUMENT")
        result_limit = _clamp(limit, 1, MAX_DEFINITION_RESULTS, 100)
        base = self.ws.resolve(path)
        index = self._ensure_index()
        base_rel = self._rel(base)
        escaped = re.escape(name)
        patterns: list[tuple[str, str, str]] = [
            ("python", "subclass", rf"^\s*class\s+([A-Za-z_]\w*)\s*\([^)]*\b{escaped}\b[^)]*\)"),
            ("python", "method-override", rf"^\s*(?:async\s+)?def\s+{escaped}\s*\("),
            ("javascript", "extends", rf"\bclass\s+([A-Za-z_$][\w$]*)\s+(?:extends|implements)\s+[^{{]*\b{escaped}\b"),
            ("typescript", "implements", rf"\bclass\s+([A-Za-z_$][\w$]*)\s+(?:extends|implements)\s+[^{{]*\b{escaped}\b"),
            ("javascript", "function", rf"\bfunction\s+{escaped}\s*\("),
            ("typescript", "function", rf"\bfunction\s+{escaped}\s*\("),
            ("rust", "impl", rf"\bimpl(?:<[^>]*>)?\s+(?:[\w:<>, ]+\s+for\s+)?{escaped}\b"),
            ("rust", "fn", rf"\bfn\s+{escaped}\s*\("),
            ("go", "method", rf"\bfunc\s+\([^)]*\)\s*{escaped}\s*\("),
            ("java", "subclass", rf"\bclass\s+([A-Za-z_]\w*)\s+(?:extends|implements)[^{{]*\b{escaped}\b"),
            ("kotlin", "subclass", rf"\bclass\s+([A-Za-z_]\w*)\s*:[^{{]*\b{escaped}\b"),
            ("csharp", "subclass", rf"\bclass\s+([A-Za-z_]\w*)\s*:[^{{]*\b{escaped}\b"),
            ("dart", "subclass", rf"\bclass\s+([A-Za-z_]\w*)\s+(?:extends|implements|with)[^{{]*\b{escaped}\b"),
            ("php", "subclass", rf"\bclass\s+([A-Za-z_]\w*)\s+(?:extends|implements)[^{{]*\b{escaped}\b"),
            ("ruby", "subclass", rf"\bclass\s+([A-Za-z_]\w*)\s*<\s*{escaped}\b"),
        ]
        results: list[dict[str, Any]] = []
        truncated = False
        for rel, record in sorted(index.get("files", {}).items()):
            if base.is_file() and rel != base_rel:
                continue
            if base.is_dir() and base_rel != "." and not rel.startswith(base_rel.rstrip("/") + "/"):
                continue
            if not record.get("indexed"):
                continue
            language = str(record.get("language") or "")
            applicable = [item for item in patterns if item[0] == language]
            if not applicable:
                continue
            target = self.ws.root / rel
            text = _read_text(target)
            if text is None:
                continue
            for _lang, kind, pattern_text in applicable:
                if kind == "method-override" and language == "python":
                    # Only report methods when the file also contains a class marker
                    # or the method name is not the requested class name.
                    if name[:1].isupper():
                        continue
                try:
                    compiled = re.compile(pattern_text, re.MULTILINE)
                except re.error:
                    continue
                for match in compiled.finditer(text):
                    line, column = _line_at(text, match.start())
                    symbol = match.group(1) if match.groups() else name
                    results.append(
                        {
                            "name": symbol,
                            "implements": name,
                            "kind": kind,
                            "path": rel,
                            "line": line,
                            "column": column,
                            "language": language,
                            "source": "regex-heuristic",
                            "file_sha256": record.get("sha256"),
                        }
                    )
                    if len(results) >= result_limit:
                        truncated = True
                        break
                if truncated:
                    break
            if truncated:
                break
        results.sort(key=lambda item: (item["path"], int(item.get("line") or 0)))
        output = {
            "name": name,
            "path": base_rel,
            "implementations": results,
            "count": len(results),
            "truncated": truncated,
            "source": "regex-heuristic",
            "note": "Implementations are heuristic structural matches, not language-server type analysis.",
            "observed_at": utc_now(),
        }
        self.ws._audit(
            "ide_implementations",
            "ALLOW",
            {"name": name, "path": base_rel, "count": len(results), "truncated": truncated},
        )
        return output

    # -- dependency graph -----------------------------------------------------
    def dependencies(self, path: str | None = None) -> dict[str, Any]:
        self.ws._require_live("ide_dependencies", write=False)
        base = self.ws.resolve(path)
        index = self._ensure_index()
        base_rel = self._rel(base)
        files = index.get("files", {})
        edges = [
            edge
            for edge in index.get("edges", [])
            if base_rel == "."
            or edge.get("from") == base_rel
            or str(edge.get("from", "")).startswith(base_rel.rstrip("/") + "/")
        ]
        file_imports: dict[str, list[dict[str, Any]]] = {}
        internal_graph: dict[str, list[str]] = {}
        for rel, record in sorted(files.items()):
            if base_rel != "." and not (rel == base_rel or rel.startswith(base_rel.rstrip("/") + "/")):
                continue
            if record.get("indexed") and record.get("language"):
                file_imports[rel] = list(record.get("imports", []))
            targets = [
                edge["to"]
                for edge in edges
                if edge.get("from") == rel and edge.get("to")
            ]
            if targets:
                internal_graph[rel] = sorted(set(targets))
        unresolved = sorted(
            {
                f"{edge['from']}:{edge['module']}"
                for edge in edges
                if not edge.get("resolved")
            }
        )
        projects = index.get("projects", [])
        if base_rel != ".":
            projects = [
                project
                for project in projects
                if isinstance(project, dict)
                and (
                    project.get("path") == base_rel
                    or str(project.get("path", "")).startswith(base_rel.rstrip("/") + "/")
                )
            ]
        output = {
            "path": base_rel,
            "projects": projects,
            "files": len(file_imports),
            "imports": file_imports,
            "internal_graph": internal_graph,
            "edges": edges[:5_000],
            "unresolved": unresolved[:500],
            "unresolved_truncated": len(unresolved) > 500,
            "source": "static-import-index",
            "note": "Module edges are statically resolved paths; external packages remain unresolved and are listed by name.",
            "observed_at": utc_now(),
        }
        self.ws._audit(
            "ide_dependencies",
            "ALLOW",
            {"path": base_rel, "files": len(file_imports), "edges": len(edges)},
        )
        return output


__all__ = ["IntelligenceService"]
