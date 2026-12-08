"""Run the local MCP IDE: python -m ide_server (bound to 127.0.0.1)."""

from __future__ import annotations

import sys

import uvicorn

from .app import create_app
from .config import LOOPBACK_HOSTS, ConfigError, load_settings


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"MCP IDE configuration error: {exc}", file=sys.stderr)
        return 2
    if settings.host not in LOOPBACK_HOSTS:
        print("refusing to start: host must be loopback (127.0.0.1)", file=sys.stderr)
        return 2

    app = create_app(settings)
    print(
        f"MCP IDE LIVE backend on http://{settings.host}:{settings.port} "
        f"repo={settings.repo_root} work_dir={settings.work_dir} "
        f"read_only={settings.read_only} kill_switch={settings.kill_switch}",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
