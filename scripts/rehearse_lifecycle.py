"""Clean-dir archive verification and install/upgrade/rollback/uninstall rehearsal."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    """Run subprocess and raise with stdout/stderr on failure."""
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Command failed ({res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout


def main() -> int:
    """Execute full clean-dir lifecycle rehearsal and print JSON evidence."""
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    archive_name = f"tim-mcp-bridge-{version}.tar.gz"
    archive_path = REPO_ROOT / "dist" / archive_name
    sums_path = REPO_ROOT / "dist" / "SHA256SUMS"

    expected_line = sums_path.read_text(encoding="utf-8").strip()
    expected_sha, listed_name = expected_line.split()
    actual_sha = sha256_file(archive_path)
    if listed_name != archive_name or actual_sha != expected_sha:
        raise RuntimeError("Archive SHA256SUMS verification failed")

    rehearsal_root = REPO_ROOT / ".rehearsal_tmp"
    shutil.rmtree(rehearsal_root, ignore_errors=True)
    rehearsal_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = rehearsal_root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["TMPDIR"] = str(tmp_dir)

    try:
        extract_base = rehearsal_root / "extracted"
        extract_base.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive_path, "r:gz") as tf:
            tf.extractall(extract_base, filter="data")

        shipped_dir = extract_base / f"tim-mcp-bridge-{version}"
        manifest = json.loads((shipped_dir / "MANIFEST.json").read_text(encoding="utf-8"))
        for rel, digest in manifest["files"].items():
            f_path = shipped_dir / rel
            if not f_path.is_file() or sha256_file(f_path) != digest:
                raise RuntimeError(f"Manifest checksum mismatch for {rel}")

        # Install extracted release into isolated venv using shipped uv.lock (offline)
        venv_dir = rehearsal_root / "venv"
        sync_env = dict(env)
        sync_env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)
        run(
            [
                "uv",
                "sync",
                "--frozen",
                "--offline",
                "--python",
                "/usr/bin/python3",
            ],
            cwd=shipped_dir,
            env=sync_env,
        )
        venv_python = venv_dir / "bin" / "python"

        # Verify version parity across VERSION, installed metadata, MCP capability, and dashboard
        parity_out = run(
            [
                str(venv_python),
                "-c",
                (
                    "import json; from importlib.metadata import version; "
                    "from bridge.server import bridge_capabilities; "
                    "from bridge.version import get_version; "
                    "print(json.dumps({'pkg': version('tim-mcp-bridge'), "
                    "'runtime': get_version(), "
                    "'mcp': bridge_capabilities()['version']}))"
                ),
            ],
            cwd=shipped_dir,
            env=env,
        )
        parity = json.loads(parity_out)
        if not (version == parity["pkg"] == parity["runtime"] == parity["mcp"]):
            raise RuntimeError(f"Version parity mismatch: {version} vs {parity}")

        # Verify shipped dashboard /api/status version parity
        dash_code = (
            "import threading, httpx; "
            "from bridge.dashboard import start_dashboard_server; "
            "from bridge.policy import BridgeConfig; "
            "srv = start_dashboard_server("
            "BridgeConfig(mode='simulated'), host='127.0.0.1', port=0); "
            "t = threading.Thread(target=srv.serve_forever, daemon=True); t.start(); "
            "r = httpx.get("
            "f'http://127.0.0.1:{srv.server_address[1]}/api/status', timeout=2.0); "
            "srv.shutdown(); srv.server_close(); "
            "print(r.json()['version'])"
        )
        dash_out = run(
            [str(venv_python), "-c", dash_code],
            cwd=shipped_dir,
            env=env,
        ).strip()
        if dash_out != version:
            raise RuntimeError(f"Dashboard version mismatch: {dash_out} != {version}")

        # Run shipped unit & fault tests from extracted archive using locked venv
        test_out = run(
            [
                str(venv_python),
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:randomly",
                "--basetemp",
                str(tmp_dir / "pytest"),
                "tests/unit",
                "tests/fault",
            ],
            cwd=shipped_dir,
            env=env,
        )

        # Run shipped live integration tests if LM Studio is reachable
        integration_summary = "skipped: live LM Studio not reachable at 127.0.0.1:1234"
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", 1234, timeout=1.5)
            conn.request("GET", "/v1/models")
            resp = conn.getresponse()
            if resp.status == 200:
                resp.read()
                int_out = run(
                    [
                        str(venv_python),
                        "-m",
                        "pytest",
                        "-q",
                        "-p",
                        "no:randomly",
                        "--basetemp",
                        str(tmp_dir / "pytest_int"),
                        "tests/integration",
                    ],
                    cwd=shipped_dir,
                    env=env,
                )
                integration_summary = int_out.strip().splitlines()[-1]
        except (http.client.HTTPException, TimeoutError, OSError):
            pass
        finally:
            if conn is not None:
                conn.close()

        # Seed rehearsal SQLite DB before upgrade to verify persistence across upgrade & rollback
        rehearsal_db = rehearsal_root / "data" / "memory.db"
        seed_code = (
            "from pathlib import Path; "
            "from bridge.memory import MemoryService; "
            f"m = MemoryService(Path({str(rehearsal_db)!r})); "
            "p = m.propose(namespace='rehearsal', operation='create', "
            "key='lifecycle_fact', value='survived_upgrade_rollback', source='rehearsal'); "
            "m.approve_proposal(p['proposal_id'], decided_by='rehearsal')"
        )
        run([str(venv_python), "-c", seed_code], cwd=shipped_dir, env=env)

        # Rehearse Upgrade -> Rollback -> Post-Rollback Functional Check -> Uninstall
        upgrade_src = rehearsal_root / "upgrade_src"
        shutil.copytree(shipped_dir, upgrade_src)
        (upgrade_src / "VERSION").write_text("0.1.1-rehearsal\n", encoding="utf-8")
        pyp = (upgrade_src / "pyproject.toml").read_text(encoding="utf-8")
        (upgrade_src / "pyproject.toml").write_text(
            pyp.replace('version = "0.1.0"', 'version = "0.1.1rc0"'), encoding="utf-8"
        )
        run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_python),
                "--offline",
                "--no-deps",
                "--reinstall",
                str(upgrade_src),
            ],
            env=env,
        )
        upgraded_ver = run(
            [
                str(venv_python),
                "-c",
                "from importlib.metadata import version; print(version('tim-mcp-bridge'))",
            ],
            cwd=rehearsal_root,
            env=env,
        ).strip()

        # Rollback to qualified 0.1.0 archive
        run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_python),
                "--offline",
                "--no-deps",
                "--reinstall",
                str(shipped_dir),
            ],
            env=env,
        )
        rolled_back_ver = run(
            [
                str(venv_python),
                "-c",
                "from importlib.metadata import version; print(version('tim-mcp-bridge'))",
            ],
            cwd=rehearsal_root,
            env=env,
        ).strip()
        if rolled_back_ver != version:
            raise RuntimeError(f"Rollback failed: {rolled_back_ver} != {version}")

        # Functional post-rollback verification (bridge capabilities, SQLite persistence, dashboard)
        post_rollback_code = (
            "import json, threading, httpx; "
            "from pathlib import Path; "
            "from bridge.memory import MemoryService; "
            "from bridge.server import bridge_capabilities; "
            "from bridge.dashboard import start_dashboard_server; "
            "from bridge.policy import BridgeConfig; "
            "caps = bridge_capabilities(); "
            f"mem = MemoryService(Path({str(rehearsal_db)!r})); "
            "res = mem.search('rehearsal', 'lifecycle_fact'); "
            "srv = start_dashboard_server("
            "BridgeConfig(mode='simulated'), host='127.0.0.1', port=0); "
            "t = threading.Thread(target=srv.serve_forever, daemon=True); t.start(); "
            "r = httpx.get(f'http://127.0.0.1:{srv.server_address[1]}/api/status', timeout=2.0); "
            "srv.shutdown(); srv.server_close(); "
            "assert caps['version'] == "
            f"{version!r}; "
            "assert res['count'] == 1 and "
            "res['records'][0]['value'] == 'survived_upgrade_rollback'; "
            "assert r.status_code == 200 and r.json()['version'] == "
            f"{version!r}; "
            "print(json.dumps({'mcp_version': caps['version'], "
            "'db_count': res['count'], 'dash_status': r.status_code}))"
        )
        post_rollback_raw = run(
            [str(venv_python), "-c", post_rollback_code],
            cwd=shipped_dir,
            env=env,
        ).strip()
        post_rollback_check = json.loads(post_rollback_raw)

        # Uninstall cleanly
        run(["uv", "pip", "uninstall", "--python", str(venv_python), "tim-mcp-bridge"], env=env)
        check_uninstalled = subprocess.run(
            [str(venv_python), "-c", "import bridge"],
            capture_output=True,
            text=True,
            check=False,
        )
        if check_uninstalled.returncode == 0:
            raise RuntimeError("Package remained importable after uninstall")

        report = {
            "archive_sha256_verified": actual_sha,
            "manifest_files_verified": len(manifest["files"]),
            "version_parity": {**parity, "dashboard": dash_out},
            "shipped_unit_fault_summary": test_out.strip().splitlines()[-1],
            "shipped_integration_summary": integration_summary,
            "upgrade_version_observed": upgraded_ver,
            "rollback_version_observed": rolled_back_ver,
            "post_rollback_functional_check": post_rollback_check,
            "uninstall_verified": True,
        }
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0
    finally:
        shutil.rmtree(rehearsal_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
