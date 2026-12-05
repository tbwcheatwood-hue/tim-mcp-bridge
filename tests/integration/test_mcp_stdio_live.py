"""Real end-to-end MCP stdio integration tests (live LM Studio + restart persistence)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from bridge.memory import MemoryService
from bridge.version import get_version

REPO_ROOT = Path(__file__).resolve().parents[2]


def _stdio_params(db_path: Path) -> StdioServerParameters:
    env = dict(os.environ)
    env["BRIDGE_MODE"] = "live"
    env["BRIDGE_MEMORY_DB"] = str(db_path)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "bridge.server"],
        cwd=str(REPO_ROOT),
        env=env,
    )


@pytest.mark.asyncio
async def test_live_mcp_stdio_and_lm_studio_cross_check(tmp_path: Path) -> None:
    """Verify real MCP stdio discovery, live LM Studio health/models, and policy rejections."""
    direct_v1 = httpx.get("http://127.0.0.1:1234/v1/models", timeout=3.0)
    direct_v0 = httpx.get("http://127.0.0.1:1234/api/v0/models", timeout=3.0)
    assert direct_v1.status_code == 200
    assert direct_v0.status_code == 200
    expected_count = len(direct_v1.json()["data"])
    expected_loaded = sorted(
        m["id"] for m in direct_v0.json()["data"] if m.get("state") == "loaded"
    )

    db_path = tmp_path / "live_test_memory.db"
    async with stdio_client(_stdio_params(db_path)) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.server_info.name == "tim-mcp-bridge"
            assert init.server_info.version == get_version()

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert names == {
                "bridge_capabilities",
                "service_status",
                "lm_studio_models",
                "memory_search",
                "memory_get",
                "memory_propose",
            }

            caps = json.loads((await session.call_tool("bridge_capabilities", {})).content[0].text)
            assert caps["version"] == get_version()
            assert caps["live"] is True
            assert caps["simulated"] is False
            assert caps["read_only_mode"] is True

            live_health = json.loads(
                (await session.call_tool("service_status", {"service_id": "lm-studio"})).content[
                    0
                ].text
            )
            assert live_health["status"] == "healthy"
            assert live_health["simulated"] is False
            assert live_health["model_count"] == expected_count

            live_models = json.loads(
                (await session.call_tool("lm_studio_models", {})).content[0].text
            )
            assert live_models["status"] == "healthy"
            assert live_models["simulated"] is False
            assert live_models["total_count"] == len(direct_v0.json()["data"])
            assert sorted(m["id"] for m in live_models["loaded_models"]) == expected_loaded

            unknown = json.loads(
                (await session.call_tool("service_status", {"service_id": "unknown-svc"})).content[
                    0
                ].text
            )
            assert unknown["status"] == "rejected"


@pytest.mark.asyncio
async def test_memory_acceptance_across_mcp_restarts_and_deletion(tmp_path: Path) -> None:
    """Stage 6 acceptance: propose -> approve -> fresh session read -> delete -> verify."""
    db_path = tmp_path / "acceptance_memory.db"

    # Session 1: propose fact
    async with stdio_client(_stdio_params(db_path)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            prop = json.loads(
                (
                    await session.call_tool(
                        "memory_propose",
                        {
                            "namespace": "acceptance",
                            "operation": "create",
                            "key": "harmless_fact",
                            "value": "ubuntu-26-04-lab",
                            "source": "integration-test",
                            "reason": "stage 6 live acceptance",
                        },
                    )
                )
                .content[0]
                .text
            )
            assert prop["status"] == "pending"
            before = json.loads(
                (
                    await session.call_tool(
                        "memory_search", {"namespace": "acceptance", "query": "harmless"}
                    )
                )
                .content[0]
                .text
            )
            assert before["count"] == 0

    # Operator approves out-of-band
    mem = MemoryService(db_path)
    approved = mem.approve_proposal(prop["proposal_id"], decided_by="tim")
    rec_id = approved["record_id"]

    # Session 2 (fresh process restart): retrieve and propose deletion
    async with stdio_client(_stdio_params(db_path)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            got = json.loads(
                (
                    await session.call_tool(
                        "memory_get", {"namespace": "acceptance", "record_id": rec_id}
                    )
                )
                .content[0]
                .text
            )
            assert got["found"] is True
            assert got["record"]["value"] == "ubuntu-26-04-lab"
            assert got["record"]["untrusted_data"] is True

            del_prop = json.loads(
                (
                    await session.call_tool(
                        "memory_propose",
                        {
                            "namespace": "acceptance",
                            "operation": "delete",
                            "key": "harmless_fact",
                            "record_id": rec_id,
                            "source": "integration-test",
                        },
                    )
                )
                .content[0]
                .text
            )
            assert del_prop["status"] == "pending"

    mem.approve_proposal(del_prop["proposal_id"], decided_by="tim")

    # Session 3 (fresh process restart): confirm deleted
    async with stdio_client(_stdio_params(db_path)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            after = json.loads(
                (
                    await session.call_tool(
                        "memory_get", {"namespace": "acceptance", "record_id": rec_id}
                    )
                )
                .content[0]
                .text
            )
            assert after["found"] is False
