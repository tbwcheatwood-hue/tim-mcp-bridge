"""Tests for client profiles, setup wizard and LM Studio reference harness."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bridge.profiles import (  # noqa: E402
    get_profile,
    list_profiles,
    validate_profile_config,
)
from bridge.wizard import _write_profile_config  # noqa: E402

LAUNCHER = REPO.parent / "scripts" / "run_bridge.sh"
WIZARD_SCRIPT = REPO / "scripts" / "bridge_setup_wizard.py"
HARNESS_SCRIPT = REPO / "scripts" / "lmstudio_reference_agent.py"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_profiles_are_honest_and_explicit_about_lm_studio() -> None:
    profiles = {item["id"]: item for item in list_profiles()}
    assert {"source-forge", "freebuff", "generic-stdio", "lm-studio", "temu-borg"} <= set(profiles)
    assert profiles["source-forge"]["verification"] == "verified"
    assert profiles["generic-stdio"]["verification"] == "verified"
    assert profiles["lm-studio"]["verification"] == "conditional"
    assert profiles["temu-borg"]["verification"] == "unverified"
    lm_notes = " ".join(profiles["lm-studio"]["notes"]).lower()
    assert "not an mcp client" in lm_notes
    assert "model serving" in lm_notes
    for profile in profiles.values():
        assert profile["setup"]["env"]["BRIDGE_READ_ONLY"] == "true"
        assert profile["setup"]["args"] == []
        assert profile["verification"] in {"verified", "conditional", "unverified"}


def test_profile_config_validation_accepts_good_and_rejects_risky_config() -> None:
    good = {
        "mcpServers": {
            "tim-bridge": {
                "command": "/home/user/.local/bin/tim-mcp-bridge",
                "args": [],
                "env": {"BRIDGE_READ_ONLY": "true", "BRIDGE_WRITE_ALLOW": "app"},
            }
        }
    }
    accepted = validate_profile_config("generic-stdio", good)
    assert accepted["ok"] is True
    assert accepted["errors"] == []
    assert accepted["requires_approval_default"] is True

    secret = {
        "mcpServers": {
            "tim-bridge": {
                "command": "/home/user/.local/bin/tim-mcp-bridge",
                "env": {"OPENAI_API_KEY": "sk-secret-value"},
            }
        }
    }
    denied = validate_profile_config("freebuff", secret)
    assert denied["ok"] is False
    assert any("secret" in error.lower() for error in denied["errors"])

    shell = {
        "mcpServers": {
            "tim-bridge": {
                "command": "/bin/sh; rm -rf /",
                "args": ["--api-key", "abc"],
            }
        }
    }
    shell_result = validate_profile_config("source-forge", shell)
    assert shell_result["ok"] is False
    assert any("metacharacters" in error for error in shell_result["errors"])
    assert any("credentials" in error for error in shell_result["errors"])

    file_result = validate_profile_config("generic-stdio", {"foo": {}})
    assert file_result["ok"] is False

    unknown = validate_profile_config("does-not-exist", good)
    assert unknown["ok"] is False


def test_profile_config_file_validation(tmp_path: Path) -> None:
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "tim-bridge": {
                        "command": "~/.local/bin/tim-mcp-bridge",
                        "args": [],
                        "env": {"BRIDGE_READ_ONLY": "true"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    result = validate_profile_config("lm-studio", config)
    assert result["ok"] is True
    assert result["source"] == str(config)
    missing = validate_profile_config("lm-studio", tmp_path / "missing.json")
    assert missing["ok"] is False


def test_explicit_write_config_backs_up_and_refuses_silent_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "mcp.json"
    original = {
        "mcpServers": {
            "tim-bridge": {
                "command": "/old/launcher",
                "args": [],
                "env": {"BRIDGE_READ_ONLY": "true"},
            }
        }
    }
    target.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    refused = _write_profile_config("generic-stdio", target)
    assert refused["ok"] is False
    assert refused["written"] is False
    assert json.loads(target.read_text(encoding="utf-8")) == original

    fresh = tmp_path / "fresh" / "mcp.json"
    written = _write_profile_config("generic-stdio", fresh)
    assert written["ok"] is True and written["written"] is True
    assert written["backup"] is None
    parsed = json.loads(fresh.read_text(encoding="utf-8"))
    assert parsed["mcpServers"]["tim-bridge"]["env"]["BRIDGE_READ_ONLY"] == "true"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600

    replaced = _write_profile_config("freebuff", target, force=True)
    assert replaced["ok"] is True and replaced["written"] is True
    assert replaced["backup"] and Path(replaced["backup"]).is_file()


def test_wizard_default_is_no_write_and_real_handshake(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    (workspace / "app" / "main.py").write_text("print('hello')\n", encoding="utf-8")
    before = _snapshot(workspace)
    data_dir = tmp_path / "never-created-data"
    completed = subprocess.run(
        [
            str(WIZARD_SCRIPT),
            "--json",
            "--workspace",
            str(workspace),
            "--launcher",
            str(LAUNCHER),
            "--data-dir",
            str(data_dir),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = json.loads(completed.stdout)
    assert report["ok"] is True
    assert report["default_no_write"] is True
    assert report["mutation_test"] == {"requested": False, "performed": False}
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["mcp_handshake"]["ok"] is True
    assert checks["mcp_handshake"]["steps"]["ide_read_file"]["ok"] is True
    assert "operator_confirmation" not in checks
    assert _snapshot(workspace) == before
    assert not data_dir.exists()


def test_wizard_mutation_test_requires_flag_and_uses_disposable_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "readme.md").write_text("# live\n", encoding="utf-8")
    before = _snapshot(workspace)
    completed = subprocess.run(
        [
            str(WIZARD_SCRIPT),
            "--json",
            "--test-mutation",
            "--workspace",
            str(workspace),
            "--launcher",
            str(LAUNCHER),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = json.loads(completed.stdout)
    checks = {item["name"]: item for item in report["checks"]}
    mutation = checks["operator_confirmation"]
    assert mutation["ok"] is True
    assert mutation["performed"] is True
    assert mutation["disposable"] is True
    assert mutation["denied_code"] == "APPROVAL_REQUIRED"
    # In a non-interactive test the per-call operator confirmation must refuse
    # the write, not silently approve it.
    assert mutation["unattended_operator_refusal"] is True
    assert mutation["approved_code"] in {
        "OPERATOR_UNAVAILABLE",
        "OPERATOR_DECLINED",
        "OPERATOR_TIMEOUT",
    }
    assert mutation["content_matches"] is False
    assert report["mutation_test"] == {"requested": True, "performed": True}
    assert _snapshot(workspace) == before


def test_reference_harness_check_only_marks_unavailable_without_lm_studio() -> None:
    env = dict(os.environ)
    env["LMSTUDIO_BASE_URL"] = "http://127.0.0.1:9/v1"
    completed = subprocess.run(
        [str(HARNESS_SCRIPT), "--check-only"],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
        env=env,
    )
    assert completed.returncode == 2, completed.stdout + completed.stderr
    result = json.loads(completed.stdout)
    assert result["status"] == "unavailable"
    assert result["fixture"] is False
    assert result["live_model_tested"] is False
    assert result["lm_studio"]["available"] is False
    assert result["bridge"]["ok"] is True
