"""Single-source-of-truth version reader for tim-mcp-bridge."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path

_PACKAGE_NAME = "tim-mcp-bridge"


def get_version() -> str:
    """Return the bridge version from VERSION file or installed package metadata."""
    repo_version_file = Path(__file__).resolve().parents[2] / "VERSION"
    if repo_version_file.is_file():
        return repo_version_file.read_text(encoding="utf-8").strip()
    try:
        return pkg_version(_PACKAGE_NAME)
    except PackageNotFoundError:
        return "0.1.0"
