"""Code navigation, diagnostics, and safe multi-file editing for the bridge.

All operations are local and bounded. Reads use the workspace path policy and
skip protected files; edits are previewed first, require the normal write scope
and approval, reject stale snapshots, write atomically, and keep an undo record
for bridge-owned changes. Optional language-server integration is configured
only by the operator through the BRIDGE_LSP_SERVERS environment variable.
"""

from __future__ import annotations

import ast
import base64
import difflib
import fnmatch
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .contracts import Diagnostic
from .sandbox import prepare_command
from .workspace import (
    MAX_WRITE_BYTES,
    SKIP_DIRS,
    BridgeError,
    Workspace,
    is_protected,
    utc_now,
)

MAX_SEARCH_RESULTS = 500
MAX_SEARCH_FILE_BYTES = 512 * 1024
MAX_SEARCH_TOTAL_BYTES = 8 * 1024 * 1024
MAX_SEARCH_FILES = 5000
MAX_SYMBOL_RESULTS = 1000
MAX_PREVIEW_FILES = 50
MAX_PREVIEWS_CACHED = 50
MAX_DIFF_CHARS = 20_000
TOTAL_DIFF_CHARS = 80_000
MAX_LSP_MESSAGE_BYTES = 4 * 1024 * 1024
DEFAULT_LSP_TIMEOUT = 5.0
DEFAULT_LSP_IDLE_SECONDS = 60.0
DEFAULT_LSP_MAX_SESSIONS = 4
MAX_SYMBOL_CACHE_FILES = 2000
MAX_LSP_NOTIFICATIONS = 200

EXT_LANGUAGE = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".scala": "scala",
    ".groovy": "groovy",
    ".cs": "csharp",
    ".fs": "fsharp",
    ".vb": "vbnet",
    ".rb": "ruby",
    ".php": "php",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".dart": "dart",
    ".swift": "swift",
    ".lua": "lua",
    ".pl": "perl",
    ".pm": "perl",
    ".r": "r",
    ".R": "r",
    ".jl": "julia",
    ".ex": "elixir",
    ".exs": "elixir",
    ".erl": "erlang",
    ".hs": "haskell",
    ".ml": "ocaml",
    ".json": "json",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "scss",
    ".sql": "sql",
    ".ps1": "powershell",
    ".f90": "fortran",
    ".f": "fortran",
    ".cob": "cobol",
    ".cbl": "cobol",
    ".lisp": "lisp",
    ".lsp": "lisp",
    ".clj": "clojure",
}

LSP_LANGUAGE_IDS = {
    "python": "python",
    "javascript": "javascript",
    "typescript": "typescript",
    "json": "json",
    "go": "go",
    "rust": "rust",
    "c": "c",
    "cpp": "cpp",
    "java": "java",
    "kotlin": "kotlin",
    "scala": "scala",
    "groovy": "groovy",
    "csharp": "csharp",
    "fsharp": "fsharp",
    "vbnet": "vb",
    "ruby": "ruby",
    "php": "php",
    "bash": "shellscript",
    "dart": "dart",
    "swift": "swift",
    "lua": "lua",
    "perl": "perl",
    "r": "r",
    "julia": "julia",
    "elixir": "elixir",
    "erlang": "erlang",
    "haskell": "haskell",
    "ocaml": "ocaml",
    "html": "html",
    "css": "css",
    "scss": "scss",
    "sql": "sql",
    "powershell": "powershell",
}

