"""Read model directories and test gateway connectivity without mutating saved settings."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
from pydantic import ValidationError

from krim_agent.contracts import ServiceError
from krim_agent.model_gateway.contracts import GatewayModel
from krim_agent.providers.anthropic_protocol import (
    anthropic_endpoint,
    anthropic_headers,
)
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    _http_status_code,
)

_MAX_BYTES = 4 * 1024 * 1024
_MAX_MODELS = 2000
_UPSTREAM_AUTH = frozenset({401, 403})
_UPSTREAM_UNSUPPORTED = frozenset({404, 405})


def _models_request(config: OpenAICompatibleConfig) -> tuple[str, dict[str, str]]:
    key = config.api_key.get_secret_value()
    if config.wire_api == "anthropic":
        return (
            anthropic_endpoint(config.base_url, "/models"),
            anthropic_headers(key, accept="application/json"),
        )
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if key:
        headers["Authorization"] = "Bearer " + key
    return config.base_url.rstrip("/") + "/models", headers


def _extract_context_window(value: dict[str, Any]) -> int | None:
    for field in ("context_window_tokens", "context_window", "context_length", "max_input_tokens"):
        raw = value.get(field)
        if type(raw) is int and 1024 <= raw <= 10_000_000:
            return raw
    return None


async def discover_models(
    config: OpenAICompatibleConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    url, headers = _models_request(config)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=10),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            async with client.stream("GET", url, headers=headers) as response:
                if not response.is_success:
                    if response.status_code in _UPSTREAM_AUTH:
                        # Keep upstream auth failures distinct from Krim login failures.
                        raise ServiceError("provider_auth", 502)
                    if response.status_code in _UPSTREAM_UNSUPPORTED:
                        raise ServiceError("provider_models_unsupported", 502)
                    raise ServiceError("provider_http_error", 502)
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > _MAX_BYTES:
                        raise ServiceError("provider_response_limit", 502)
        payload = json.loads(raw)
    except httpx.TimeoutException:
        raise ServiceError("provider_timeout", 504) from None
    except httpx.HTTPError:
        raise ServiceError("provider_network", 502) from None
    except (ValueError, UnicodeError):
        raise ServiceError("provider_protocol", 502) from None
    values = payload.get("data") if isinstance(payload, dict) else None
    if values is None and isinstance(payload, dict) and isinstance(payload.get("models"), dict):
        values = [
            dict(value, id=model_id)
            for model_id, value in payload["models"].items()
            if isinstance(value, dict)
        ]
    if not isinstance(values, list) or len(values) > _MAX_MODELS:
        raise ServiceError("provider_protocol", 502)
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            continue
        model_id = value.get("id")
        display_name = value.get("name") or value.get("display_name") or model_id
        candidate: dict[str, Any] = {"id": model_id, "display_name": display_name}
        ctx = _extract_context_window(value)
        if ctx is not None:
            candidate["context_window_tokens"] = ctx
        try:
            model = GatewayModel.model_validate(candidate)
        except ValidationError:
            continue
        if model.id not in seen:
            seen.add(model.id)
            models.append(model.model_dump(mode="json"))
    return models


async def test_gateway_connection(
    config: OpenAICompatibleConfig,
    *,
    model_id: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run a bounded connectivity probe against a gateway draft without mutating state."""
    t0 = time.monotonic()
    key = config.api_key.get_secret_value()
    target_model = model_id or None

    if target_model is None:
        models = await discover_models(config, transport=transport)
        return {
            "ok": True,
            "protocol": config.wire_api,
            "model_id": None,
            "models_count": len(models),
            "latency_ms": round((time.monotonic() - t0) * 1000),
        }

    if config.wire_api == "anthropic":
        url = anthropic_endpoint(config.base_url, "/messages")
        headers = anthropic_headers(key, accept="application/json")
        body: dict[str, Any] = {
            "model": target_model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        }
    elif config.wire_api == "responses":
        url = config.base_url.rstrip("/") + "/responses"
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
        }
        if key:
            headers["Authorization"] = "Bearer " + key
        body = {
            "model": target_model,
            "input": "hi",
            "max_output_tokens": 16,
            "store": False,
            "stream": False,
        }
    else:
        url = config.base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
        }
        if key:
            headers["Authorization"] = "Bearer " + key
        body = {
            "model": target_model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "stream": False,
        }

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=10),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = await client.post(url, json=body, headers=headers)
            if 300 <= response.status_code < 400:
                raise ServiceError("provider_redirect", 502)
            if not response.is_success:
                code = _http_status_code(response.status_code)
                # Keep upstream auth failures distinct from Krim session auth (401).
                status = 502 if response.status_code in _UPSTREAM_AUTH else response.status_code
                if code == "provider_auth_error":
                    raise ServiceError("provider_auth", status)
                raise ServiceError(code, status)
    except ServiceError:
        raise
    except httpx.TimeoutException:
        raise ServiceError("provider_timeout", 504) from None
    except httpx.HTTPError:
        raise ServiceError("provider_network", 502) from None

    return {
        "ok": True,
        "protocol": config.wire_api,
        "model_id": target_model,
        "models_count": None,
        "latency_ms": round((time.monotonic() - t0) * 1000),
    }
