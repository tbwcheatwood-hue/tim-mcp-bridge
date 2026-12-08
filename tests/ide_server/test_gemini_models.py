"""Gemini model listing: filtering, pagination, key handling, route guards."""

from __future__ import annotations

import asyncio
import json

import pytest

from ide_server.chat import ChatProxy
from ide_server.config import Settings
from ide_server.errors import IdeError


class FakeResponse:
    def __init__(self, status_code: int, payload: dict, headers: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class FakeClient:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = responses
        self.calls: list[dict] = []

    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def _install(monkeypatch: pytest.MonkeyPatch, responses: list[FakeResponse]) -> FakeClient:
    client = FakeClient(responses)
    monkeypatch.setattr(
        "ide_server.chat.httpx.AsyncClient", lambda *args, **kwargs: client
    )
    return client


def test_lists_only_generate_content_models(monkeypatch, settings):
    payload = {
        "models": [
            {
                "name": "models/gemini-3-flash-preview",
                "displayName": "Gemini 3 Flash",
                "supportedGenerationMethods": ["generateContent", "countTokens"],
                "inputTokenLimit": 1_000_000,
                "outputTokenLimit": 8192,
            },
            {
                "name": "models/text-embedding-004",
                "displayName": "Embedding 004",
                "supportedGenerationMethods": ["embedContent"],
            },
            {
                "name": "models/gemini-3.5-flash-lite",
                "displayName": "Gemini 3.5 Flash Lite",
                "supportedGenerationMethods": ["generateContent"],
            },
        ]
    }
    _install(monkeypatch, [FakeResponse(200, payload)])

    result = asyncio.run(ChatProxy(settings).gemini_models(api_key="unit-test-key"))

    assert result["mode"] == "LIVE"
    assert result["simulated"] is False
    assert result["key_source"] == "session-header"
    assert result["total_listed"] == 3
    assert result["count"] == 2
    assert [model["id"] for model in result["models"]] == [
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
    ]
    assert result["models"][0]["display_name"] == "Gemini 3 Flash"
    assert result["models"][0]["methods"] == ["generateContent", "countTokens"]


def test_follows_pagination(monkeypatch, settings):
    page_one = {
        "models": [
            {
                "name": "models/gemini-a",
                "supportedGenerationMethods": ["generateContent"],
            }
        ],
        "nextPageToken": "token-1",
    }
    page_two = {
        "models": [
            {
                "name": "models/gemini-b",
                "supportedGenerationMethods": ["generateContent"],
            }
        ]
    }
    client = _install(monkeypatch, [FakeResponse(200, page_one), FakeResponse(200, page_two)])

    result = asyncio.run(ChatProxy(settings).gemini_models(api_key="unit-test-key"))

    assert [model["id"] for model in result["models"]] == ["gemini-a", "gemini-b"]
    assert len(client.calls) == 2
    assert client.calls[0]["params"] == {"pageSize": 1000}
    assert client.calls[1]["params"]["pageToken"] == "token-1"
    assert client.calls[0]["headers"]["x-goog-api-key"] == "unit-test-key"


def test_missing_key_is_rejected_before_network(monkeypatch, settings):
    _install(monkeypatch, [FakeResponse(200, {"models": []})])
    with pytest.raises(IdeError) as excinfo:
        asyncio.run(ChatProxy(settings).gemini_models(api_key=None))
    assert excinfo.value.code == "GEMINI_KEY_MISSING"


def test_environment_key_wins_over_session_header(monkeypatch, settings):
    env_settings = Settings(
        repo_root=settings.repo_root,
        db_path=settings.db_path,
        bridge_cwd=settings.bridge_cwd,
        gemini_api_key="env-key-not-real",
    )
    client = _install(
        monkeypatch,
        [FakeResponse(200, {"models": [{"name": "models/gemini-a", "supportedGenerationMethods": ["generateContent"]}]})],
    )
    result = asyncio.run(ChatProxy(env_settings).gemini_models(api_key="session-key-not-real"))
    assert result["key_source"] == "environment"
    assert client.calls[0]["headers"]["x-goog-api-key"] == "env-key-not-real"


def test_quota_error_on_model_listing(monkeypatch, settings):
    _install(
        monkeypatch,
        [
            FakeResponse(
                429,
                {"error": {"code": 429, "message": "You exceeded your current quota."}},
                {"retry-after": "12"},
            )
        ],
    )
    with pytest.raises(IdeError) as excinfo:
        asyncio.run(ChatProxy(settings).gemini_models(api_key="unit-test-key"))
    assert excinfo.value.status == 429
    assert excinfo.value.code == "GEMINI_QUOTA_EXCEEDED"
    assert "retry after 12s" in excinfo.value.message.lower()
    assert "unit-test-key" not in excinfo.value.message


def test_route_requires_a_key(client):
    response = client.get("/api/chat/gemini/models")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "GEMINI_KEY_MISSING"


def test_route_blocked_by_kill_switch(client):
    client.post("/api/state", json={"kill_switch": True})
    response = client.get("/api/chat/gemini/models")
    assert response.status_code == 423
    assert response.json()["error"]["code"] == "KILL_SWITCH"