"""Build versioned release archive with MANIFEST.json and SHA256SUMS."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

INCLUDE_PATHS = (
    "GEMINI.md",
    "VERSION",
    "pyproject.toml",
    "uv.lock",
    ".gemini/settings.json",
    "src",
    "tests",
    "docs",
    "scripts",
)


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_files(root: Path) -> list[Path]:
    """Collect sorted release files excluding caches and bytecode."""
    files: list[Path] = []
    for rel in INCLUDE_PATHS:
        target = root / rel
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            for child in sorted(target.rglob("*")):
                if (
                    child.is_file()
                    and "__pycache__" not in child.parts
                    and child.suffix != ".pyc"
                ):
                    files.append(child)
    return sorted(set(files))


def main() -> int:
    """Create dist/tim-mcp-bridge-<version>.tar.gz and dist/SHA256SUMS."""
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    commit = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        text=True,
    ).strip()

    dist_dir = REPO_ROOT / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_name = f"tim-mcp-bridge-{version}.tar.gz"
    archive_path = dist_dir / archive_name

    files = collect_files(REPO_ROOT)
    manifest_files = {
        str(p.relative_to(REPO_ROOT)): sha256_file(p) for p in files
    }
    manifest = {
        "package": "tim-mcp-bridge",
        "version": version,
        "commit": commit,
        "built_at_utc": datetime.now(UTC).isoformat(),
        "file_count": len(manifest_files),
        "files": manifest_files,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    prefix = f"tim-mcp-bridge-{version}"
    with tarfile.open(archive_path, "w:gz") as tf:
        for path in files:
            rel = str(path.relative_to(REPO_ROOT))
            tf.add(path, arcname=f"{prefix}/{rel}")
        info = tarfile.TarInfo(name=f"{prefix}/MANIFEST.json")
        info.size = len(manifest_bytes)
        info.mode = 0o644
        import io

        tf.addfile(info, io.BytesIO(manifest_bytes))

    archive_sha = sha256_file(archive_path)
    sums_path = dist_dir / "SHA256SUMS"
    sums_path.write_text(f"{archive_sha}  {archive_name}\n", encoding="utf-8")

    out = {
        "archive_path": str(archive_path),
        "archive_sha256": archive_sha,
        "sums_path": str(sums_path),
        "version": version,
        "commit": commit,
        "file_count": len(manifest_files),
    }
    sys.stdout.write(json.dumps(out, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
