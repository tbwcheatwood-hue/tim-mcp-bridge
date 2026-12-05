"""Read-only Stage 9 security, hygiene, and version-parity audit script."""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from bridge.version import get_version

REPO_ROOT = Path(__file__).resolve().parents[1]
LITERAL_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def main() -> int:
    """Run read-only static checks across repository files and print JSON report."""
    findings: list[dict[str, str]] = []

    tracked_out = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "ls-files"],
        text=True,
    )
    tracked_files = [line.strip() for line in tracked_out.splitlines() if line.strip()]

    # 1. Version parity check
    version_file = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_version = str(pyproject["project"]["version"])
    runtime_version = get_version()
    if not (version_file == pkg_version == runtime_version):
        findings.append(
            {
                "id": "AUD-001",
                "severity": "high",
                "file": "VERSION",
                "detail": (
                    f"Version mismatch: VERSION={version_file}, "
                    f"pyproject={pkg_version}, runtime={runtime_version}"
                ),
            }
        )

    # 2. Gemini CLI project config check
    gemini_cfg_path = REPO_ROOT / ".gemini" / "settings.json"
    if gemini_cfg_path.is_file():
        gemini_cfg = json.loads(gemini_cfg_path.read_text(encoding="utf-8"))
        tim_lab = gemini_cfg.get("mcpServers", {}).get("tim-lab", {})
        if tim_lab.get("trust") is not False:
            findings.append(
                {
                    "id": "AUD-002",
                    "severity": "high",
                    "file": ".gemini/settings.json",
                    "detail": "tim-lab trust must be false",
                }
            )
        if not tim_lab.get("includeTools"):
            findings.append(
                {
                    "id": "AUD-003",
                    "severity": "medium",
                    "file": ".gemini/settings.json",
                    "detail": "includeTools allowlist missing",
                }
            )

    # 3. AST & pattern checks on src/bridge/*.py
    for py_path in sorted((REPO_ROOT / "src" / "bridge").rglob("*.py")):
        rel = str(py_path.relative_to(REPO_ROOT))
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in {"print", "eval", "exec"}:
                    findings.append(
                        {
                            "id": "AUD-SRC-CALL",
                            "severity": "high",
                            "file": f"{rel}:{node.lineno}",
                            "detail": f"Prohibited call {node.func.id}()",
                        }
                    )
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
                and node.attr == "stdout"
                and rel != "src/bridge/memory_admin.py"
            ):
                findings.append(
                    {
                        "id": "AUD-STDOUT",
                        "severity": "high",
                        "file": f"{rel}:{node.lineno}",
                        "detail": "sys.stdout reference outside CLI tool",
                    }
                )
        if re.search(r"follow_redirects\s*=\s*True", src):
            findings.append(
                {
                    "id": "AUD-REDIRECT",
                    "severity": "high",
                    "file": rel,
                    "detail": "follow_redirects=True found",
                }
            )
        if "shell=True" in src:
            findings.append(
                {
                    "id": "AUD-SHELL",
                    "severity": "critical",
                    "file": rel,
                    "detail": "shell=True found",
                }
            )

    # 4. Secret scan across all tracked files (excluding test redaction fixtures)
    for rel in tracked_files:
        if rel.startswith("tests/") or rel == "src/bridge/policy_patterns.py":
            continue
        p = REPO_ROOT / rel
        if p.is_file():
            content = p.read_text(encoding="utf-8", errors="ignore")
            if any(pat.search(content) for pat in LITERAL_SECRET_PATTERNS):
                findings.append(
                    {
                        "id": "AUD-SECRET",
                        "severity": "critical",
                        "file": rel,
                        "detail": "Potential secret-like pattern detected in tracked file",
                    }
                )

    unavailable_tools = [
        tool for tool in ("bandit", "pip-audit") if shutil.which(tool) is None
    ]

    report = {
        "tracked_file_count": len(tracked_files),
        "tracked_files": tracked_files,
        "versions": {
            "VERSION": version_file,
            "pyproject": pkg_version,
            "runtime": runtime_version,
        },
        "unavailable_external_tools": unavailable_tools,
        "findings_count": len(findings),
        "findings": findings,
    }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
