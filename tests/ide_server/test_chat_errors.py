"""Gemini upstream error translation (no network: fake httpx transport)."""

from __future__ import annotations

import asyncio
import json

import pytest

from ide_server.chat import ChatProxy
from ide_server.config import Settings
from ide_server.errors import IdeError

MODEL = "gemini-3-flash-preview"
MESSAGES = [{"role": "user", "content": "hi"}]


class FakeResponse:
    def __init__(self, status_code: int, payload: dict, headers: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class FakeClient:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def post(self, *args: object, **kwargs: object) -> FakeResponse:
        return self._response


def _call_with(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, response: FakeResponse
) -> IdeError:
    monkeypatch.setattr(
        "ide_server.chat.httpx.AsyncClient", lambda *args, **kwargs: FakeClient(response)
    )
    proxy = ChatProxy(settings)
    with pytest.raises(IdeError) as excinfo:
        asyncio.run(
            proxy.gemini(
                model=MODEL,
                messages=MESSAGES,
                system=None,
                api_key="unit-test-key-not-real",
            )
        )
    return excinfo.value


QUOTA_BODY = {
    "error": {
        "code": 429,
        "message": (
            "You exceeded your current quota, please check your plan and billing details. "
            "For more information on this error, head to: https://ai.dev/rate-limit."
        ),
    }
}


def test_429_maps_to_quota_error_with_retry_hint(monkeypatch, settings):
    error = _call_with(monkeypatch, settings, FakeResponse(429, QUOTA_BODY, {"retry-after": "30"}))
    assert error.status == 429
    assert error.code == "GEMINI_QUOTA_EXCEEDED"
    assert "quota" in error.message.lower()
    assert "retry after 30s" in error.message.lower()
    assert "LM Studio" in error.message
    assert "unit-test-key-not-real" not in error.message


def test_429_without_retry_header_still_actionable(monkeypatch, settings):
    error = _call_with(monkeypatch, settings, FakeResponse(429, QUOTA_BODY))
    assert error.code == "GEMINI_QUOTA_EXCEEDED"
    assert "retry after" not in error.message.lower()
    assert "plan/billing" in error.message.lower()


def test_400_maps_to_request_error(monkeypatch, settings):
    error = _call_with(
        monkeypatch, settings, FakeResponse(400, {"error": {"code": 400, "message": "bad payload"}})
    )
    assert error.status == 400
    assert error.code == "GEMINI_REQUEST_ERROR"
    assert "bad payload" in error.message


def test_auth_error_does_not_leak_key(monkeypatch, settings):
    error = _call_with(
        monkeypatch,
        settings,
        FakeResponse(403, {"error": {"code": 403, "message": "API key not valid. Please pass a valid API key."}}),
    )
    assert error.code == "GEMINI_AUTH_ERROR"
    assert error.status == 502
    assert "GEMINI_API_KEY" in error.message
    assert "unit-test-key-not-real" not in error.message


def test_404_maps_to_model_not_found(monkeypatch, settings):
    error = _call_with(
        monkeypatch, settings, FakeResponse(404, {"error": {"code": 404, "message": "model not found"}})
    )
    assert error.status == 404
    assert error.code == "GEMINI_MODEL_NOT_FOUND"
    assert MODEL in error.message


def test_server_error_maps_to_upstream_error(monkeypatch, settings):
    error = _call_with(
        monkeypatch, settings, FakeResponse(503, {"error": {"code": 503, "message": "overloaded"}})
    )
    assert error.status == 502
    assert error.code == "GEMINI_UPSTREAM_ERROR"
