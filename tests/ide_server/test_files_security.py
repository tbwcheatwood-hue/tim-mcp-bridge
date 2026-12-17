"""Filesystem scoping and policy enforcement tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import unlock


def test_tree_lists_work_dir(client):
    response = client.get("/api/files")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "LIVE"
    assert body["simulated"] is False
    paths = {entry["path"] for entry in body["entries"]}
    assert "tim-mcp-bridge/GEMINI.md" in paths
    assert "tim-mcp-bridge/.gemini/settings.json" in paths
    assert all(not path.startswith(".git/") for path in paths)


def test_read_allowed_file(client):
    response = client.get("/api/file", params={"path": "tim-mcp-bridge/GEMINI.md"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "Standing rules" in body["content"]
    assert body["mode"] == "LIVE"
    assert body["untrusted_data"] is True


@pytest.mark.parametrize(
    "path",
    [
        "../../etc/passwd",
        "tim-mcp-bridge/../../etc/passwd",
        "/etc/passwd",
        "..\\..\\windows\\system32\\config\\sam",
        "C:\\Windows\\win.ini",
    ],
)
def test_traversal_and_absolute_paths_denied(client, path):
    response = client.get("/api/file", params={"path": path})
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["error"]["code"] in {
        "PATH_TRAVERSAL",
        "PATH_ABSOLUTE",
        "PATH_OUTSIDE_ROOT",
    }


def test_git_and_env_denied(client):
    git = client.get("/api/file", params={"path": ".git/config"})
    assert git.status_code == 403
    assert git.json()["error"]["code"] == "PATH_PROTECTED"

    env = client.get("/api/file", params={"path": ".env"})
    assert env.status_code == 403
    assert env.json()["error"]["code"] == "PATH_PROTECTED"


@pytest.mark.parametrize(
    "path",
    [
        ".secrets/bridge-http.env",
        "data/bridge_oauth.json",
        "tim-mcp-bridge/data/bridge_oauth.json",
    ],
)
def test_secret_store_paths_denied(client, repo: Path, path: str):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SECRET=1\n", encoding="utf-8")
    response = client.get("/api/file", params={"path": path})
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "PATH_PROTECTED"


def test_symlink_escaping_root_denied(client, repo: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("host secret\n")
    link = repo / "escape-link"
    link.symlink_to(outside, target_is_directory=True)

    response = client.get("/api/file", params={"path": "escape-link/secret.txt"})
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "PATH_OUTSIDE_ROOT"


def test_read_only_blocks_write(client, repo: Path):
    target = repo / "tim-mcp-bridge" / "GEMINI.md"
    before = target.read_text()
    response = client.put(
        "/api/file",
        json={"path": "tim-mcp-bridge/GEMINI.md", "content": "overwritten\n"},
    )
    assert response.status_code == 423, response.text
    assert response.json()["error"]["code"] == "READ_ONLY"
    assert target.read_text() == before


def test_kill_switch_blocks_write(client, repo: Path):
    unlock(client)
    response = client.post("/api/state", json={"kill_switch": True})
    assert response.status_code == 200
    response = client.put(
        "/api/file",
        json={"path": "tim-mcp-bridge/GEMINI.md", "content": "kill switch write\n"},
    )
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "KILL_SWITCH"
    assert "kill switch write" not in (repo / "tim-mcp-bridge" / "GEMINI.md").read_text()


def test_unlocked_write_hits_disk_and_audits(client, repo: Path):
    unlock(client)
    response = client.put(
        "/api/file",
        json={
            "path": "tim-mcp-bridge/.gemini/settings.json",
            "content": '{\n  "mcpServers": {}\n}\n',
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "written"
    assert body["path"] == "tim-mcp-bridge/.gemini/settings.json"
    assert (repo / "tim-mcp-bridge" / ".gemini" / "settings.json").read_text().startswith(
        '{\n  "mcpServers"'
    )
    audit = client.get("/api/audit").json()
    actions = [event["action"] for event in audit["events"]]
    assert any(action.startswith("file.write:") for action in actions)
    writes = [e for e in audit["events"] if e["action"].startswith("file.write:")]
    assert writes[0]["verdict"] == "ALLOW"


def test_protected_write_denied_even_when_unlocked(client, repo: Path):
    unlock(client)
    response = client.put("/api/file", json={"path": ".env", "content": "X=1\n"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PATH_PROTECTED"
    assert "X=1" not in (repo / ".env").read_text()


def test_create_new_file_inside_repo(client, repo: Path):
    unlock(client)
    response = client.put(
        "/api/file",
        json={"path": "tim-mcp-bridge/src/bridge/new_module.py", "content": "VALUE = 1\n"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True
    assert (repo / "tim-mcp-bridge" / "src" / "bridge" / "new_module.py").is_file()


def test_binary_read_rejected(client, repo: Path):
    binary = repo / "tim-mcp-bridge" / "blob.bin"
    binary.write_bytes(b"\x00\x01\x02binary")
    response = client.get("/api/file", params={"path": "tim-mcp-bridge/blob.bin"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BINARY_FILE"
