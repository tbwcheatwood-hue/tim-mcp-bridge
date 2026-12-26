"""Artifact records, safe preview servers and native application launches.

All state lives under the workspace data directory. Paths are always resolved
inside the workspace, protected/secret files and escaping symlinks are refused,
and previews bind to loopback only.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import mimetypes
import os
import posixpath
import re
import signal
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .workspace import BridgeError, Workspace, utc_now

PREVIEW_HOST = "127.0.0.1"
MAX_RETRIEVE_BYTES = 262_144
MAX_OUTPUT_CHARS = 20_000
MAX_NATIVE_SECONDS = 300
DEFAULT_NATIVE_SECONDS = 30
OUTPUT_DIR_NAMES = frozenset({"dist", "build", "public", "out", "target", "release", "www", "site", "bin"})
FORBIDDEN_DIRS = frozenset({".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws", ".venv", "venv", "node_modules", "__pycache__"})
PROTECTED_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
ENV_TEMPLATE_SUFFIXES = frozenset({"example", "sample", "template"})


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_forbidden_name(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env":
        return True
    if lowered.startswith(".env."):
        return lowered.rsplit(".", 1)[-1] not in ENV_TEMPLATE_SUFFIXES
    if lowered.endswith(PROTECTED_SUFFIXES):
        return True
    if lowered in {"id_rsa", "id_ed25519", "id_dsa", "id_ecdsa", "credentials", "credentials.json"}:
        return True
    return False


def _check_relative_parts(parts: tuple[str, ...]) -> None:
    lowered = tuple(part.lower() for part in parts)
    if any(part in FORBIDDEN_DIRS for part in lowered):
        raise BridgeError("path is protected (secret, VCS or dependency directory)", "PATH_DENIED")
    if lowered and _is_forbidden_name(lowered[-1]):
        raise BridgeError("path is protected (secret or key material)", "PATH_DENIED")


def _safe_path(ws: Workspace, raw: str | Path, *, allow_missing: bool = False) -> tuple[Path, str]:
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise BridgeError("path must be a non-empty string", "INVALID_ARGUMENT")
    text = str(raw)
    if "\x00" in text:
        raise BridgeError("path contains a NUL byte", "PATH_DENIED")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = ws.root / candidate
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise BridgeError(f"cannot resolve path: {type(exc).__name__}", "PATH_DENIED") from exc
    if not resolved.is_relative_to(ws.root):
        raise BridgeError("path escapes the workspace root", "PATH_DENIED")
    rel_path = resolved.relative_to(ws.root)
    if not rel_path.parts:
        raise BridgeError("refusing the workspace root itself", "PATH_DENIED")
    _check_relative_parts(rel_path.parts)
    if not allow_missing and not resolved.exists():
        raise BridgeError(f"path not found: {rel_path.as_posix()}", "NOT_FOUND")
    return resolved, rel_path.as_posix()


def _artifact_id(rel: str) -> str:
    return "art-" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temp = path.with_name(f".{path.name}.{os.urandom(3).hex()}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _decode_utf8_segment(data: bytes) -> tuple[str, int]:
    if not data:
        return "", 0
    try:
        return data.decode("utf-8"), len(data)
    except UnicodeDecodeError as exc:
        if exc.reason == "unexpected end of data" and exc.end == len(data):
            try:
                return data[: exc.start].decode("utf-8"), exc.start
            except UnicodeDecodeError:
                pass
        raise


class _PreviewHandler(BaseHTTPRequestHandler):
    server_version = "BridgePreview/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _resolve(self) -> tuple[Path | None, int]:
        root: Path = self.server.preview_root  # type: ignore[attr-defined]
        raw_path = urllib.parse.urlsplit(self.path).path
        decoded = urllib.parse.unquote(raw_path)
        if "\x00" in decoded:
            return None, 400
        normalized = posixpath.normpath("/" + decoded.lstrip("/"))
        if any(part == ".." for part in normalized.split("/")):
            return None, 403
        rel = normalized.lstrip("/")
        candidate = root if not rel else root / rel
        try:
            resolved = candidate.resolve()
        except OSError:
            return None, 404
        if not resolved.is_relative_to(root):
            return None, 403
        try:
            relative = resolved.relative_to(root)
            _check_relative_parts(tuple(part for part in relative.parts if part))
        except (ValueError, BridgeError):
            return None, 403
        return resolved, 200

    def _respond(self, send_body: bool) -> None:
        target, status = self._resolve()
        if target is None:
            body = b"Forbidden" if status == 403 else b"Not found"
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)
            return
        if target.is_dir():
            try:
                children = sorted(target.iterdir(), key=lambda path: path.name.lower())
            except OSError:
                children = []
            items: list[str] = []
            for child in children:
                try:
                    rel_child = child.resolve().relative_to(self.server.preview_root)  # type: ignore[attr-defined]
                    _check_relative_parts(tuple(part for part in rel_child.parts if part))
                except (ValueError, OSError, BridgeError):
                    continue
                name = child.name + ("/" if child.is_dir() else "")
                items.append(f'<li><a href="{html.escape(urllib.parse.quote(name))}">{html.escape(name)}</a></li>')
            body = (
                "<!DOCTYPE html><html><body><h1>Preview</h1><ul>"
                + "".join(items)
                + "</ul></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)
            return
        if not target.is_file():
            body = b"Not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)
            return
        try:
            handle = target.open("rb")
        except OSError:
            body = b"Cannot read file"
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)
            return
        with handle:
            try:
                size = os.fstat(handle.fileno()).st_size
            except OSError:
                size = 0
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if send_body:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

    def do_GET(self) -> None:  # noqa: N802
        self._respond(True)

    def do_HEAD(self) -> None:  # noqa: N802
        self._respond(False)


class _BoundedCapture:
    def __init__(self, max_chars: int = MAX_OUTPUT_CHARS) -> None:
        self.max_chars = max_chars
        self.max_bytes = max_chars * 4 + 64
        self._buffer = bytearray()
        self.total_bytes = 0
        self._lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self.total_bytes += len(chunk)
            self._buffer.extend(chunk)
            overflow = len(self._buffer) - self.max_bytes
            if overflow > 0:
                del self._buffer[:overflow]

    def text(self) -> tuple[str, bool, int]:
        with self._lock:
            raw = bytes(self._buffer)
            total = self.total_bytes
        text = raw.decode("utf-8", "replace")
        truncated = total > len(raw) or len(text) > self.max_chars
        if len(text) > self.max_chars:
            text = text[-self.max_chars :]
        return text, truncated, total


class ArtifactService:
    """Bounded artifact index, preview servers and native launch control."""

    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self._previews: dict[str, dict[str, Any]] = {}
        self._preview_lock = threading.Lock()
        self._natives: dict[str, dict[str, Any]] = {}
        self._native_lock = threading.Lock()
        self._index_lock = threading.Lock()

    # -- artifact index ------------------------------------------------------
    @property
    def _index_path(self) -> Path:
        return self.ws.data / "artifacts" / "index.json"

    def _load_index(self) -> dict[str, Any]:
        path = self._index_path
        if not path.is_file():
            return {"version": 1, "artifacts": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "artifacts": {}}
        if not isinstance(data, dict) or not isinstance(data.get("artifacts"), dict):
            return {"version": 1, "artifacts": {}}
        return data

    def _find_record(self, artifact_id: str | None = None, raw_path: str | None = None) -> tuple[str, dict[str, Any]] | None:
        with self._index_lock:
            data = self._load_index()
            artifacts = data["artifacts"]
            if artifact_id:
                record = artifacts.get(artifact_id)
                if isinstance(record, dict):
                    return artifact_id, record
                return None
            if raw_path:
                _resolved, rel = _safe_path(self.ws, raw_path, allow_missing=True)
                key = _artifact_id(rel)
                record = artifacts.get(key)
                if isinstance(record, dict):
                    return key, record
                for aid, item in artifacts.items():
                    if isinstance(item, dict) and item.get("path") == rel:
                        return str(aid), item
        return None

    def record_build_result(self, record: dict[str, Any]) -> dict[str, Any]:
        self.ws._require_live("artifact_list", write=False)
        if not isinstance(record, dict):
            raise BridgeError("build record must be an object", "INVALID_ARGUMENT")
        raw_artifacts = record.get("artifacts")
        if not isinstance(raw_artifacts, list):
            return {"recorded": 0, "artifact_ids": []}
        now = utc_now()
        entries: dict[str, dict[str, Any]] = {}
        for item in raw_artifacts:
            if not isinstance(item, dict) or not item.get("exists", True):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            try:
                resolved, rel = _safe_path(self.ws, raw_path, allow_missing=True)
            except BridgeError:
                continue
            if not resolved.is_file():
                continue
            try:
                size = resolved.stat().st_size
                sha = _sha256_file(resolved)
            except OSError:
                continue
            artifact_id = _artifact_id(rel)
            entries[artifact_id] = {
                "artifact_id": artifact_id,
                "path": rel,
                "kind": str(item.get("kind") or "file"),
                "pattern": item.get("pattern"),
                "bytes": size,
                "sha256": sha,
                "recorded_sha256": item.get("sha256") or sha,
                "run_id": record.get("run_id"),
                "operation": record.get("operation"),
                "project": record.get("project"),
                "task_id": record.get("task_id"),
                "variant": record.get("variant"),
                "plan_id": record.get("plan_id"),
                "plan_fingerprint": record.get("plan_fingerprint"),
                "build_fingerprint": record.get("plan_fingerprint")
                or hashlib.sha256(
                    json.dumps(
                        sorted(
                            (str(a.get("path")), str(a.get("sha256")))
                            for a in raw_artifacts
                            if isinstance(a, dict) and a.get("exists", True)
                        )
                    ).encode("utf-8")
                ).hexdigest(),
                "finished_at": record.get("finished_at"),
                "recorded_at": now,
            }
        if entries:
            with self._index_lock:
                data = self._load_index()
                data["artifacts"].update(entries)
                data["updated_at"] = now
                data["workspace_root"] = str(self.ws.root)
                _atomic_json(self._index_path, data)
        return {"recorded": len(entries), "artifact_ids": sorted(entries)}

    def index_existing_runs(self) -> dict[str, Any]:
        self.ws._require_live("artifact_list", write=False)
        indexed: set[str] = set()
        records = 0
        if self.ws.runs_path.is_file():
            try:
                with self.ws.runs_path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(record, dict):
                            continue
                        if record.get("kind") != "build":
                            continue
                        records += 1
                        result = self.record_build_result(record)
                        indexed.update(result["artifact_ids"])
                        if records >= 1000:
                            break
            except OSError as exc:
                raise BridgeError(f"cannot read run log: {type(exc).__name__}", "NOT_FOUND") from exc
        with self._index_lock:
            data = self._load_index()
            total = len(data["artifacts"])
        self.ws._audit("artifact_list", "ALLOW", {"indexed": len(indexed), "records": records})
        return {"ok": True, "build_records": records, "indexed": len(indexed), "total_artifacts": total}

    def list_artifacts(
        self,
        query: str | None = None,
        project: str | None = None,
        operation: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        self.ws._require_live("artifact_list", write=False)
        try:
            limit_value = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            raise BridgeError("limit must be an integer", "INVALID_ARGUMENT") from None
        offset = 0
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.strip():
                raise BridgeError("cursor must be a non-empty string", "INVALID_ARGUMENT")
            raw = cursor.strip()
            try:
                offset = int(raw.split(":", 1)[1] if raw.startswith("offset:") else raw)
            except ValueError:
                raise BridgeError("invalid cursor", "INVALID_ARGUMENT") from None
            if offset < 0:
                raise BridgeError("cursor must be non-negative", "INVALID_ARGUMENT")
        with self._index_lock:
            data = self._load_index()
        items = []
        q = query.lower() if isinstance(query, str) and query.strip() else None
        for record in data["artifacts"].values():
            if not isinstance(record, dict):
                continue
            if project is not None and record.get("project") != project:
                continue
            if operation is not None and record.get("operation") != operation:
                continue
            if q is not None:
                haystack = " ".join(
                    str(record.get(key) or "")
                    for key in ("path", "kind", "run_id", "project", "task_id", "variant", "operation")
                ).lower()
                if q not in haystack:
                    continue
            items.append(dict(record))
        items.sort(key=lambda item: (str(item.get("path")), str(item.get("run_id") or "")))
        page = items[offset : offset + limit_value]
        next_cursor = f"offset:{offset + limit_value}" if offset + limit_value < len(items) else None
        self.ws._audit(
            "artifact_list",
            "ALLOW",
            {"query": query, "project": project, "operation": operation, "count": len(page)},
        )
        return {
            "ok": True,
            "artifacts": page,
            "count": len(page),
            "total": len(items),
            "next_cursor": next_cursor,
            "observed_at": utc_now(),
        }

    def inspect_artifact(
        self,
        artifact_id: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        self.ws._require_live("artifact_inspect", write=False)
        if not artifact_id and not path:
            raise BridgeError("artifact_id or path is required", "INVALID_ARGUMENT")
        found = self._find_record(artifact_id=artifact_id, raw_path=path)
        if found is None:
            if artifact_id:
                raise BridgeError(f"unknown artifact: {artifact_id}", "ARTIFACT_NOT_FOUND")
            resolved, rel = _safe_path(self.ws, str(path))
            if not resolved.is_file():
                raise BridgeError(f"not a file: {rel}", "NOT_A_FILE")
            record = {
                "artifact_id": _artifact_id(rel),
                "path": rel,
                "kind": "file",
                "bytes": resolved.stat().st_size,
                "sha256": _sha256_file(resolved),
                "recorded_sha256": None,
                "indexed": False,
            }
        else:
            key, item = found
            record = dict(item)
            record["artifact_id"] = key
            record["indexed"] = True
        try:
            resolved, rel = _safe_path(self.ws, str(record.get("path")))
        except BridgeError as exc:
            self.ws._audit("artifact_inspect", "DENY", {"path": record.get("path"), "code": exc.code})
            raise
        exists = resolved.is_file()
        result = dict(record)
        result["path"] = rel
        result["exists"] = exists
        if not exists:
            result["verified"] = False
            result["changed"] = True
            result["current_sha256"] = None
            result["current_bytes"] = None
        else:
            current_bytes = resolved.stat().st_size
            current_sha = _sha256_file(resolved)
            recorded = record.get("sha256")
            changed = bool(record.get("indexed", True) and recorded and current_sha != recorded)
            result.update(
                {
                    "current_sha256": current_sha,
                    "current_bytes": current_bytes,
                    "changed": changed,
                    "verified": not changed,
                    "sha256": recorded or current_sha,
                }
            )
        result["inspected_at"] = utc_now()
        self.ws._audit(
            "artifact_inspect",
            "ALLOW",
            {"artifact_id": result.get("artifact_id"), "path": rel, "changed": result.get("changed")},
        )
        return result

    def retrieve_artifact(
        self,
        path: str,
        offset: int = 0,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        self.ws._require_live("artifact_retrieve", write=False)
        if not isinstance(path, str) or not path.strip():
            raise BridgeError("path is required", "INVALID_ARGUMENT")
        found = self._find_record(artifact_id=path) if path.startswith("art-") and "/" not in path else self._find_record(raw_path=path)
        resolved: Path
        if found is not None:
            key, item = found
            raw_path = str(item.get("path") or path)
            resolved, rel = _safe_path(self.ws, raw_path)
        else:
            resolved, rel = _safe_path(self.ws, path)
        if not resolved.is_file():
            raise BridgeError(f"not a file: {rel}", "NOT_A_FILE")
        size = resolved.stat().st_size
        if offset is None or not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise BridgeError("offset must be a non-negative integer", "INVALID_ARGUMENT")
        if offset > size:
            raise BridgeError(f"offset {offset} is past the end of {rel}", "INVALID_ARGUMENT")
        limit = MAX_RETRIEVE_BYTES
        if max_bytes is not None:
            if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
                raise BridgeError("max_bytes must be a positive integer", "INVALID_ARGUMENT")
            limit = max(1, min(max_bytes, MAX_RETRIEVE_BYTES))
        with resolved.open("rb") as handle:
            handle.seek(offset)
            blob = handle.read(min(limit, max(0, size - offset)))
        full_sha = _sha256_file(resolved)
        encoding = "utf-8"
        content: str | None = None
        raw_b64: str | None = None
        try:
            text, consumed = _decode_utf8_segment(blob)
            content = text
        except UnicodeDecodeError:
            encoding = "base64"
            consumed = len(blob)
            raw_b64 = base64.b64encode(blob).decode("ascii")
        segment_end = offset + consumed
        has_more = segment_end < size
        next_offset = segment_end if has_more else None
        segment_bytes = blob[:consumed]
        result = {
            "ok": True,
            "path": rel,
            "artifact_id": _artifact_id(rel),
            "bytes": size,
            "offset": offset,
            "end_offset": segment_end,
            "read_bytes": len(segment_bytes),
            "full_sha256": full_sha,
            "sha256": full_sha,
            "segment_sha256": hashlib.sha256(segment_bytes).hexdigest(),
            "encoding": encoding,
            "content": content,
            "base64": raw_b64,
            "truncated": not (offset == 0 and segment_end == size),
            "has_more": has_more,
            "next_offset": next_offset,
            "next_cursor": f"offset:{next_offset}" if next_offset is not None else None,
            "observed_at": utc_now(),
        }
        if found is not None:
            recorded = found[1].get("sha256")
            result["matches_recorded_sha256"] = bool(recorded and recorded == full_sha)
        self.ws._audit(
            "artifact_retrieve",
            "ALLOW",
            {"path": rel, "offset": offset, "read_bytes": len(segment_bytes)},
        )
        return result

    # -- preview -------------------------------------------------------------
    @staticmethod
    def _has_output_segment(parts: tuple[str, ...]) -> bool:
        return any(part.lower() in OUTPUT_DIR_NAMES for part in parts)

    def preview_start(
        self,
        directory: str | None = None,
        port: int = 0,
        approve: bool = False,
    ) -> dict[str, Any]:
        self.ws._require_live("build_preview_start", write=True)
        if directory is None:
            # Auto-detect an output directory inside an allowed project only.
            candidates: list[Path] = []
            for name in sorted(self.ws.write_allow):
                base = (self.ws.root / name).resolve()
                if base.is_dir() and base.is_relative_to(self.ws.root):
                    for child in ("dist", "build", "public", "out"):
                        candidate = base / child
                        if candidate.is_dir():
                            candidates.append(candidate)
            if not candidates:
                raise BridgeError(
                    "directory is required when no build output directory exists",
                    "INVALID_ARGUMENT",
                )
            serve_dir = candidates[0]
        else:
            serve_dir, _rel = _safe_path(self.ws, directory, allow_missing=True)
        if not serve_dir.is_dir():
            raise BridgeError("preview directory does not exist", "NOT_A_DIRECTORY")
        serve_root = serve_dir.resolve()
        if not serve_root.is_relative_to(self.ws.root) or serve_root == self.ws.root:
            raise BridgeError("preview directory escapes the workspace root", "PATH_DENIED")
        rel_parts = serve_root.relative_to(self.ws.root).parts
        if not self._has_output_segment(rel_parts):
            self.ws._audit("build_preview_start", "DENY", {"code": "PREVIEW_SOURCE_DENIED"})
            raise BridgeError(
                "refusing to serve project source; pass an approved build output directory (dist/build/public/out)",
                "PREVIEW_SOURCE_DENIED",
            )
        if self.ws.write_allow and rel_parts[0] not in self.ws.write_allow:
            self.ws._audit("build_preview_start", "DENY", {"code": "WRITE_SCOPE", "path": rel_parts[0]})
            raise BridgeError(
                "preview is limited to allowed projects: " + ", ".join(self.ws.write_allow),
                "WRITE_SCOPE",
            )
        if not isinstance(port, int) or isinstance(port, bool) or port < 0 or port > 65535:
            raise BridgeError("port must be an integer between 0 and 65535", "INVALID_ARGUMENT")
        rel_dir = serve_root.relative_to(self.ws.root).as_posix()
        self.ws._require_approval("build_preview_start", approve, rel_dir)
        handler = _PreviewHandler
        try:
            server = ThreadingHTTPServer((PREVIEW_HOST, port), handler)
        except OSError as exc:
            raise BridgeError(
                f"could not bind preview on {PREVIEW_HOST}:{port}: {exc}",
                "PREVIEW_BIND_FAILED",
            ) from exc
        server.daemon_threads = True
        server.preview_root = serve_root  # type: ignore[attr-defined]
        actual_port = int(server.server_address[1])
        preview_id = f"preview-{int(time.time())}-{os.urandom(3).hex()}"
        thread = threading.Thread(
            target=server.serve_forever,
            name=f"bridge-preview-{preview_id}",
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        thread.start()
        info = {
            "ok": True,
            "preview_id": preview_id,
            "host": PREVIEW_HOST,
            "port": actual_port,
            "url": f"http://{PREVIEW_HOST}:{actual_port}/",
            "directory": rel_dir,
            "root": rel_dir,
            "project": rel_parts[0] if rel_parts else ".",
            "status": "running",
            "bridge_started": True,
            "loopback_only": True,
        }
        with self._preview_lock:
            self._previews[preview_id] = {
                "server": server,
                "thread": thread,
                "info": info,
                "directory": rel_dir,
            }
        self.ws._audit(
            "build_preview_start",
            "ALLOW",
            {"preview_id": preview_id, "directory": rel_dir, "port": actual_port},
        )
        return info

    def preview_stop(self, preview_id: str, approve: bool = False) -> dict[str, Any]:
        self.ws._require_live("build_preview_stop", write=True)
        wanted = str(preview_id or "").strip()
        if not wanted:
            raise BridgeError("preview_id is required", "INVALID_ARGUMENT")
        with self._preview_lock:
            entry = self._previews.get(wanted)
        if entry is None:
            raise BridgeError(f"unknown preview_id: {wanted}", "PREVIEW_NOT_FOUND")
        self.ws._require_approval(
            "build_preview_stop",
            approve,
            wanted,
            project=str(entry["info"].get("project") or "."),
        )
        server: ThreadingHTTPServer = entry["server"]
        thread: threading.Thread = entry["thread"]
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)
        with self._preview_lock:
            self._previews.pop(wanted, None)
        self.ws._audit("build_preview_stop", "ALLOW", {"preview_id": wanted})
        return {"ok": True, "preview_id": wanted, "status": "stopped", "cleaned_up": not thread.is_alive()}

    def list_previews(self) -> dict[str, Any]:
        self.ws._require_live("artifact_preview_list", write=False)
        with self._preview_lock:
            items = [
                {**entry["info"], "alive": bool(entry["thread"].is_alive())}
                for entry in self._previews.values()
            ]
        return {"ok": True, "previews": items, "count": len(items)}

    def close(self) -> None:
        with self._preview_lock:
            entries = list(self._previews.values())
            self._previews.clear()
        for entry in entries:
            try:
                entry["server"].shutdown()
                entry["server"].server_close()
                entry["thread"].join(timeout=1.0)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        with self._native_lock:
            natives = list(self._natives.values())
        for entry in natives:
            process = entry.get("process")
            if process is not None and process.poll() is None:
                self._terminate_group(process)
            entry["running"] = False
        with self._native_lock:
            self._natives.clear()

    # -- native launches -----------------------------------------------------
    def _write_scope_for(self, tool: str, rel_parts: tuple[str, ...]) -> None:
        if not rel_parts:
            raise BridgeError("refusing the workspace root", "PATH_DENIED")
        if self.ws.write_allow and rel_parts[0] not in self.ws.write_allow:
            self.ws._audit(tool, "DENY", {"code": "WRITE_SCOPE", "path": rel_parts[0]})
            raise BridgeError(
                "execution is limited to: " + ", ".join(self.ws.write_allow),
                "WRITE_SCOPE",
            )

    @staticmethod
    def _terminate_group(process: subprocess.Popen[bytes]) -> None:
        def signal_group(sig: int) -> None:
            try:
                os.killpg(os.getpgid(process.pid), sig)
                return
            except (OSError, ProcessLookupError):
                pass
            try:
                process.send_signal(sig)
            except (OSError, ProcessLookupError):
                pass

        if process.poll() is not None:
            return
        signal_group(signal.SIGTERM)
        try:
            process.wait(timeout=1.0)
            return
        except subprocess.TimeoutExpired:
            pass
        signal_group(signal.SIGKILL)
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass

    @staticmethod
    def _pump(stream: Any, capture: _BoundedCapture) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                capture.feed(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def launch_native(
        self,
        path: str,
        args: list[str] | None = None,
        approve: bool = False,
        timeout_seconds: int = DEFAULT_NATIVE_SECONDS,
    ) -> dict[str, Any]:
        self.ws._require_live("native_launch", write=True)
        resolved, rel = _safe_path(self.ws, path)
        rel_parts = resolved.relative_to(self.ws.root).parts
        if not self._has_output_segment(rel_parts):
            raise BridgeError(
                "native launch is limited to build output directories (dist/build/target/out)",
                "LAUNCH_SCOPE",
            )
        if not resolved.is_file():
            raise BridgeError(f"not an executable file: {rel}", "NOT_A_FILE")
        if not os.access(resolved, os.X_OK):
            raise BridgeError(f"file is not executable: {rel}", "NOT_EXECUTABLE")
        if args is None:
            arg_list: list[str] = []
        elif isinstance(args, list) and all(isinstance(item, str) for item in args):
            arg_list = list(args)
        else:
            raise BridgeError("args must be a list of strings", "INVALID_ARGUMENT")
        for item in arg_list:
            if "\x00" in item or "\n" in item or "\r" in item:
                raise BridgeError("argument contains a control character", "INVALID_ARGUMENT")
        if (
            not isinstance(timeout_seconds, int)
            or isinstance(timeout_seconds, bool)
            or timeout_seconds < 1
            or timeout_seconds > MAX_NATIVE_SECONDS
        ):
            raise BridgeError(
                f"timeout_seconds must be between 1 and {MAX_NATIVE_SECONDS}",
                "INVALID_ARGUMENT",
            )
        self._write_scope_for("native_launch", rel_parts)
        self.ws._require_approval("native_launch", approve, rel)
        env = dict(self.ws._child_env())
        env["HOME"] = env.get("HOME", str(resolved.parent))
        try:
            process = subprocess.Popen(  # noqa: S603 - validated workspace executable argv
                [str(resolved), *arg_list],
                cwd=str(resolved.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise BridgeError(f"executable not found: {rel}: {exc}", "NOT_FOUND") from exc
        except OSError as exc:
            raise BridgeError(
                f"could not launch {rel}: {type(exc).__name__}: {str(exc)[:160]}",
                "LAUNCH_FAILED",
            ) from exc
        launch_id = f"launch-{int(time.time())}-{os.urandom(3).hex()}"
        out = _BoundedCapture()
        err = _BoundedCapture()
        threads: list[threading.Thread] = []
        for stream, capture, name in (
            (process.stdout, out, "stdout"),
            (process.stderr, err, "stderr"),
        ):
            thread = threading.Thread(
                target=self._pump,
                args=(stream, capture),
                name=f"bridge-native-{launch_id}-{name}",
                daemon=True,
            )
            thread.start()
            threads.append(thread)
        entry: dict[str, Any] = {
            "launch_id": launch_id,
            "path": rel,
            "argv": [str(resolved), *arg_list],
            "pid": process.pid,
            "process_group": process.pid,
            "started_at": utc_now(),
            "deadline": time.monotonic() + timeout_seconds,
            "timeout_seconds": timeout_seconds,
            "process": process,
            "stdout": out,
            "stderr": err,
            "threads": threads,
            "cancelled": False,
            "timed_out": False,
            "stopped": False,
        }
        with self._native_lock:
            self._natives[launch_id] = entry
        timer = threading.Timer(timeout_seconds, self._native_timeout, args=(launch_id,))
        timer.daemon = True
        timer.start()
        entry["timer"] = timer
        self.ws._audit(
            "native_launch",
            "ALLOW",
            {"launch_id": launch_id, "path": rel, "pid": process.pid},
        )
        return {
            "ok": True,
            "launch_id": launch_id,
            "path": rel,
            "pid": process.pid,
            "process_group": process.pid,
            "running": process.poll() is None,
            "status": "running" if process.poll() is None else "exited",
            "started": True,
            "observed_at": utc_now(),
        }

    def _native_timeout(self, launch_id: str) -> None:
        with self._native_lock:
            entry = self._natives.get(launch_id)
        if entry is None:
            return
        process = entry.get("process")
        if process is not None and process.poll() is None:
            entry["timed_out"] = True
            self._terminate_group(process)

    def _native_snapshot(self, launch_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        process: subprocess.Popen[bytes] = entry["process"]
        for thread in entry.get("threads", []):
            thread.join(timeout=0.05)
        exit_code = process.poll()
        stdout, stdout_truncated, stdout_bytes = entry["stdout"].text()
        stderr, stderr_truncated, stderr_bytes = entry["stderr"].text()
        running = exit_code is None
        if entry.get("timed_out"):
            status = "timed_out"
        elif entry.get("stopped"):
            status = "stopped"
        elif running:
            status = "running"
        elif exit_code == 0:
            status = "exited"
        else:
            status = "failed"
        return {
            "ok": True,
            "launch_id": launch_id,
            "path": entry["path"],
            "argv": list(entry["argv"]),
            "pid": entry["pid"],
            "process_group": entry["process_group"],
            "running": running,
            "status": status,
            "exit_code": exit_code,
            "started_at": entry["started_at"],
            "timeout_seconds": entry["timeout_seconds"],
            "cancelled": bool(entry.get("stopped")),
            "timed_out": bool(entry.get("timed_out")),
            "stdout": stdout,
            "stderr": stderr,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "observed_at": utc_now(),
        }

    def inspect_native(self, launch_id: str) -> dict[str, Any]:
        self.ws._require_live("native_launch", write=False)
        wanted = str(launch_id or "").strip()
        with self._native_lock:
            entry = self._natives.get(wanted)
        if entry is None:
            raise BridgeError(f"unknown launch_id: {wanted}", "LAUNCH_NOT_FOUND")
        return self._native_snapshot(wanted, entry)

    def list_native(self) -> dict[str, Any]:
        self.ws._require_live("native_launch", write=False)
        with self._native_lock:
            entries = list(self._natives.items())
        items = [self._native_snapshot(launch_id, entry) for launch_id, entry in entries]
        return {"ok": True, "launches": items, "count": len(items)}

    def stop_native(self, launch_id: str, approve: bool = False) -> dict[str, Any]:
        self.ws._require_live("native_stop", write=True)
        wanted = str(launch_id or "").strip()
        if not wanted:
            raise BridgeError("launch_id is required", "INVALID_ARGUMENT")
        with self._native_lock:
            entry = self._natives.get(wanted)
        if entry is None:
            raise BridgeError(f"unknown launch_id: {wanted}", "LAUNCH_NOT_FOUND")
        project = str(entry["path"]).split("/", 1)[0] or "."
        self.ws._require_approval("native_stop", approve, wanted, project=project)
        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()
        process: subprocess.Popen[bytes] = entry["process"]
        if process.poll() is None:
            entry["stopped"] = True
            self._terminate_group(process)
        for thread in entry.get("threads", []):
            thread.join(timeout=1.5)
        snapshot = self._native_snapshot(wanted, entry)
        self.ws._audit(
            "native_stop",
            "ALLOW",
            {"launch_id": wanted, "pid": entry["pid"], "status": snapshot["status"]},
        )
        return snapshot


__all__ = ["ArtifactService", "MAX_RETRIEVE_BYTES"]
