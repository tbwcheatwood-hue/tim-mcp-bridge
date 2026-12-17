"""Immutable runtime configuration, validated before the server binds."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_WORK_DIR = "tim-mcp-bridge"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ConfigError(ValueError):
    """Raised when configuration would weaken the loopback-only guarantee."""


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean, got {raw!r}")


def _parse_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class Settings:
    """Fully resolved settings. Every path is validated to stay inside the repo."""

    repo_root: Path = PROJECT_ROOT
    work_dir: str = DEFAULT_WORK_DIR
    host: str = "127.0.0.1"
    port: int = 8787
    db_path: Path | None = None
    read_only: bool = True
    kill_switch: bool = False
    memory_propose_enabled: bool = False
    action_ttl_seconds: int = 60
    max_file_bytes: int = 1024 * 1024
    max_tree_entries: int = 2000
    tree_max_depth: int = 4
    lm_studio_base_url: str = "http://127.0.0.1:1234/v1"
    gemini_api_key: str | None = None
    bridge_module: str = "bridge.server"
    bridge_python: Path | None = None
    bridge_cwd: Path | None = None
    mcp_timeout_seconds: float = 12.0
    index_file: str = "tim_lab_mcp_ide.html"

    def __post_init__(self) -> None:
        root = Path(self.repo_root).expanduser().resolve()
        if not root.is_dir():
            raise ConfigError(f"repo root is not a directory: {root}")
        object.__setattr__(self, "repo_root", root)

        if self.host not in LOOPBACK_HOSTS:
            raise ConfigError(
                f"host must be loopback ({', '.join(sorted(LOOPBACK_HOSTS))}); got {self.host!r}"
            )
        if not 1 <= int(self.port) <= 65535:
            raise ConfigError("port must be between 1 and 65535")
        object.__setattr__(self, "port", int(self.port))

        work_dir = (self.work_dir or DEFAULT_WORK_DIR).strip().strip("/")
        if not work_dir or ".." in Path(work_dir).parts:
            raise ConfigError("work_dir must be a relative path inside the repository")
        work_path = (root / work_dir).resolve()
        if not work_path.is_relative_to(root):
            raise ConfigError("work_dir must resolve inside the repository")
        object.__setattr__(self, "work_dir", work_dir)

        explicit_bridge_cwd = self.bridge_cwd is not None
        bridge_cwd = (
            Path(self.bridge_cwd).expanduser().resolve()
            if explicit_bridge_cwd
            else work_path
        )
        if not explicit_bridge_cwd and not bridge_cwd.is_relative_to(root):
            raise ConfigError("bridge cwd must resolve inside the repository")
        object.__setattr__(self, "bridge_cwd", bridge_cwd)

        bridge_python = (
            Path(self.bridge_python).expanduser()
            if self.bridge_python is not None
            else bridge_cwd / ".venv" / "bin" / "python"
        )
        object.__setattr__(self, "bridge_python", bridge_python)

        explicit_db_path = self.db_path is not None
        db_path = (
            Path(self.db_path).expanduser()
            if explicit_db_path
            else root / "data" / "mcp_ide_memory.db"
        )
        db_path = db_path.resolve() if db_path.is_absolute() else (root / db_path).resolve()
        if not explicit_db_path and not db_path.is_relative_to(root):
            raise ConfigError("db_path must resolve inside the repository")
        object.__setattr__(self, "db_path", db_path)

        if not 5 <= int(self.action_ttl_seconds) <= 3600:
            raise ConfigError("action_ttl_seconds must be between 5 and 3600")
        object.__setattr__(self, "action_ttl_seconds", int(self.action_ttl_seconds))
        object.__setattr__(self, "memory_propose_enabled", bool(self.memory_propose_enabled))

        if not 0.5 <= float(self.mcp_timeout_seconds) <= 120.0:
            raise ConfigError("mcp_timeout_seconds must be between 0.5 and 120")
        object.__setattr__(self, "mcp_timeout_seconds", float(self.mcp_timeout_seconds))

        if not 1024 <= int(self.max_file_bytes) <= 8 * 1024 * 1024:
            raise ConfigError("max_file_bytes must be between 1 KiB and 8 MiB")
        object.__setattr__(self, "max_file_bytes", int(self.max_file_bytes))

        index_name = (self.index_file or "").strip()
        if not index_name or "/" in index_name or "\\" in index_name or index_name.startswith("."):
            raise ConfigError("index_file must be a plain file name inside the repo root")
        object.__setattr__(self, "index_file", index_name)


def load_settings() -> Settings:
    """Build settings from environment variables (secrets stay in memory only)."""
    root = Path(os.environ.get("IDE_REPO_ROOT", PROJECT_ROOT)).expanduser()
    bridge_dir = os.environ.get("IDE_BRIDGE_DIR", "").strip()
    return Settings(
        repo_root=root,
        work_dir=os.environ.get("IDE_WORK_DIR", DEFAULT_WORK_DIR),
        host=os.environ.get("IDE_HOST", "127.0.0.1"),
        port=_parse_int("IDE_PORT", 8787, 1, 65535),
        db_path=Path(os.environ["IDE_DB_PATH"]) if os.environ.get("IDE_DB_PATH") else None,
        bridge_cwd=Path(bridge_dir).expanduser() if bridge_dir else None,
        read_only=_parse_bool("IDE_READ_ONLY", True),
        kill_switch=_parse_bool("IDE_KILL_SWITCH", False),
        memory_propose_enabled=_parse_bool("BRIDGE_MEMORY_PROPOSE_ENABLED", False),
        action_ttl_seconds=_parse_int("IDE_ACTION_TTL_SECONDS", 60, 5, 3600),
        gemini_api_key=(os.environ.get("GEMINI_API_KEY") or None),
    )
