#!/usr/bin/env python3
"""Executable wrapper for the Tim MCP Bridge setup/doctor wizard."""

from __future__ import annotations

import os
import sys
from pathlib import Path

BRIDGE_ROOT = Path(__file__).resolve().parents[1]
SRC = BRIDGE_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _listen_for_bridge_venv() -> None:
    if os.environ.get("BRIDGE_WIZARD_REEXEC") == "1":
        return
    try:
        import mcp  # noqa: F401

        return
    except Exception:
        pass
    venv_python = BRIDGE_ROOT / ".venv" / "bin" / "python"
    if venv_python.is_file() and os.access(venv_python, os.X_OK):
        env = dict(os.environ, BRIDGE_WIZARD_REEXEC="1")
        os.execve(str(venv_python), [str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]], env)


def main() -> int:
    _listen_for_bridge_venv()
    from bridge.wizard import run_wizard

    return run_wizard(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
