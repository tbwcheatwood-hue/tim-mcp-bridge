"""Loopback LM Studio proxy and server-keyed Gemini proxy.

API keys are read from the environment or a per-request loopback header, used in
memory, and never written to disk or audit records.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .config import LOOPBACK_HOSTS, Settings
from .errors import IdeError, ValidationError
from .security import redact_text

MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
ALLOWED_ROLES = frozenset({"system", "user", "assistant", "model"})
MAX_MESSAGES = 80
MAX_TOTAL_CHARS = 400_000
GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models"


def normalize_loopback_base(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError("base URL is required", "INVALID_BASE_URL")
    value = raw.strip().rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValidationError("base URL must use http or https", "INVALID_BASE_URL")
    if parsed.username or parsed.password:
        raise ValidationError("base URL must not embed credentials", "INVALID_BASE_URL")
    if parsed.query or parsed.fragment:
        raise ValidationError("base URL must not include a query or fragment", "INVALID_BASE_URL")
    if (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ValidationError(
            "only loopback LM Studio endpoints are allowed (127.0.0.1 / localhost)", "NON_LOOPBACK"
        )
    return value


def sanitize_messages(messages: Any) -> list[dict[str, str]]:
    if not isinstance(messages, list) or not messages:
        raise ValidationError("messages must be a non-empty list", "INVALID_MESSAGES")
    if len(messages) > MAX_MESSAGES:
        raise ValidationError(f"at most {MAX_MESSAGES} messages are allowed", "TOO_MANY_MESSAGES")
    cleaned: list[dict[str, str]] = []
    total = 0
    for item in messages:
        if not isinstance(item, dict):
            raise ValidationError("each message must be an object", "INVALID_MESSAGES")
        role = str(item.get("role", "")).strip().lower()
        content = item.get("content")
        if role not in ALLOWED_ROLES:
            raise ValidationError(f"unsupported message role {role!r}", "INVALID_ROLE")
        if not isinstance(content, str):
            raise ValidationError("message content must be a string", "INVALID_CONTENT")
        total += len(content)
        cleaned.append({"role": role, "content": content})
    if total > MAX_TOTAL_CHARS:
        raise ValidationError("conversation is too large", "CONVERSATION_TOO_LARGE")
    return cleaned


def validate_model(model: Any) -> str:
    text = str(model or "").strip()
    if not MODEL_RE.fullmatch(text):
        raise ValidationError("invalid model id", "INVALID_MODEL")
    return text


_GEMINI_STATUS_MAP: dict[int, tuple[str, int]] = {
    400: ("GEMINI_REQUEST_ERROR", 400),
    401: ("GEMINI_AUTH_ERROR", 502),
    403: ("GEMINI_AUTH_ERROR", 502),
    404: ("GEMINI_MODEL_NOT_FOUND", 404),
    429: ("GEMINI_QUOTA_EXCEEDED", 429),
}


def _retry_after_seconds(headers: Any) -> int | None:
    raw = headers.get("retry-after") if headers else None
    if isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
        return value if 0 <= value <= 3600 else None
    return None


def _gemini_http_error(response: Any, model: str | None = None) -> IdeError:
    """Translate a non-200 Gemini response into a concise, actionable error."""
    upstream = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            upstream = str((payload.get("error") or {}).get("message") or "")
    except (ValueError, AttributeError):
        upstream = ""
    if not upstream:
        upstream = response.text[:200]
    upstream = redact_text(upstream)[:240]

    status_code = int(getattr(response, "status_code", 502))
    code, status = _GEMINI_STATUS_MAP.get(status_code, ("GEMINI_UPSTREAM_ERROR", 502))
    target = f" for model {model}" if model else ""
    if code == "GEMINI_QUOTA_EXCEEDED":
        message = (
            f"Gemini quota or rate limit exceeded{target}. Check plan/billing and "
            "per-model limits, wait for the quota window to reset, switch models, or use LM Studio."
        )
    elif code == "GEMINI_AUTH_ERROR":
        message = (
            f"Gemini rejected the credential (HTTP {status_code}). Check the server's "
            "GEMINI_API_KEY or the session key."
        )
    elif code == "GEMINI_MODEL_NOT_FOUND":
        message = (
            f"Gemini model {model!r} was not found or is not available to this key."
            if model
            else "The Gemini model-listing endpoint was not found."
        )
    elif code == "GEMINI_REQUEST_ERROR":
        message = (
            f"Gemini rejected the request for model {model}."
            if model
            else "Gemini rejected the model-listing request."
        )
    else:
        message = f"Gemini API failed with HTTP {status_code}."

    retry_after = _retry_after_seconds(getattr(response, "headers", None))
    if retry_after is not None:
        message += f" Provider asks to retry after {retry_after}s."
    if upstream:
        message += f" Upstream: {upstream}"
    return IdeError(status, code, message)


class ChatProxy:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def lm_models(self, *, base_url: str | None, api_key: str | None) -> dict[str, Any]:
        base = normalize_loopback_base(base_url or self.settings.lm_studio_base_url)
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(f"{base}/models", headers=headers)
        except httpx.HTTPError as exc:
            raise IdeError(
                502,
                "LM_STUDIO_UNREACHABLE",
                f"LM Studio is unreachable at {base} ({redact_text(str(exc))[:160]})",
            ) from exc
        if response.status_code != 200:
            raise IdeError(
                502,
                "LM_STUDIO_ERROR",
                f"LM Studio returned HTTP {response.status_code}",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise IdeError(502, "LM_STUDIO_ERROR", "LM Studio returned malformed JSON") from exc
        models = [
            item.get("id")
            for item in (payload.get("data") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        return {
            "mode": "LIVE",
            "simulated": False,
            "provider": "lmstudio",
            "base_url": base,
            "models": models,
            "count": len(models),
            "untrusted_data": True,
        }

    async def lm_chat(
        self,
        *,
        base_url: str | None,
        api_key: str | None,
        model: str,
        messages: Any,
        temperature: Any = 0.2,
    ) -> dict[str, Any]:
        base = normalize_loopback_base(base_url or self.settings.lm_studio_base_url)
        clean_model = validate_model(model)
        clean_messages = [
            {"role": "assistant" if m["role"] == "model" else m["role"], "content": m["content"]}
            for m in sanitize_messages(messages)
        ]
        try:
            temp = float(temperature)
        except (TypeError, ValueError):
            temp = 0.2
        temp = min(max(temp, 0.0), 2.0)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = {"model": clean_model, "messages": clean_messages, "temperature": temp}
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(
                    f"{base}/chat/completions", headers=headers, json=body
                )
        except httpx.HTTPError as exc:
            raise IdeError(
                502,
                "LM_STUDIO_UNREACHABLE",
                f"LM Studio is unreachable at {base} ({redact_text(str(exc))[:160]})",
            ) from exc
        if response.status_code != 200:
            detail = redact_text(response.text[:200])
            raise IdeError(
                502, "LM_STUDIO_ERROR", f"LM Studio HTTP {response.status_code}: {detail}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise IdeError(502, "LM_STUDIO_ERROR", "LM Studio returned malformed JSON") from exc
        try:
            text = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise IdeError(502, "LM_STUDIO_EMPTY", "LM Studio returned no text") from exc
        if not isinstance(text, str) or not text.strip():
            raise IdeError(502, "LM_STUDIO_EMPTY", "LM Studio returned empty text")
        return {
            "mode": "LIVE",
            "simulated": False,
            "provider": "lmstudio",
            "model": clean_model,
            "text": text,
            "untrusted_data": True,
        }

    def _resolve_key(self, api_key: str | None) -> tuple[str, str]:
        """Return (key, source); the environment key always wins over a session key."""
        if self.settings.gemini_api_key:
            return self.settings.gemini_api_key.strip(), "environment"
        key = (api_key or "").strip()
        if not key:
            raise IdeError(
                400,
                "GEMINI_KEY_MISSING",
                "No Gemini key available: set GEMINI_API_KEY in the server environment or "
                "enter a session key in the UI.",
            )
        return key, "session-header"

    async def gemini(
        self,
        *,
        model: str,
        messages: Any,
        system: str | None,
        api_key: str | None,
    ) -> dict[str, Any]:
        key, key_source = self._resolve_key(api_key)
        clean_model = validate_model(model)
        clean_messages = sanitize_messages(messages)
        contents: list[dict[str, Any]] = []
        system_parts: list[str] = []
        if isinstance(system, str) and system.strip():
            system_parts.append(system[:100_000])
        for message in clean_messages:
            if message["role"] == "system":
                system_parts.append(message["content"])
                continue
            role = "model" if message["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": message["content"]}]})
        if not contents:
            raise ValidationError("at least one user message is required", "INVALID_MESSAGES")
        body: dict[str, Any] = {"contents": contents}
        if system_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        url = f"{GEMINI_ENDPOINT}/{quote(clean_model, safe='')}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise IdeError(
                502,
                "GEMINI_UNREACHABLE",
                f"Gemini API request failed ({redact_text(str(exc))[:160]})",
            ) from exc
        if response.status_code != 200:
            raise _gemini_http_error(response, clean_model)
        try:
            payload = response.json()
        except ValueError as exc:
            raise IdeError(502, "GEMINI_ERROR", "Gemini API returned malformed JSON") from exc

        candidates = payload.get("candidates") or []
        if not candidates:
            feedback = payload.get("promptFeedback") or {}
            reason = redact_text(str(feedback.get("blockReason") or "no candidates"))[:160]
            raise IdeError(502, "GEMINI_BLOCKED", f"Gemini returned no content ({reason})")
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text = "".join(
            part.get("text", "") for part in parts if isinstance(part, dict)
        ).strip()
        if not text:
            raise IdeError(502, "GEMINI_EMPTY", "Gemini returned empty text")
        return {
            "mode": "LIVE",
            "simulated": False,
            "provider": "gemini",
            "model": clean_model,
            "key_source": key_source,
            "text": text,
            "untrusted_data": True,
        }

    async def gemini_models(self, *, api_key: str | None = None) -> dict[str, Any]:
        """List the models this key can use for generateContent (paged, bounded)."""
        key, key_source = self._resolve_key(api_key)
        headers = {"Accept": "application/json", "x-goog-api-key": key}
        listed: list[dict[str, Any]] = []
        page_token: str | None = None

        async with httpx.AsyncClient(timeout=20.0) as client:
            for _ in range(5):
                params: dict[str, Any] = {"pageSize": 1000}
                if page_token:
                    params["pageToken"] = page_token
                try:
                    response = await client.get(GEMINI_ENDPOINT, headers=headers, params=params)
                except httpx.HTTPError as exc:
                    raise IdeError(
                        502,
                        "GEMINI_UNREACHABLE",
                        f"Gemini model listing failed ({redact_text(str(exc))[:160]})",
                    ) from exc
                if response.status_code != 200:
                    raise _gemini_http_error(response)
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise IdeError(
                        502, "GEMINI_ERROR", "Gemini returned malformed JSON"
                    ) from exc
                for item in payload.get("models") or []:
                    if not isinstance(item, dict):
                        continue
                    raw_name = str(item.get("name") or "").strip()
                    model_id = raw_name[7:] if raw_name.startswith("models/") else raw_name
                    if not model_id:
                        continue
                    methods = [
                        method
                        for method in (item.get("supportedGenerationMethods") or [])
                        if isinstance(method, str)
                    ]
                    listed.append(
                        {
                            "id": model_id,
                            "name": raw_name,
                            "display_name": item.get("displayName") or model_id,
                            "description": str(item.get("description") or "")[:400],
                            "methods": methods,
                            "input_token_limit": item.get("inputTokenLimit"),
                            "output_token_limit": item.get("outputTokenLimit"),
                            "version": item.get("version"),
                        }
                    )
                page_token = payload.get("nextPageToken")
                if not page_token:
                    break

        usable = [model for model in listed if "generateContent" in model["methods"]]
        usable.sort(key=lambda model: model["id"])
        return {
            "mode": "LIVE",
            "simulated": False,
            "provider": "gemini",
            "key_source": key_source,
            "count": len(usable),
            "total_listed": len(listed),
            "models": usable,
            "untrusted_data": True,
        }