LSP_SYMBOL_KINDS = {
    1: "file",
    2: "module",
    3: "namespace",
    4: "package",
    5: "class",
    6: "method",
    7: "property",
    8: "field",
    9: "constructor",
    10: "enum",
    11: "interface",
    12: "function",
    13: "variable",
    14: "constant",
    15: "string",
    16: "number",
    17: "boolean",
    18: "array",
    19: "object",
    20: "key",
    21: "null",
    22: "enum_member",
    23: "struct",
    24: "event",
    25: "operator",
    26: "type_parameter",
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _language_for(path: Path, override: str | None = None) -> str | None:
    if override and override.strip():
        return override.strip().lower()
    return EXT_LANGUAGE.get(path.suffix) or EXT_LANGUAGE.get(path.suffix.lower())


def _safe_child_env() -> dict[str, str]:
    keys = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


def _lsp_idle_seconds() -> float:
    try:
        value = float(os.environ.get("BRIDGE_LSP_IDLE_SECONDS", str(DEFAULT_LSP_IDLE_SECONDS)))
    except ValueError:
        value = DEFAULT_LSP_IDLE_SECONDS
    return max(0.05, min(value, 3600.0))


def _lsp_max_sessions() -> int:
    try:
        value = int(os.environ.get("BRIDGE_LSP_MAX_SESSIONS", str(DEFAULT_LSP_MAX_SESSIONS)))
    except (TypeError, ValueError):
        value = DEFAULT_LSP_MAX_SESSIONS
    return max(1, min(value, 16))


def _clamp(value: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = low
    return max(low, min(parsed, high))


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            process.terminate()
        except OSError:
            pass
    try:
        process.wait(timeout=0.8)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd: int | None = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode or 0o644)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


class _LspSession:
    """Tiny bounded LSP client over Content-Length JSON-RPC stdio."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout: float,
        workspace_root: Path | None = None,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.workspace_root = (workspace_root or cwd).resolve()
        self.timeout = timeout
        extra_ro_paths: list[Path] = []
        for part in self.argv:
            candidate = Path(part).expanduser()
            if not candidate.is_absolute():
                candidate = cwd / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_file() and not resolved.is_relative_to(self.workspace_root):
                if resolved not in extra_ro_paths:
                    extra_ro_paths.append(resolved)
        self._sandbox_command = prepare_command(
            self.argv,
            workspace_root=self.workspace_root,
            cwd=cwd,
            write_paths=(),
            env=_safe_child_env(),
            allow_unisolated=False,
            extra_ro_paths=extra_ro_paths,
        )
        try:
            self.proc = subprocess.Popen(  # noqa: S603 - operator-configured argv list
                self._sandbox_command.argv,
                cwd=str(cwd),
                env=self._sandbox_command.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                start_new_session=True,
            )
        except Exception:
            self._sandbox_command.cleanup()
            raise
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._next_id = 0
        self._notifications: list[dict[str, Any]] = []
        self._opened_uris: set[str] = set()
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    @property
    def sandbox_scratch_dir(self) -> Path | None:
        return self._sandbox_command.scratch_dir

    def is_alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    def _remember_notification(self, message: dict[str, Any]) -> None:
        self._notifications.append(message)
        if len(self._notifications) > MAX_LSP_NOTIFICATIONS:
            del self._notifications[: len(self._notifications) - MAX_LSP_NOTIFICATIONS]

    def clear_notifications(self, method: str, predicate: Any) -> None:
        self._notifications = [
            item
            for item in self._notifications
            if not (item.get("method") == method and predicate(item.get("params")))
        ]

    def open_document(self, uri: str, language_id: str, text: str) -> None:
        """Open or refresh one document on this warm session."""
        self.clear_notifications(
            "textDocument/publishDiagnostics",
            lambda params: isinstance(params, dict) and params.get("uri") == uri,
        )
        if uri in self._opened_uris:
            self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            self._opened_uris.discard(uri)
        self.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": language_id,
                    "version": 1,
                    "text": text,
                }
            },
        )
        self._opened_uris.add(uri)

    def _read_loop(self) -> None:
        stdout = self.proc.stdout
        if stdout is None:
            self._inbox.put(None)
            return
        try:
            while True:
                headers: dict[str, str] = {}
                while True:
                    line = stdout.readline()
                    if not line:
                        self._inbox.put(None)
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    key, _, value = line.decode("ascii", "replace").partition(":")
                    headers[key.strip().lower()] = value.strip()
                length = int(headers.get("content-length", "0") or "0")
                if length <= 0 or length > MAX_LSP_MESSAGE_BYTES:
                    self._inbox.put(None)
                    return
                body = stdout.read(length)
                if body is None or len(body) != length:
                    self._inbox.put(None)
                    return
                try:
                    self._inbox.put(json.loads(body.decode("utf-8", "replace")))
                except ValueError:
                    continue
        except (OSError, ValueError):
            self._inbox.put(None)

    def _send(self, payload: dict[str, Any]) -> None:
        if self.proc.stdin is None or self.proc.stdin.closed:
            raise OSError("LSP stdin is closed")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        self.proc.stdin.write(header + body)
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def request(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"LSP request {method} timed out after {timeout:g}s")
            try:
                message = self._inbox.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"LSP request {method} timed out after {timeout:g}s") from exc
            if message is None:
                raise EOFError(f"LSP server closed stdout during {method}")
            if not isinstance(message, dict):
                continue
            if "method" in message:
                self._remember_notification(message)
                continue
            if message.get("id") == request_id:
                if "error" in message:
                    error = message.get("error") or {}
                    raise RuntimeError(str(error.get("message") if isinstance(error, dict) else error))
                result = message.get("result")
                return result if isinstance(result, dict) else {"result": result}

    def wait_for_notification(
        self,
        method: str,
        predicate: Any,
        *,
        timeout: float,
    ) -> dict[str, Any] | None:
        for item in list(self._notifications):
            if item.get("method") == method and predicate(item.get("params")):
                self._notifications.remove(item)
                return item
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                message = self._inbox.get(timeout=remaining)
            except queue.Empty:
                return None
            if message is None:
                return None
            if not isinstance(message, dict):
                continue
            if "method" in message:
                if message.get("method") == method and predicate(message.get("params")):
                    return message
                self._remember_notification(message)
                continue

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.stdin is not None and not self.proc.stdin.closed:
                if self.proc.poll() is None:
                    try:
                        self.request("shutdown", {}, timeout=0.2)
                    except Exception:  # noqa: BLE001 - best-effort graceful shutdown
                        pass
                try:
                    self.notify("exit", None)
                except OSError:
                    pass
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
        finally:
            try:
                if self.proc.poll() is None:
                    try:
                        self.proc.wait(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        _kill_process_group(self.proc)
                else:
                    _kill_process_group(self.proc)
                self._reader.join(timeout=1.0)
            finally:
                self._sandbox_command.cleanup()


class _LspPoolEntry:
    """One reusable LSP session tracked by the idle pool."""

    __slots__ = ("key", "session", "language", "argv", "last_used")

    def __init__(
        self,
        key: tuple[str, str, tuple[str, ...]],
        session: _LspSession,
        language: str,
        argv: list[str],
    ) -> None:
        self.key = key
        self.session = session
        self.language = language
        self.argv = list(argv)
        self.last_used = time.monotonic()


class _LspPool:
    """Bounded warm LSP session pool with idle expiry and scratch cleanup."""

    def __init__(
        self,
        ws: Workspace,
        *,
        max_sessions: int | None = None,
        idle_seconds: float | None = None,
    ) -> None:
        self.ws = ws
        self.max_sessions = max_sessions if max_sessions is not None else _lsp_max_sessions()
        self.idle_seconds = idle_seconds if idle_seconds is not None else _lsp_idle_seconds()
        self._entries: dict[tuple[str, str, tuple[str, ...]], _LspPoolEntry] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None
        self._closed = False

    @staticmethod
    def _close_entry(entry: _LspPoolEntry) -> None:
        try:
            entry.session.close()
        except Exception:  # noqa: BLE001 - cleanup must never mask result
            pass

    def _ensure_reaper_locked(self) -> None:
        if self._closed or self._reaper is not None:
            return
        thread = threading.Thread(
            target=self._reaper_loop,
            name="bridge-lsp-reaper",
            daemon=True,
        )
        self._reaper = thread
        thread.start()

    def _reaper_loop(self) -> None:
        while not self._stop.is_set():
            interval = max(0.05, min(max(float(self.idle_seconds) / 2, 0.05), 0.5))
            if self._stop.wait(interval):
                return
            self.prune()

    def prune(self) -> None:
        expired: list[_LspPoolEntry] = []
        now = time.monotonic()
        with self._lock:
            idle = max(0.05, float(self.idle_seconds))
            for key, entry in list(self._entries.items()):
                if now - entry.last_used >= idle:
                    expired.append(self._entries.pop(key))
        for entry in expired:
            self._close_entry(entry)

    def checkout(self, key: tuple[str, str, tuple[str, ...]]) -> _LspPoolEntry | None:
        dead: _LspPoolEntry | None = None
        with self._lock:
            entry = self._entries.pop(key, None)
            if entry is None:
                return None
            if entry.session.is_alive():
                entry.last_used = time.monotonic()
                return entry
            dead = entry
        self._close_entry(dead)
        return None

    def accept(self, entry: _LspPoolEntry) -> None:
        evicted: list[_LspPoolEntry] = []
        with self._lock:
            if self._closed:
                evicted.append(entry)
            else:
                entry.last_used = time.monotonic()
                existing = self._entries.pop(entry.key, None)
                if existing is not None:
                    evicted.append(existing)
                self._entries[entry.key] = entry
                limit = max(1, int(self.max_sessions))
                while len(self._entries) > limit:
                    oldest = min(self._entries.values(), key=lambda item: item.last_used)
                    self._entries.pop(oldest.key, None)
                    evicted.append(oldest)
                self._ensure_reaper_locked()
        for item in evicted:
            self._close_entry(item)

    def discard(self, entry: _LspPoolEntry) -> None:
        self._close_entry(entry)

    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def scratch_dirs(self) -> list[Path]:
        with self._lock:
            result: list[Path] = []
            for entry in self._entries.values():
                scratch = entry.session.sandbox_scratch_dir
                if scratch is not None:
                    result.append(scratch)
            return result

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
            entries = list(self._entries.values())
            self._entries.clear()
            reaper = self._reaper
            self._reaper = None
        for entry in entries:
            self._close_entry(entry)
        if reaper is not None and reaper is not threading.current_thread():
            reaper.join(timeout=1.0)


class EditingService:
    """Bounded navigation and patch service bound to one Workspace."""

    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self._previews: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._patch_op_lock = threading.RLock()
        self._symbol_cache: OrderedDict[str, tuple[tuple[int, int, str], list[dict[str, Any]]]] = OrderedDict()
        self._symbol_lock = threading.Lock()
        self._lsp_pool = _LspPool(ws)
        self._lsp_use_lock = threading.Lock()
        self._finalizer = weakref.finalize(self, self._lsp_pool.close)

    def close(self) -> None:
        """Close warm LSP sessions and remove their scratch directories."""
        self._lsp_pool.close()
        try:
            self._finalizer.detach()
        except Exception:  # noqa: BLE001
            pass

    # -- shared helpers ------------------------------------------------------
    @property
    def _edits_dir(self) -> Path:
        return self.ws.data / "edits"

    def _audit(self, tool: str, verdict: str, details: dict[str, Any] | None = None) -> None:
        self.ws._audit(tool, verdict, details)

    def _rel(self, path: Path) -> str:
        return self.ws.relative(path)

    def _iter_files(
        self,
        base: Path,
        *,
        include: str | None = None,
        language: str | None = None,
        max_files: int = MAX_SEARCH_FILES,
    ) -> tuple[list[Path], bool]:
        patterns = [
            part.strip()
            for part in (include or "").split(",")
            if part.strip()
        ]
        found: list[Path] = []
        truncated = False
        if base.is_file():
            candidates = [base]
        elif base.is_dir():
            candidates = []
            for root, dirs, files in os.walk(base, followlinks=False):
                dirs[:] = sorted(
                    name
                    for name in dirs
                    if name not in SKIP_DIRS
                    and not (Path(root) / name).is_symlink()
                    and not is_protected((Path(root) / name).relative_to(self.ws.root).parts)
                )
                for name in sorted(files):
                    candidate = Path(root) / name
                    try:
                        resolved = candidate.resolve()
                    except OSError:
                        continue
                    if not resolved.is_relative_to(self.ws.root):
                        continue
                    rel_parts = resolved.relative_to(self.ws.root).parts
                    if is_protected(rel_parts):
                        continue
                    candidates.append(candidate)
                    if len(candidates) >= max_files:
                        truncated = True
                        break
                if truncated:
                    break
        else:
            raise BridgeError(f"path not found: {self.ws.relative(base)}", "NOT_FOUND")

        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(self.ws.root):
                continue
            rel_parts = resolved.relative_to(self.ws.root).parts
            if is_protected(rel_parts):
                continue
            rel_text = resolved.relative_to(self.ws.root).as_posix()
            if patterns:
                if not any(
                    fnmatch.fnmatch(rel_text, pattern)
                    or fnmatch.fnmatch(candidate.name, pattern)
                    for pattern in patterns
                ):
                    continue
            if language is not None:
                if _language_for(candidate) != language.lower():
                    continue
            found.append(candidate)
            if len(found) >= max_files:
                truncated = True
                break
        return found, truncated

    # -- text search ---------------------------------------------------------
    def search_text(
        self,
        query: str,
        path: str | None = None,
        include: str | None = None,
        max_results: int = 100,
        context: int = 0,
        case_sensitive: bool = False,
        regex: bool = False,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_search_text", write=False)
        if not isinstance(query, str) or not query:
            raise BridgeError("query must be a non-empty string", "INVALID_ARGUMENT")
        limit = _clamp(max_results, 1, MAX_SEARCH_RESULTS)
        ctx_lines = _clamp(context, 0, 5)
        base = self.ws.resolve(path)
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            pattern = re.compile(query if regex else re.escape(query), flags)
        except re.error as exc:
            raise BridgeError(f"invalid regular expression: {exc}", "INVALID_ARGUMENT") from exc

        files, truncated = self._iter_files(base, include=include)
        matches: list[dict[str, Any]] = []
        files_scanned = 0
        bytes_scanned = 0
        for candidate in files:
            if len(matches) >= limit:
                truncated = True
                break
            try:
                size = candidate.stat().st_size
            except OSError:
                continue
            if size > MAX_SEARCH_FILE_BYTES:
                truncated = True
                continue
            if bytes_scanned + size > MAX_SEARCH_TOTAL_BYTES:
                truncated = True
                break
            try:
                raw = candidate.read_bytes()
            except OSError:
                continue
            if bytes_scanned + len(raw) > MAX_SEARCH_TOTAL_BYTES:
                truncated = True
                break
            bytes_scanned += len(raw)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            files_scanned += 1
            lines = text.splitlines()
            rel_text = self._rel(candidate)
            for index, line in enumerate(lines):
                if len(matches) >= limit:
                    truncated = True
                    break
                line_matches = list(pattern.finditer(line))
                for match in line_matches:
                    if len(matches) >= limit:
                        truncated = True
                        break
                    entry: dict[str, Any] = {
                        "path": rel_text,
                        "line": index + 1,
                        "column": match.start() + 1,
                        "text": line[:500],
                    }
                    if ctx_lines:
                        entry["context_before"] = lines[max(0, index - ctx_lines) : index]
                        entry["context_after"] = lines[index + 1 : index + 1 + ctx_lines]
                    matches.append(entry)
                if len(matches) >= limit:
                    break
            if truncated and len(matches) >= limit:
                break
        result = {
            "query": query,
            "path": self._rel(base),
            "matches": matches,
            "count": len(matches),
            "truncated": truncated,
            "files_scanned": files_scanned,
            "bytes_scanned": bytes_scanned,
            "case_sensitive": bool(case_sensitive),
            "regex": bool(regex),
            "observed_at": utc_now(),
        }
        self._audit(
            "ide_search_text",
            "ALLOW",
            {"path": result["path"], "query": query[:120], "count": len(matches), "truncated": truncated},
        )
        return result

    # -- symbol lookup -------------------------------------------------------
    def _python_symbols(self, text: str, rel: str) -> list[dict[str, Any]]:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return []
        symbols: list[dict[str, Any]] = []

        def add(name: str, kind: str, node: ast.AST, container: str | None = None) -> None:
            symbols.append(
                {
                    "name": name,
                    "kind": kind,
                    "path": rel,
                    "line": getattr(node, "lineno", 1),
                    "column": getattr(node, "col_offset", 0) + 1,
                    "container": container,
                    "language": "python",
                }
            )

        def visit(body: list[ast.stmt], container: str | None = None) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    add(node.name, "class", node, container)
                    visit(node.body, node.name)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add(node.name, "method" if container else "function", node, container)
                    visit(node.body, node.name)
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            add(target.id, "variable", node, container)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    add(node.target.id, "variable", node, container)
                else:
                    for child in getattr(node, "body", []) or []:
                        if isinstance(child, ast.stmt):
                            visit([child], container)

        visit(tree.body)
        return symbols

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
                ("function", r"\bfunc\s+\([^)]*\)\s*([A-Za-z_]\w*)\s*\("),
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
                ("function", r"^[A-Za-z_][\w\s:*&<>~]*?\b([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?\{"),
            ]
        elif language in {"java", "kotlin", "csharp", "scala", "groovy"}:
            patterns = [
                ("class", r"\b(?:class|interface|enum|record|object)\s+([A-Za-z_]\w*)"),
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
        elif language == "bash":
            patterns = [
                ("function", r"^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\s*\)\s*\{"),
                ("function", r"^\s*function\s+([A-Za-z_][\w-]*)"),
                ("variable", r"^\s*(?:export\s+)?([A-Za-z_]\w*)="),
            ]
        elif language == "dart":
            patterns = [
                ("class", r"\b(?:class|mixin|enum|extension)\s+([A-Za-z_]\w*)"),
                ("function", r"^\s*(?:static\s+|external\s+|abstract\s+|Future<[^>]+>\s+|void\s+)?[A-Za-z_][\w<>?,\s]*\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:async\s*)?\{"),
            ]
        elif language in {"swift", "lua", "perl", "r", "julia", "elixir", "erlang", "haskell", "ocaml", "fortran"}:
            generic = [
                ("class", r"\b(?:class|struct|enum|interface|trait|module)\s+([A-Za-z_]\w*)"),
                ("function", r"\b(?:def|defn|defp|fn|func|function|function!)\s+([A-Za-z_][\w.!?]*)"),
                ("variable", r"\b(?:let|const|var|local)\s+([A-Za-z_]\w*)"),
            ]
            patterns = generic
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
                line = text.count("\n", 0, match.start()) + 1
                line_start = text.rfind("\n", 0, match.start()) + 1
                column = match.start() - line_start + 1
                key = (name, line, column, kind)
                if key in seen:
                    continue
                seen.add(key)
                symbols.append(
                    {
                        "name": name,
                        "kind": kind,
                        "path": rel,
                        "line": line,
                        "column": column,
                        "language": language,
                    }
                )
        return symbols

    def _lsp_config(self, language: str, suffix: str) -> list[str] | None:
        raw = os.environ.get("BRIDGE_LSP_SERVERS", "").strip()
        if not raw:
            return None
        try:
            config = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(config, dict):
            return None
        for key in (language, suffix, suffix.lower(), "*"):
            if key not in config:
                continue
            value = config[key]
            if isinstance(value, dict):
                value = value.get("command") or value.get("argv")
            if isinstance(value, str):
                try:
                    argv = shlex.split(value)
                except ValueError:
                    return None
            elif isinstance(value, list) and all(isinstance(item, str) for item in value):
                argv = list(value)
            else:
                return None
            if argv:
                return argv
        return None

    def _lsp_timeout(self) -> float:
        try:
            value = float(os.environ.get("BRIDGE_LSP_TIMEOUT", str(DEFAULT_LSP_TIMEOUT)))
        except ValueError:
            value = DEFAULT_LSP_TIMEOUT
        return max(0.2, min(value, 30.0))

    def _lsp_acquire(self, argv: list[str], language: str, timeout: float) -> _LspPoolEntry:
        """Return a warm session or start and initialize a new one.
        Callers hold ``self._lsp_use_lock``.
        """
        key = (str(self.ws.root), language, tuple(argv))
        entry = self._lsp_pool.checkout(key)
        if entry is not None:
            entry.session.timeout = timeout
            return entry
        session = _LspSession(
            argv,
            cwd=self.ws.root,
            timeout=timeout,
            workspace_root=self.ws.root,
        )
        try:
            self._lsp_initialize(session, timeout)
        except Exception:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        return _LspPoolEntry(key, session, language, argv)

    def _lsp_initialize(self, session: _LspSession, timeout: float) -> None:
        root_uri = self.ws.root.as_uri()
        session.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "capabilities": {
                    "textDocument": {
                        "synchronization": {"didOpen": True},
                        "publishDiagnostics": {},
                        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    }
                },
                "workspaceFolders": [{"uri": root_uri, "name": self.ws.root.name or "workspace"}],
            },
            timeout=timeout,
        )
        session.notify("initialized", {})

    def _lsp_diagnostics(
        self,
        argv: list[str],
        target: Path,
        rel: str,
        language: str,
        timeout: float,
    ) -> dict[str, Any]:
        with self._lsp_use_lock:
            entry: _LspPoolEntry | None = None
            healthy = False
            try:
                entry = self._lsp_acquire(argv, language, timeout)
                session = entry.session
                uri = target.resolve().as_uri()
                text = target.read_text(encoding="utf-8", errors="replace")
                session.open_document(
                    uri,
                    LSP_LANGUAGE_IDS.get(language, language),
                    text,
                )
                notification = session.wait_for_notification(
                    "textDocument/publishDiagnostics",
                    lambda params: isinstance(params, dict) and params.get("uri") == uri,
                    timeout=timeout,
                )
                timed_out = notification is None
                diagnostics: list[dict[str, Any]] = []
                if notification is not None:
                    items = (notification.get("params") or {}).get("diagnostics") or []
                    for item in items[:500]:
                        if not isinstance(item, dict):
                            continue
                        severity_map = {1: "error", 2: "warning", 3: "information", 4: "hint"}
                        try:
                            severity = severity_map.get(int(item.get("severity", 1)), "error")
                        except (TypeError, ValueError):
                            severity = "error"
                        start = ((item.get("range") or {}).get("start") or {})
                        code = item.get("code")
                        if isinstance(code, dict):
                            code = code.get("value")
                        diagnostics.append(
                            Diagnostic(
                                severity=severity,
                                message=str(item.get("message") or "")[:2000],
                                path=rel,
                                line=int(start.get("line", 0)) + 1 if isinstance(start, dict) else None,
                                column=int(start.get("character", 0)) + 1 if isinstance(start, dict) else None,
                                code=str(code) if code is not None else None,
                                source=str(item.get("source") or "lsp"),
                            ).to_dict()
                        )
                    healthy = True
                return {
                    "available": True,
                    "source": "lsp",
                    "diagnostics": diagnostics,
                    "timed_out": timed_out,
                }
            finally:
                if entry is not None:
                    if healthy:
                        self._lsp_pool.accept(entry)
                    else:
                        self._lsp_pool.discard(entry)

    def _lsp_symbols(
        self,
        argv: list[str],
        target: Path,
        rel: str,
        language: str,
        timeout: float,
    ) -> list[dict[str, Any]] | None:
        with self._lsp_use_lock:
            entry: _LspPoolEntry | None = None
            healthy = False
            try:
                entry = self._lsp_acquire(argv, language, timeout)
                session = entry.session
                uri = target.resolve().as_uri()
                text = target.read_text(encoding="utf-8", errors="replace")
                session.open_document(
                    uri,
                    LSP_LANGUAGE_IDS.get(language, language),
                    text,
                )
                response = session.request(
                    "textDocument/documentSymbol",
                    {"textDocument": {"uri": uri}},
                    timeout=timeout,
                )
                raw = response.get("result")
                if not isinstance(raw, list):
                    return None
                symbols: list[dict[str, Any]] = []

                def add_item(item: dict[str, Any], container: str | None = None) -> None:
                    name = item.get("name")
                    if not isinstance(name, str):
                        return
                    range_obj = item.get("selectionRange") or item.get("range") or {}
                    start = range_obj.get("start") if isinstance(range_obj, dict) else {}
                    line = int(start.get("line", 0)) + 1 if isinstance(start, dict) else 1
                    column = int(start.get("character", 0)) + 1 if isinstance(start, dict) else 1
                    kind = LSP_SYMBOL_KINDS.get(item.get("kind"), "symbol")
                    symbols.append(
                        {
                            "name": name,
                            "kind": kind,
                            "path": rel,
                            "line": line,
                            "column": column,
                            "container": container,
                            "language": language,
                        }
                    )
                    for child in item.get("children") or []:
                        if isinstance(child, dict):
                            add_item(child, name)

                for item in raw:
                    if isinstance(item, dict):
                        if "location" in item and isinstance(item.get("location"), dict):
                            location = item["location"]
                            start = (location.get("range") or {}).get("start") or {}
                            item = {
                                "name": item.get("name"),
                                "kind": item.get("kind"),
                                "selectionRange": {"start": start},
                                "children": [],
                            }
                            container = item.get("containerName")
                            if container:
                                item["children"] = []
                        add_item(item)
                healthy = True
                return symbols
            except Exception:  # noqa: BLE001 - fall back to static symbols
                return None
            finally:
                if entry is not None:
                    if healthy:
                        self._lsp_pool.accept(entry)
                    else:
                        self._lsp_pool.discard(entry)

    def _cached_static_symbols(
        self,
        candidate: Path,
        rel: str,
        detected: str,
    ) -> list[dict[str, Any]] | None:
        """Cache static symbols keyed by path, mtime, size and language."""
        try:
            stat_result = candidate.stat()
        except OSError:
            return None
        signature = (stat_result.st_mtime_ns, stat_result.st_size, detected)
        with self._symbol_lock:
            cached = self._symbol_cache.get(rel)
            if cached is not None and cached[0] == signature:
                self._symbol_cache.move_to_end(rel)
                limit = max(1, int(MAX_SYMBOL_CACHE_FILES))
                while len(self._symbol_cache) > limit:
                    self._symbol_cache.popitem(last=False)
                return cached[1]
        try:
            text = candidate.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if detected == "python":
            extracted = self._python_symbols(text, rel)
        else:
            extracted = self._regex_symbols(text, rel, detected)
        with self._symbol_lock:
            self._symbol_cache[rel] = (signature, extracted)
            self._symbol_cache.move_to_end(rel)
            limit = max(1, int(MAX_SYMBOL_CACHE_FILES))
            while len(self._symbol_cache) > limit:
                self._symbol_cache.popitem(last=False)
        return extracted

    def find_symbols(
        self,
        query: str | None = None,
        path: str | None = None,
        language: str | None = None,
        max_results: int = 200,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_symbols", write=False)
        limit = _clamp(max_results, 1, MAX_SYMBOL_RESULTS)
        base = self.ws.resolve(path)
        language_filter = language.strip().lower() if isinstance(language, str) and language.strip() else None
        files, truncated = self._iter_files(
            base,
            language=language_filter,
            max_files=MAX_SEARCH_FILES,
        )
        symbols: list[dict[str, Any]] = []
        source = "static"
        for candidate in files:
            if len(symbols) >= limit:
                truncated = True
                break
            try:
                size = candidate.stat().st_size
            except OSError:
                continue
            if size > MAX_SEARCH_FILE_BYTES:
                truncated = True
                continue
            rel = self._rel(candidate)
            detected = _language_for(candidate)
            if detected is None:
                continue
            extracted: list[dict[str, Any]] | None = None
            if base.is_file():
                argv = self._lsp_config(detected, candidate.suffix)
                if argv is not None:
                    lsp_result = self._lsp_symbols(
                        argv,
                        candidate,
                        rel,
                        detected,
                        self._lsp_timeout(),
                    )
                    if lsp_result is not None:
                        extracted = lsp_result
                        source = "lsp"
            if extracted is None:
                extracted = self._cached_static_symbols(candidate, rel, detected)
                if extracted is None:
                    continue
            for symbol in extracted:
                if language_filter and symbol.get("language") != language_filter:
                    continue
                if query and query.lower() not in str(symbol.get("name", "")).lower():
                    continue
                symbols.append(symbol)
                if len(symbols) >= limit:
                    truncated = True
                    break
        result = {
            "path": self._rel(base),
            "language": language_filter,
            "symbols": symbols,
            "count": len(symbols),
            "truncated": truncated,
            "source": source,
            "observed_at": utc_now(),
        }
        self._audit(
            "ide_symbols",
            "ALLOW",
            {"path": result["path"], "language": language_filter, "count": len(symbols), "source": source},
        )
        return result

    # -- diagnostics ---------------------------------------------------------
    def _static_diagnostics(
        self, target: Path, rel: str, language: str
    ) -> dict[str, Any]:
        diagnostics: list[dict[str, Any]] = []
        if language == "python":
            try:
                text = target.read_text(encoding="utf-8", errors="replace")
                ast.parse(text)
            except SyntaxError as exc:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        message=str(exc.msg or "invalid Python syntax"),
                        path=rel,
                        line=exc.lineno,
                        column=exc.offset,
                        code="SyntaxError",
                        source="python-ast",
                    ).to_dict()
                )
            return {
                "available": True,
                "source": "static",
                "diagnostics": diagnostics,
                "timed_out": False,
            }
        if language == "json":
            try:
                import json as _json

                _json.loads(target.read_text(encoding="utf-8", errors="replace"))
            except ValueError as exc:
                line = getattr(exc, "lineno", None)
                column = getattr(exc, "colno", None)
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        message=str(exc)[:500],
                        path=rel,
                        line=line,
                        column=column,
                        code="InvalidJSON",
                        source="json",
                    ).to_dict()
                )
            return {
                "available": True,
                "source": "static",
                "diagnostics": diagnostics,
                "timed_out": False,
            }
        if language == "javascript":
            node = shutil.which("node")
            if node is None:
                return {
                    "available": False,
                    "source": "unavailable",
                    "diagnostics": [],
                    "reason": "node is not installed and no LSP is configured",
                    "timed_out": False,
                }
            completed: subprocess.CompletedProcess[str] | None = None
            try:
                completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    [node, "--check", str(target)],
                    cwd=str(self.ws.root),
                    env=_safe_child_env(),
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {
                    "available": False,
                    "source": "unavailable",
                    "diagnostics": [],
                    "reason": f"node --check failed to run: {type(exc).__name__}",
                    "timed_out": False,
                }
            if completed.returncode != 0:
                combined = (completed.stderr or completed.stdout or "").strip()
                match = re.search(r"^(.*?):(\d+)\s*$", combined, re.MULTILINE)
                line = int(match.group(2)) if match else None
                message = combined.splitlines()[-1][:1000] if combined else "JavaScript syntax error"
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        message=message,
                        path=rel,
                        line=line,
                        code="SyntaxError",
                        source="node --check",
                    ).to_dict()
                )
            return {
                "available": True,
                "source": "static",
                "diagnostics": diagnostics,
                "timed_out": False,
            }
        return {
            "available": False,
            "source": "unavailable",
            "diagnostics": [],
            "reason": f"no LSP configured and no static syntax checker for {language}",
            "timed_out": False,
        }

    def diagnostics(self, path: str, language: str | None = None) -> dict[str, Any]:
        self.ws._require_live("ide_diagnostics", write=False)
        target = self.ws.resolve(path)
        if not target.is_file():
            raise BridgeError(f"not a file: {self._rel(target)}", "NOT_A_FILE")
        rel = self._rel(target)
        detected = _language_for(target, language) or "unknown"
        lsp_error: str | None = None
        lsp_argv = self._lsp_config(detected, target.suffix)
        if lsp_argv is not None:
            try:
                result = self._lsp_diagnostics(
                    lsp_argv,
                    target,
                    rel,
                    detected,
                    self._lsp_timeout(),
                )
            except Exception as exc:  # noqa: BLE001 - report then fall back
                lsp_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            else:
                if result.get("available"):
                    output = {
                        "path": rel,
                        "language": detected,
                        "source": result["source"],
                        "available": True,
                        "diagnostics": result["diagnostics"][:500],
                        "count": len(result["diagnostics"][:500]),
                        "truncated": len(result["diagnostics"]) > 500,
                        "timed_out": bool(result.get("timed_out")),
                        "observed_at": utc_now(),
                    }
                    self._audit(
                        "ide_diagnostics",
                        "ALLOW",
                        {"path": rel, "language": detected, "source": output["source"], "count": output["count"]},
                    )
                    return output
        static = (
            self._static_diagnostics(target, rel, detected)
            if detected != "unknown"
            else {
                "available": False,
                "source": "unavailable",
                "diagnostics": [],
                "reason": f"cannot determine language for {rel}; pass language explicitly",
                "timed_out": False,
            }
        )
        output = {
            "path": rel,
            "language": detected,
            "source": static.get("source", "unavailable"),
            "available": bool(static.get("available")),
            "diagnostics": static.get("diagnostics", [])[:500],
            "count": len(static.get("diagnostics", [])[:500]),
            "truncated": False,
            "timed_out": bool(static.get("timed_out")),
            "observed_at": utc_now(),
        }
        if static.get("reason"):
            output["reason"] = static["reason"]
        if lsp_error:
            output["lsp_error"] = lsp_error
        self._audit(
            "ide_diagnostics",
            "ALLOW",
            {"path": rel, "language": detected, "source": output["source"], "count": output["count"]},
        )
        return output

    # -- patch preview / apply / undo ---------------------------------------
    def _preview_diff(self, rel: str, old_text: str, new_text: str) -> str:
        diff = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="\n",
            )
        )
        if len(diff) > MAX_DIFF_CHARS:
            return diff[:MAX_DIFF_CHARS] + "\n... diff truncated ...\n"
        return diff

    def _apply_targeted_edits(self, old_text: str, edits: Any, rel: str) -> str:
        """Apply exact line-range or unique old_text replacements in memory.

        Overlapping, ambiguous or out-of-range edits are rejected before any
        file is touched. Untouched lines stay byte-for-byte identical.
        """
        if not isinstance(edits, list) or not edits:
            raise BridgeError(f"edits for {rel} must be a non-empty list", "INVALID_ARGUMENT")
        lines = old_text.splitlines(keepends=True)
        line_count = len(lines)
        line_starts = [0]
        for line in lines:
            line_starts.append(line_starts[-1] + len(line))
        resolved: list[dict[str, Any]] = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise BridgeError(
                    f"edit {index} for {rel} must be an object",
                    "INVALID_ARGUMENT",
                )
            has_old = "old_text" in edit
            has_range = "start_line" in edit or "end_line" in edit
            if has_old and has_range:
                raise BridgeError(
                    f"edit {index} for {rel} mixes old_text and line range",
                    "INVALID_ARGUMENT",
                )
            if "new_text" not in edit or not isinstance(edit["new_text"], str):
                raise BridgeError(
                    f"edit {index} for {rel} needs a string new_text",
                    "INVALID_ARGUMENT",
                )
            new_text_value = edit["new_text"]
            if has_old:
                old_value = edit.get("old_text")
                if not isinstance(old_value, str) or old_value == "":
                    raise BridgeError(
                        f"edit {index} for {rel} needs a non-empty old_text",
                        "INVALID_ARGUMENT",
                    )
                replace_all = bool(edit.get("replace_all", False))
                positions: list[int] = []
                start = 0
                while True:
                    found = old_text.find(old_value, start)
                    if found < 0:
                        break
                    positions.append(found)
                    start = found + max(1, len(old_value))
                if not positions:
                    raise BridgeError(
                        f"edit {index} for {rel}: old_text was not found",
                        "STALE_PATCH",
                    )
                if len(positions) > 1 and not replace_all:
                    raise BridgeError(
                        f"edit {index} for {rel}: old_text matches {len(positions)} places; make the anchor unique or set replace_all",
                        "AMBIGUOUS_EDIT",
                    )
                for offset in positions:
                    resolved.append(
                        {
                            "kind": "text",
                            "start": offset,
                            "end": offset + len(old_value),
                            "new_text": new_text_value,
                        }
                    )
            else:
                start_line = edit.get("start_line")
                end_line = edit.get("end_line", start_line)
                if (
                    not isinstance(start_line, int)
                    or isinstance(start_line, bool)
                    or not isinstance(end_line, int)
                    or isinstance(end_line, bool)
                    or start_line < 1
                    or end_line < start_line - 1
                ):
                    raise BridgeError(
                        f"edit {index} for {rel} has an invalid line range",
                        "INVALID_ARGUMENT",
                    )
                # end_line == start_line - 1 inserts before start_line.
                if end_line > line_count or start_line > line_count + 1:
                    raise BridgeError(
                        f"edit {index} for {rel}: line range {start_line}-{end_line} is outside the current file ({line_count} lines)",
                        "STALE_PATCH",
                    )
                start_index = line_starts[start_line - 1]
                end_index = line_starts[end_line] if end_line >= start_line else start_index
                resolved.append(
                    {
                        "kind": "text",
                        "start": start_index,
                        "end": end_index,
                        "new_text": new_text_value,
                    }
                )
        resolved.sort(key=lambda item: (item["start"], item["end"]))
        for previous, current in zip(resolved, resolved[1:]):
            same_start_insert = (
                current["start"] == previous["start"]
                and (previous["start"] == previous["end"] or current["start"] == current["end"])
            )
            if current["start"] < previous["end"] or same_start_insert:
                raise BridgeError(
                    f"overlapping edits for {rel}",
                    "OVERLAPPING_EDITS",
                )
        pieces: list[str] = []
        cursor = 0
        for item in resolved:
            pieces.append(old_text[cursor : item["start"]])
            pieces.append(item["new_text"])
            cursor = item["end"]
        pieces.append(old_text[cursor:])
        return "".join(pieces)

    def _apply_unified_diff(self, old_text: str, diff_text: str, rel: str) -> str:
        """Apply a strict unified diff to one file, preserving untouched bytes."""
        if not isinstance(diff_text, str) or not diff_text.strip():
            raise BridgeError(f"diff for {rel} must be a non-empty string", "INVALID_ARGUMENT")
        raw_lines = diff_text.splitlines()
        base_lines = old_text.splitlines()
        eol = "\r\n" if "\r\n" in old_text else "\n"
        trailing_newline = old_text.endswith(("\n", "\r"))
        hunks: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
        for line in raw_lines:
            if line.startswith("--- ") or line.startswith("+++ "):
                continue
            if line.startswith("@@ "):
                match = hunk_re.match(line)
                if not match:
                    raise BridgeError(f"malformed hunk header for {rel}", "MALFORMED_PATCH")
                current = {
                    "old_start": int(match.group(1)),
                    "old_count": int(match.group(2) or "1"),
                    "new_start": int(match.group(3)),
                    "new_count": int(match.group(4) or "1"),
                    "lines": [],
                }
                hunks.append(current)
                continue
            if current is None:
                if line.strip() == "" or line.startswith(("diff ", "index ", "new file", "deleted file")):
                    continue
                raise BridgeError(f"diff for {rel} has content before the first hunk", "MALFORMED_PATCH")
            if line.startswith("\\ No newline at end of file"):
                continue
            if line == "":
                raise BridgeError(f"malformed blank line in diff for {rel}", "MALFORMED_PATCH")
            tag, body = line[0], line[1:]
            if tag not in {" ", "+", "-"}:
                raise BridgeError(f"malformed diff line for {rel}", "MALFORMED_PATCH")
            current["lines"].append((tag, body))
        if not hunks:
            raise BridgeError(f"diff for {rel} has no hunks", "MALFORMED_PATCH")
        output: list[str] = []
        base_index = 0
        last_old_end = -1
        for hunk in hunks:
            old_lines = [body for tag, body in hunk["lines"] if tag in {" ", "-"}]
            new_lines = [body for tag, body in hunk["lines"] if tag in {" ", "+"}]
            if len(old_lines) != hunk["old_count"] or len(new_lines) != hunk["new_count"]:
                raise BridgeError(
                    f"hunk line counts do not match for {rel}",
                    "MALFORMED_PATCH",
                )
            target_index = hunk["old_start"] - 1 if hunk["old_count"] else hunk["old_start"]
            if target_index < base_index or target_index < 0 or target_index > len(base_lines):
                raise BridgeError(
                    f"overlapping or out-of-range hunk for {rel}",
                    "MALFORMED_PATCH",
                )
            if target_index + len(old_lines) > len(base_lines):
                raise BridgeError(
                    f"hunk is outside the current file for {rel}",
                    "STALE_PATCH",
                )
            for offset, expected in enumerate(old_lines):
                if base_lines[target_index + offset] != expected:
                    raise BridgeError(
                        f"stale diff for {rel} at line {target_index + offset + 1}",
                        "STALE_PATCH",
                    )
            output.extend(base_lines[base_index:target_index])
            output.extend(new_lines)
            base_index = target_index + len(old_lines)
            last_old_end = base_index
        if last_old_end < 0:
            raise BridgeError(f"diff for {rel} did not apply", "MALFORMED_PATCH")
        output.extend(base_lines[base_index:])
        result = eol.join(output)
        if trailing_newline or not old_text:
            result += eol
        return result

    def patch_preview(self, changes: list[dict[str, Any]]) -> dict[str, Any]:
        self.ws._require_live("ide_patch_preview", write=False)
        if not isinstance(changes, list) or not changes:
            raise BridgeError("changes must be a non-empty list", "INVALID_ARGUMENT")
        if len(changes) > MAX_PREVIEW_FILES:
            raise BridgeError(
                f"too many files in one patch (max {MAX_PREVIEW_FILES})",
                "INVALID_ARGUMENT",
            )
        entries: list[dict[str, Any]] = []
        seen_paths: set[Path] = set()
        preview_files: list[dict[str, Any]] = []
        unified_parts: list[str] = []
        total_diff = 0
        for raw in changes:
            if not isinstance(raw, dict):
                raise BridgeError("each change must be an object", "INVALID_ARGUMENT")
            raw_path = raw.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise BridgeError("each change needs a non-empty path", "INVALID_ARGUMENT")
            target = self.ws.resolve(raw_path)
            if target == self.ws.root:
                raise BridgeError("refusing to patch the workspace root", "PATH_DENIED")
            if target in seen_paths:
                raise BridgeError(f"duplicate path in patch: {raw_path}", "INVALID_ARGUMENT")
            seen_paths.add(target)
            rel = self._rel(target)
            delete = bool(raw.get("delete", False))
            new_content = raw.get("new_content")
            if new_content is None and not delete and "content" in raw:
                new_content = raw.get("content")
            edits = raw.get("edits")
            diff_input = raw.get("diff") if "diff" in raw else raw.get("unified_diff")
            rename_to = raw.get("rename_to")
            expected = raw.get("expected_sha256", raw.get("base_sha256"))
            if expected is not None and not isinstance(expected, str):
                raise BridgeError("expected_sha256 must be a string", "INVALID_ARGUMENT")
            if expected is not None and expected != "" and not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
                raise BridgeError("expected_sha256 must be 64 hex characters", "INVALID_ARGUMENT")
            if expected is not None:
                expected = expected.lower()
            if rename_to is not None and (
                not isinstance(rename_to, str) or not rename_to.strip()
            ):
                raise BridgeError("rename_to must be a non-empty path string", "INVALID_ARGUMENT")
            mutation_inputs = sum(
                1
                for present in (
                    delete,
                    rename_to is not None,
                    edits is not None,
                    diff_input is not None,
                    new_content is not None,
                )
                if present
            )
            if mutation_inputs > 1:
                raise BridgeError(
                    f"change for {rel} mixes incompatible inputs (choose one of new_content, edits, diff, delete, rename_to)",
                    "INVALID_ARGUMENT",
                )
            rename_rel: str | None = None
            rename_target: Path | None = None
            if delete:
                if not target.is_file():
                    raise BridgeError(f"file not found for delete: {rel}", "STALE_PATCH")
                action = "delete"
            elif target.exists():
                if not target.is_file():
                    raise BridgeError(f"not a regular file: {rel}", "NOT_A_FILE")
                action = "update"
                if rename_to is not None:
                    rename_target = self.ws.resolve(rename_to)
                    if rename_target == self.ws.root or rename_target in seen_paths:
                        raise BridgeError(
                            f"rename destination is not allowed: {rename_to}",
                            "INVALID_ARGUMENT",
                        )
                    if rename_target.exists() or rename_target.is_symlink():
                        raise BridgeError(
                            f"rename destination already exists: {rename_to}",
                            "PATH_DENIED",
                        )
                    if not expected:
                        raise BridgeError(
                            f"rename for {rel} requires expected_sha256",
                            "EXPECTED_SHA256_REQUIRED",
                        )
                    action = "rename"
                    rename_rel = self._rel(rename_target)
                    seen_paths.add(rename_target)
                elif not isinstance(new_content, str) and edits is None and diff_input is None:
                    raise BridgeError(
                        f"update for {rel} requires new_content, edits, diff or rename_to",
                        "INVALID_ARGUMENT",
                    )
            else:
                action = "create"
                if rename_to is not None:
                    raise BridgeError(f"cannot rename missing file: {rel}", "STALE_PATCH")
                if edits is not None or diff_input is not None:
                    raise BridgeError(
                        f"create for {rel} requires new_content, not edits/diff",
                        "INVALID_ARGUMENT",
                    )
                if not isinstance(new_content, str):
                    raise BridgeError(
                        f"create for {rel} requires new_content string",
                        "INVALID_ARGUMENT",
                    )
            base_bytes: bytes | None = None
            base_mode: int | None = None
            base_sha: str | None = None
            if action in {"update", "delete", "rename"}:
                try:
                    base_bytes = target.read_bytes()
                    base_mode = target.stat().st_mode & 0o777
                except OSError as exc:
                    raise BridgeError(f"cannot read {rel}: {type(exc).__name__}", "NOT_A_FILE") from exc
                if len(base_bytes) > 8 * 1024 * 1024:
                    raise BridgeError(f"existing file too large to patch safely: {rel}", "TOO_LARGE")
                base_sha = _sha256_bytes(base_bytes)
                if expected is not None and expected != "" and expected != base_sha:
                    self._audit(
                        "ide_patch_preview",
                        "DENY",
                        {"code": "STALE_PATCH", "path": rel},
                    )
                    raise BridgeError(
                        f"stale patch for {rel}: expected sha256 does not match current file",
                        "STALE_PATCH",
                    )
                if (edits is not None or diff_input is not None) and not expected:
                    raise BridgeError(
                        f"targeted edit for {rel} requires expected_sha256",
                        "EXPECTED_SHA256_REQUIRED",
                    )
            elif expected is not None and expected != "":
                self._audit(
                    "ide_patch_preview",
                    "DENY",
                    {"code": "STALE_PATCH", "path": rel},
                )
                raise BridgeError(
                    f"stale patch for {rel}: expected_sha256 is not valid for a new file",
                    "STALE_PATCH",
                )
            new_bytes: bytes | None = None
            new_sha: str | None = None
            diff_text = ""
            if action in {"create", "update", "rename"}:
                if action == "rename":
                    assert base_bytes is not None
                    new_bytes = base_bytes
                    old_text = base_bytes.decode("utf-8", "replace")
                else:
                    old_display = (base_bytes or b"").decode("utf-8", "replace")
                    if edits is not None:
                        if action != "update":
                            raise BridgeError(
                                f"edits are only valid for an update: {rel}",
                                "INVALID_ARGUMENT",
                            )
                        try:
                            old_text = (base_bytes or b"").decode("utf-8")
                        except UnicodeDecodeError as exc:
                            raise BridgeError(
                                f"cannot apply targeted edits to non-UTF-8 file: {rel}",
                                "INVALID_ARGUMENT",
                            ) from exc
                        computed = self._apply_targeted_edits(old_text, edits, rel)
                    elif diff_input is not None:
                        if action != "update":
                            raise BridgeError(
                                f"diff input is only valid for an update: {rel}",
                                "INVALID_ARGUMENT",
                            )
                        try:
                            old_text = (base_bytes or b"").decode("utf-8")
                        except UnicodeDecodeError as exc:
                            raise BridgeError(
                                f"cannot apply a text diff to non-UTF-8 file: {rel}",
                                "INVALID_ARGUMENT",
                            ) from exc
                        computed = self._apply_unified_diff(old_text, diff_input, rel)
                    else:
                        assert isinstance(new_content, str)
                        computed = new_content
                        old_text = old_display
                    new_bytes = computed.encode("utf-8")
                    if len(new_bytes) > max(MAX_WRITE_BYTES, len(base_bytes or b"")):
                        raise BridgeError(
                            f"content for {rel} exceeds the safe patch size",
                            "TOO_LARGE",
                        )
                    diff_text = self._preview_diff(rel, old_display, computed)
                new_sha = _sha256_bytes(new_bytes)
            else:
                old_text = (base_bytes or b"").decode("utf-8", "replace")
                diff_text = self._preview_diff(rel, old_text, "")
            if total_diff < TOTAL_DIFF_CHARS:
                remaining = TOTAL_DIFF_CHARS - total_diff
                unified_parts.append(diff_text[:remaining])
                total_diff += min(len(diff_text), remaining)
            else:
                unified_parts.append(f"--- a/{rel}\n+++ b/{rel}\n... diff omitted (total limit reached) ...\n")
            rel_parts = target.relative_to(self.ws.root).parts
            in_scope = bool(
                not self.ws.read_only
                and (not self.ws.write_allow or rel_parts[0] in self.ws.write_allow)
                and bool(rel_parts)
            )
            entries.append(
                {
                    "path": rel,
                    "target": target,
                    "action": action,
                    "base_sha256": base_sha,
                    "base_bytes": base_bytes,
                    "base_mode": base_mode,
                    "new_bytes": new_bytes,
                    "new_sha256": new_sha,
                    "expected_sha256": expected,
                    "rename_to": rename_rel,
                }
            )
            preview_files.append(
                {
                    "path": rel,
                    "action": action,
                    "rename_to": rename_rel,
                    "base_sha256": base_sha,
                    "new_sha256": new_sha,
                    "bytes": len(new_bytes) if new_bytes is not None else 0,
                    "allowed_in_scope": in_scope,
                    "diff": diff_text,
                }
            )
        patch_id = f"patch-{int(time.time())}-{secrets.token_hex(4)}"
        record = {
            "patch_id": patch_id,
            "created_at": utc_now(),
            "entries": entries,
            "files": preview_files,
            "unified_diff": "".join(unified_parts)[:TOTAL_DIFF_CHARS],
            "policy": self.ws.policy(),
        }
        with self._lock:
            if len(self._previews) >= MAX_PREVIEWS_CACHED:
                oldest = next(iter(self._previews))
                self._previews.pop(oldest, None)
            self._previews[patch_id] = record
        self._audit(
            "ide_patch_preview",
            "ALLOW",
            {"patch_id": patch_id, "files": [f["path"] for f in preview_files]},
        )
        return {
            "patch_id": patch_id,
            "files": preview_files,
            "unified_diff": record["unified_diff"],
            "file_count": len(preview_files),
            "requires_approval": True,
            "scope": {
                "read_only": self.ws.read_only,
                "write_allow": list(self.ws.write_allow),
                "workspace_root": str(self.ws.root),
            },
            "observed_at": record["created_at"],
        }

    def _record_path(self, patch_id: str) -> Path:
        if not isinstance(patch_id, str) or not re.fullmatch(r"patch-[A-Za-z0-9-]+", patch_id):
            raise BridgeError("invalid patch_id", "INVALID_ARGUMENT")
        return self._edits_dir / f"{patch_id}.json"

    def _write_undo_record(self, path: Path, record: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        data = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
        temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        fd: int | None = None
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = None
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass

    @staticmethod
    def _restore_entries(restores: list[dict[str, Any]]) -> None:
        """Best-effort rollback of entries: base_bytes None means remove."""
        for item in reversed(restores):
            target: Path = item["target"]
            base_bytes: bytes | None = item.get("base_bytes")
            mode: int | None = item.get("base_mode")
            rename_target = item.get("rename_target")
            try:
                if item.get("action") == "rename" and isinstance(rename_target, Path):
                    if rename_target.exists() or rename_target.is_symlink():
                        rename_target.unlink()
                if base_bytes is None:
                    if target.exists() or target.is_symlink():
                        target.unlink()
                else:
                    _atomic_write_bytes(target, base_bytes, mode=mode)
            except OSError:
                pass

    def patch_apply(self, patch_id: str, approve: bool = False) -> dict[str, Any]:
        with self._patch_op_lock:
            return self._patch_apply_locked(patch_id, approve=approve)

    def _patch_apply_locked(self, patch_id: str, approve: bool = False) -> dict[str, Any]:
        with self._lock:
            record = self._previews.get(patch_id)
        if record is None:
            raise BridgeError(f"unknown or expired patch preview: {patch_id}", "PATCH_NOT_FOUND")
        if record.get("status") == "applied":
            self._audit(
                "ide_patch_apply",
                "DENY",
                {"code": "STALE_PATCH", "patch_id": patch_id},
            )
            raise BridgeError(f"patch was already applied: {patch_id}", "STALE_PATCH")
        entries = record["entries"]
        # Enforce write scope and approval for every affected path first.
        resolved_entries: list[dict[str, Any]] = []
        for entry in entries:
            target = self.ws.resolve(entry["path"])
            self.ws._require_write_scope(
                "ide_patch_apply", target, approve, patch_id=patch_id
            )
            renamed: dict[str, Any] = {**entry, "target": target}
            if entry.get("action") == "rename":
                rename_to = entry.get("rename_to")
                if not isinstance(rename_to, str) or not rename_to:
                    raise BridgeError("rename entry has no destination", "INVALID_ARGUMENT")
                rename_target = self.ws.resolve(rename_to)
                self.ws._require_write_scope(
                    "ide_patch_apply", rename_target, approve, patch_id=patch_id
                )
                renamed["rename_target"] = rename_target
            resolved_entries.append(renamed)
        # Re-validate every file snapshot before writing anything.
        fresh: list[dict[str, Any]] = []
        for entry in resolved_entries:
            target = entry["target"]
            action = entry["action"]
            if action == "create":
                if target.exists() or target.is_symlink():
                    self._audit(
                        "ide_patch_apply",
                        "DENY",
                        {"code": "STALE_PATCH", "patch_id": patch_id, "path": entry["path"]},
                    )
                    raise BridgeError(
                        f"stale patch for {entry['path']}: file was created after preview",
                        "STALE_PATCH",
                    )
                fresh.append({**entry, "base_bytes": None, "base_mode": None})
            else:
                if not target.is_file():
                    self._audit(
                        "ide_patch_apply",
                        "DENY",
                        {"code": "STALE_PATCH", "patch_id": patch_id, "path": entry["path"]},
                    )
                    raise BridgeError(
                        f"stale patch for {entry['path']}: file is missing or not a regular file",
                        "STALE_PATCH",
                    )
                try:
                    current = target.read_bytes()
                    mode = target.stat().st_mode & 0o777
                except OSError as exc:
                    raise BridgeError(
                        f"cannot read {entry['path']}: {type(exc).__name__}",
                        "PATCH_APPLY_FAILED",
                    ) from exc
                if _sha256_bytes(current) != entry["base_sha256"]:
                    self._audit(
                        "ide_patch_apply",
                        "DENY",
                        {"code": "STALE_PATCH", "patch_id": patch_id, "path": entry["path"]},
                    )
                    raise BridgeError(
                        f"stale patch for {entry['path']}: file changed after preview",
                        "STALE_PATCH",
                    )
                if action == "rename":
                    rename_target = entry.get("rename_target")
                    if not isinstance(rename_target, Path):
                        raise BridgeError("rename entry has no destination", "INVALID_ARGUMENT")
                    if rename_target.exists() or rename_target.is_symlink():
                        self._audit(
                            "ide_patch_apply",
                            "DENY",
                            {"code": "STALE_PATCH", "patch_id": patch_id, "path": entry["path"]},
                        )
                        raise BridgeError(
                            f"stale patch for {entry['path']}: rename destination was created after preview",
                            "STALE_PATCH",
                        )
                fresh.append({**entry, "base_bytes": current, "base_mode": mode})

        undo_files: list[dict[str, Any]] = []
        for entry in fresh:
            undo_files.append(
                {
                    "path": entry["path"],
                    "action": entry["action"],
                    "base_sha256": entry["base_sha256"],
                    "applied_sha256": entry["new_sha256"],
                    "original_b64": (
                        base64.b64encode(entry["base_bytes"]).decode("ascii")
                        if entry["base_bytes"] is not None
                        else None
                    ),
                    "mode": entry["base_mode"],
                    "rename_to": entry.get("rename_to"),
                }
            )
        undo_record = {
            "version": 1,
            "patch_id": patch_id,
            "status": "applied",
            "created_at": record["created_at"],
            "applied_at": utc_now(),
            "files": undo_files,
        }
        undo_path = self._record_path(patch_id)
        self._write_undo_record(undo_path, undo_record)

        applied: list[dict[str, Any]] = []
        try:
            for entry in fresh:
                target = entry["target"]
                action = entry["action"]
                if action == "delete":
                    target.unlink()
                    applied.append(entry)
                elif action == "rename":
                    rename_target = entry.get("rename_target")
                    assert isinstance(rename_target, Path)
                    new_bytes = entry["new_bytes"]
                    assert new_bytes is not None
                    _atomic_write_bytes(rename_target, new_bytes, mode=entry["base_mode"])
                    try:
                        target.unlink()
                    except Exception:
                        try:
                            rename_target.unlink()
                        except OSError:
                            pass
                        raise
                    applied.append(entry)
                else:
                    new_bytes = entry["new_bytes"]
                    assert new_bytes is not None
                    mode = entry["base_mode"] if action == "update" else 0o644
                    _atomic_write_bytes(target, new_bytes, mode=mode)
                    applied.append(entry)
        except Exception as exc:  # noqa: BLE001 - rolled back and reported
            self._restore_entries(applied)
            try:
                undo_path.unlink()
            except OSError:
                pass
            self._audit(
                "ide_patch_apply",
                "DENY",
                {"code": "PATCH_APPLY_FAILED", "patch_id": patch_id},
            )
            raise BridgeError(
                f"patch apply failed and was rolled back: {type(exc).__name__}: {str(exc)[:200]}",
                "PATCH_APPLY_FAILED",
            ) from exc

        with self._lock:
            record["status"] = "applied"
            record["applied_at"] = undo_record["applied_at"]
        self._audit(
            "ide_patch_apply",
            "ALLOW",
            {"patch_id": patch_id, "files": [entry["path"] for entry in fresh]},
        )
        return {
            "patch_id": patch_id,
            "status": "applied",
            "applied": [
                {
                    "path": entry["path"],
                    "action": entry["action"],
                    "rename_to": entry.get("rename_to"),
                    "sha256": entry["new_sha256"],
                    "bytes": len(entry["new_bytes"]) if entry["new_bytes"] is not None else 0,
                }
                for entry in fresh
            ],
            "undo_available": True,
            "applied_at": undo_record["applied_at"],
        }

    def patch_undo(self, patch_id: str, approve: bool = False) -> dict[str, Any]:
        with self._patch_op_lock:
            return self._patch_undo_locked(patch_id, approve=approve)

    def _patch_undo_locked(self, patch_id: str, approve: bool = False) -> dict[str, Any]:
        self.ws._require_live("ide_patch_undo", write=True)
        undo_path = self._record_path(patch_id)
        if not undo_path.is_file():
            raise BridgeError(f"no undo record for patch: {patch_id}", "PATCH_NOT_FOUND")
        try:
            record = json.loads(undo_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BridgeError(f"cannot read undo record: {type(exc).__name__}", "PATCH_NOT_FOUND") from exc
        if not isinstance(record, dict) or record.get("status") != "applied":
            raise BridgeError(f"patch is not active: {patch_id}", "PATCH_NOT_FOUND")
        raw_files = record.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            raise BridgeError("undo record has no files", "PATCH_NOT_FOUND")
        resolved: list[dict[str, Any]] = []
        for item in raw_files:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise BridgeError("undo record is invalid", "PATCH_NOT_FOUND")
            target = self.ws.resolve(item["path"])
            self.ws._require_write_scope(
                "ide_patch_undo", target, approve, patch_id=patch_id
            )
            try:
                original = (
                    base64.b64decode(item["original_b64"])
                    if item.get("original_b64") is not None
                    else None
                )
            except Exception as exc:  # noqa: BLE001
                raise BridgeError("undo record has invalid original content", "PATCH_NOT_FOUND") from exc
            undo_entry: dict[str, Any] = {
                "path": item["path"],
                "action": item.get("action"),
                "applied_sha256": item.get("applied_sha256"),
                "original": original,
                "mode": item.get("mode"),
                "target": target,
            }
            if item.get("action") == "rename":
                rename_to = item.get("rename_to")
                if not isinstance(rename_to, str) or not rename_to:
                    raise BridgeError("undo record has no rename destination", "PATCH_NOT_FOUND")
                rename_target = self.ws.resolve(rename_to)
                self.ws._require_write_scope(
                    "ide_patch_undo", rename_target, approve, patch_id=patch_id
                )
                undo_entry["rename_target"] = rename_target
                undo_entry["rename_to"] = rename_to
            resolved.append(undo_entry)
        # Stale-undo check across all paths before touching any file.
        for item in resolved:
            target = item["target"]
            action = item["action"]
            if action == "create":
                if not target.is_file() or _sha256_bytes(target.read_bytes()) != item["applied_sha256"]:
                    self._audit("ide_patch_undo", "DENY", {"code": "STALE_UNDO", "patch_id": patch_id, "path": item["path"]})
                    raise BridgeError(
                        f"cannot undo {item['path']}: file changed or removed after apply",
                        "STALE_UNDO",
                    )
            elif action == "update":
                if not target.is_file() or _sha256_bytes(target.read_bytes()) != item["applied_sha256"]:
                    self._audit("ide_patch_undo", "DENY", {"code": "STALE_UNDO", "patch_id": patch_id, "path": item["path"]})
                    raise BridgeError(
                        f"cannot undo {item['path']}: file changed after apply",
                        "STALE_UNDO",
                    )
            elif action == "delete":
                if target.exists() or target.is_symlink():
                    self._audit("ide_patch_undo", "DENY", {"code": "STALE_UNDO", "patch_id": patch_id, "path": item["path"]})
                    raise BridgeError(
                        f"cannot undo {item['path']}: path was recreated after apply",
                        "STALE_UNDO",
                    )
            elif action == "rename":
                rename_target = item.get("rename_target")
                if (
                    not isinstance(rename_target, Path)
                    or target.exists()
                    or target.is_symlink()
                    or not rename_target.is_file()
                    or _sha256_bytes(rename_target.read_bytes()) != item["applied_sha256"]
                ):
                    self._audit("ide_patch_undo", "DENY", {"code": "STALE_UNDO", "patch_id": patch_id, "path": item["path"]})
                    raise BridgeError(
                        f"cannot undo rename {item['path']}: files changed after apply",
                        "STALE_UNDO",
                    )
        restored: list[str] = []
        removed: list[str] = []
        rollback_stack: list[dict[str, Any]] = []
        try:
            for item in resolved:
                target = item["target"]
                action = item["action"]
                if action == "create":
                    current = target.read_bytes() if target.is_file() else None
                    target.unlink()
                    rollback_stack.append({"target": target, "base_bytes": current, "base_mode": item["mode"]})
                    removed.append(item["path"])
                elif action == "rename":
                    rename_target = item.get("rename_target")
                    assert isinstance(rename_target, Path)
                    current = rename_target.read_bytes() if rename_target.is_file() else None
                    original = item["original"]
                    assert original is not None
                    _atomic_write_bytes(target, original, mode=item["mode"])
                    rollback_stack.append({"target": target, "base_bytes": None, "base_mode": item["mode"]})
                    rename_target.unlink()
                    rollback_stack.append({"target": rename_target, "base_bytes": current, "base_mode": item["mode"]})
                    restored.append(item["path"])
                    removed.append(str(item.get("rename_to")))
                else:
                    current = target.read_bytes() if target.is_file() else None
                    original = item["original"]
                    assert original is not None
                    _atomic_write_bytes(target, original, mode=item["mode"])
                    rollback_stack.append({"target": target, "base_bytes": current, "base_mode": item["mode"]})
                    restored.append(item["path"])
        except Exception as exc:  # noqa: BLE001
            self._restore_entries(rollback_stack)
            self._audit("ide_patch_undo", "DENY", {"code": "UNDO_FAILED", "patch_id": patch_id})
            raise BridgeError(
                f"undo failed and was rolled back: {type(exc).__name__}: {str(exc)[:200]}",
                "UNDO_FAILED",
            ) from exc
        record["status"] = "undone"
        record["undone_at"] = utc_now()
        self._write_undo_record(undo_path, record)
        self._audit(
            "ide_patch_undo",
            "ALLOW",
            {"patch_id": patch_id, "restored": restored, "removed": removed},
        )
        return {
            "patch_id": patch_id,
            "status": "undone",
            "restored": restored,
            "removed": removed,
            "undone_at": record["undone_at"],
        }


__all__ = ["EditingService"]
