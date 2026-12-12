"""Native Anthropic Messages API streaming protocol adapter (httpx, zero extra deps).

Translates Krim's canonical Message/Tool schema to Anthropic `/v1/messages` SSE,
preserving every security/resource boundary of OpenAICompatibleProvider:
- bounded request/response/event/argument/tool-call limits
- leading pure-whitespace buffering before transient retry
- sanitized error codes (no upstream URL, key, or raw body leakage)
- Prompt Caching token accounting (`cache_read_input_tokens`, `cache_creation_input_tokens`)
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncGenerator, Callable, Sequence
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import JsonValue

from krim_agent.agent_sdk.host_media import HostImageMessage, validate_host_images
from krim_agent.contracts import Message, encoded, parse_json
from krim_agent.runtime.contracts import settled
from krim_agent.usage import TokenUsage

from .types import (
    ModelProgress,
    ModelStreamEvent,
    ModelText,
    ModelToolCall,
    ModelToolInput,
    ModelUsage,
)

if TYPE_CHECKING:
    from .openai_compatible import OpenAICompatibleConfig

ANTHROPIC_VERSION = "2023-06-01"
_EFFORT_BUDGETS: dict[str, int] = {
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 32768,
    "max": 32768,
}


def anthropic_endpoint(base_url: str, resource: str) -> str:
    """Resolve Anthropic endpoint path cleanly whether base_url ends with /v1 or not."""
    root = base_url.rstrip("/")
    suffix = "/" + resource.lstrip("/")
    if root.endswith(suffix):
        return root
    if root.endswith("/v1"):
        return root + suffix
    return root + "/v1" + suffix


def anthropic_headers(
    api_key: str, *, accept: str = "text/event-stream", user_agent: str | None = None
) -> dict[str, str]:
    headers: dict[str, str] = {
        "Accept": accept,
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
    }
    if api_key:
        headers["x-api-key"] = api_key
    if user_agent:
        headers["User-Agent"] = user_agent
    return headers


def _append_role_content(
    items: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]
) -> None:
    if not blocks:
        return
    if items and items[-1]["role"] == role:
        existing = items[-1]["content"]
        if isinstance(existing, list):
            existing.extend(blocks)
            return
    items.append({"role": role, "content": list(blocks)})


def build_anthropic_payload(
    config: OpenAICompatibleConfig,
    messages: Sequence[Message],
    tools: Sequence[dict[str, JsonValue]],
    max_tool_calls: int | None,
    *,
    stream: bool = True,
) -> dict[str, Any]:
    """Translate Krim canonical messages + tools into an Anthropic Messages request body."""
    from .openai_compatible import ProviderError

    system_parts: list[str] = []
    wire_messages: list[dict[str, Any]] = []

    for message in messages:
        if message.role == "system":
            if message.content:
                system_parts.append(message.content)
            continue
        if message.role == "user":
            blocks: list[dict[str, Any]] = []
            if message.content:
                blocks.append({"type": "text", "text": message.content})
            if isinstance(message, HostImageMessage):
                if not config.allow_images:
                    raise ProviderError("provider_config", 422)
                for image, raw_bytes in zip(
                    message.images, validate_host_images(message.images), strict=True
                ):
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": image.media_type,
                                "data": base64.b64encode(raw_bytes).decode("ascii"),
                            },
                        }
                    )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            _append_role_content(wire_messages, "user", blocks)
            continue
        if message.role == "assistant":
            blocks = []
            if message.content:
                blocks.append({"type": "text", "text": message.content})
            for raw_call in message.tool_calls:
                try:
                    call = ModelToolCall.model_validate(raw_call)
                except ValueError:
                    raise ProviderError("provider_protocol") from None
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": call.arguments,
                    }
                )
            if blocks:
                _append_role_content(wire_messages, "assistant", blocks)
            continue
        if message.role == "tool":
            tool_block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": message.call_id or "",
                "content": message.content,
            }
            _append_role_content(wire_messages, "user", [tool_block])

    if not wire_messages:
        wire_messages.append({"role": "user", "content": [{"type": "text", "text": ""}]})

    max_tokens = config.max_output_tokens or 8192
    thinking_payload: dict[str, Any] | None = None
    if config.thinking == "enabled":
        effort_key = (config.reasoning_effort or "medium").lower()
        budget = _EFFORT_BUDGETS.get(effort_key, 8192)
        if config.max_output_tokens is not None and config.max_output_tokens <= budget:
            budget = max(1024, config.max_output_tokens - 1024)
        if max_tokens <= budget:
            max_tokens = budget + 4096
        thinking_payload = {"type": "enabled", "budget_tokens": budget}
    elif config.thinking == "disabled":
        thinking_payload = {"type": "disabled"}

    payload: dict[str, Any] = {
        "model": config.model,
        "max_tokens": max_tokens,
        "messages": wire_messages,
        "stream": stream,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    if thinking_payload is not None:
        payload["thinking"] = thinking_payload

    if tools and (max_tool_calls is None or max_tool_calls > 0):
        wire_tools: list[dict[str, Any]] = []
        for tool in tools:
            entry: dict[str, Any] = {
                "name": str(tool["name"]),
                "input_schema": tool["input_schema"],
            }
            desc = tool.get("description")
            if isinstance(desc, str) and desc:
                entry["description"] = desc
            wire_tools.append(entry)
        payload["tools"] = wire_tools
        if max_tool_calls == 1:
            payload["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
    return payload


async def _iter_sse_events(
    response: httpx.Response,
    config: OpenAICompatibleConfig,
) -> AsyncGenerator[dict[str, Any], None]:
    from .openai_compatible import ProviderError

    total_bytes = 0
    event_count = 0
    data_lines: list[str] = []
    event_bytes = 0
    async for raw_line in response.aiter_lines():
        encoded_len = len(raw_line.encode("utf-8")) + 1
        total_bytes += encoded_len
        if config.max_response_bytes is not None and total_bytes > config.max_response_bytes:
            raise ProviderError("provider_response_limit")
        if raw_line == "":
            if data_lines:
                payload_text = "\n".join(data_lines)
                data_lines.clear()
                event_bytes = 0
                event_count += 1
                if config.max_events is not None and event_count > config.max_events:
                    raise ProviderError("provider_event_limit")
                if payload_text.strip() == "[DONE]":
                    return
                try:
                    parsed = parse_json(payload_text)
                except (ValueError, RecursionError):
                    raise ProviderError("provider_protocol") from None
                if not isinstance(parsed, dict):
                    raise ProviderError("provider_protocol")
                yield parsed
            continue
        if raw_line.startswith(":"):
            continue
        if raw_line.startswith("data:"):
            part = raw_line[5:]
            if part.startswith(" "):
                part = part[1:]
            event_bytes += len(part.encode("utf-8"))
            if config.max_event_bytes is not None and event_bytes > config.max_event_bytes:
                raise ProviderError("provider_event_limit")
            data_lines.append(part)
    if data_lines:
        payload_text = "\n".join(data_lines)
        if payload_text.strip() and payload_text.strip() != "[DONE]":
            try:
                parsed = parse_json(payload_text)
            except (ValueError, RecursionError):
                raise ProviderError("provider_protocol") from None
            if isinstance(parsed, dict):
                yield parsed


async def stream_anthropic(
    client: httpx.AsyncClient,
    config: OpenAICompatibleConfig,
    messages: Sequence[Message],
    tools: Sequence[dict[str, JsonValue]],
    max_tool_calls: int | None,
    *,
    include_progress: bool,
    retry_wait: Callable[[httpx.Response | None, float], float],
) -> AsyncGenerator[ModelStreamEvent, None]:
    """Stream Anthropic Messages API with Krim retries, whitespace guard, and strict bounds."""
    from .openai_compatible import (
        _RETRY_ATTEMPTS,
        _RETRY_BASE_DELAY,
        _RETRYABLE_CODES,
        _RETRYABLE_STATUS,
        ProviderError,
        _http_status_code,
        _stream_error,
        _texts,
    )

    body = build_anthropic_payload(config, messages, tools, max_tool_calls, stream=True)
    wire = encoded(body).encode("utf-8")
    if config.max_request_bytes is not None and len(wire) > config.max_request_bytes:
        raise ProviderError("provider_request_limit")

    url = anthropic_endpoint(config.base_url, "/messages")
    headers = anthropic_headers(
        config.api_key.get_secret_value(),
        accept="text/event-stream",
        user_agent=client.headers.get("User-Agent"),
    )

    attempt = 0
    while True:
        attempt += 1
        forwarded = False
        pending_whitespace: list[str] = []
        pending_ws_bytes = 0
        argument_bytes = 0
        response: httpx.Response | None = None

        # Per-attempt state
        blocks: dict[int, dict[str, Any]] = {}
        completed_calls: list[ModelToolCall] = []
        input_tokens: int | None = None
        output_tokens: int | None = None
        cached_input_tokens: int | None = None
        cache_write_input_tokens: int | None = None
        saw_message_stop = False

        try:
            async with client.stream("POST", url, content=wire, headers=headers) as resp:
                response = resp
                if 300 <= resp.status_code < 400:
                    raise ProviderError("provider_redirect", resp.status_code)
                if resp.status_code != 200:
                    code = _http_status_code(resp.status_code)
                    logging.getLogger(__name__).warning(
                        "Provider HTTP error: model=%s status=%d code=%s wire_api=anthropic",
                        config.model,
                        resp.status_code,
                        code,
                    )
                    raise ProviderError(code, resp.status_code)
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype != "text/event-stream":
                    raise ProviderError("provider_protocol", resp.status_code)

                async for event in _iter_sse_events(resp, config):
                    etype = event.get("type")
                    if etype == "ping":
                        continue
                    if etype == "error":
                        raise _stream_error(event.get("error") or event)
                    if etype == "message_start":
                        msg = event.get("message")
                        if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                            u = msg["usage"]
                            if type(u.get("input_tokens")) is int:
                                input_tokens = u["input_tokens"]
                            if type(u.get("cache_read_input_tokens")) is int:
                                cached_input_tokens = u["cache_read_input_tokens"]
                            if type(u.get("cache_creation_input_tokens")) is int:
                                cache_write_input_tokens = u["cache_creation_input_tokens"]
                            if type(u.get("output_tokens")) is int:
                                output_tokens = u["output_tokens"]
                        if include_progress:
                            yield ModelProgress(phase="response", argument_bytes=argument_bytes)
                        continue
                    if etype == "content_block_start":
                        idx = event.get("index")
                        block = event.get("content_block")
                        if type(idx) is not int or not isinstance(block, dict):
                            raise ProviderError("provider_protocol")
                        btype = block.get("type")
                        if btype == "tool_use":
                            if max_tool_calls is not None and (
                                len(completed_calls)
                                + sum(1 for b in blocks.values() if b["type"] == "tool_use")
                                >= max_tool_calls
                            ):
                                raise ProviderError("provider_tool_limit")
                            cid = block.get("id")
                            name = block.get("name")
                            if (
                                not isinstance(cid, str)
                                or not cid
                                or len(cid) > 128
                                or not isinstance(name, str)
                                or not name
                                or len(name) > 64
                            ):
                                raise ProviderError("provider_protocol")
                            blocks[idx] = {
                                "type": "tool_use",
                                "id": cid,
                                "name": name,
                                "chunks": [],
                                "bytes": 0,
                                "initial_input": block.get("input"),
                            }
                            pending_whitespace.clear()
                            pending_ws_bytes = 0
                            if include_progress:
                                forwarded = True
                                yield ModelProgress(
                                    phase="tool_start", argument_bytes=argument_bytes
                                )
                                yield ModelToolInput(id=cid, name=name, stream_id=cid)
                        elif btype == "thinking":
                            blocks[idx] = {"type": "thinking"}
                            if include_progress:
                                yield ModelProgress(phase="response", argument_bytes=argument_bytes)
                        else:
                            blocks[idx] = {"type": "text"}
                            initial_text = block.get("text")
                            if isinstance(initial_text, str) and initial_text:
                                if not forwarded and not initial_text.strip():
                                    chunk_bytes = len(initial_text.encode("utf-8"))
                                    if pending_ws_bytes + chunk_bytes <= 256:
                                        pending_whitespace.append(initial_text)
                                        pending_ws_bytes += chunk_bytes
                                        continue
                                if pending_whitespace:
                                    initial_text = "".join(pending_whitespace) + initial_text
                                    pending_whitespace.clear()
                                    pending_ws_bytes = 0
                                for part in _texts(initial_text):
                                    if include_progress:
                                        forwarded = True
                                        yield ModelProgress(
                                            phase="text", argument_bytes=argument_bytes
                                        )
                                    forwarded = True
                                    yield ModelText(text=part)
                        continue
                    if etype == "content_block_delta":
                        idx = event.get("index")
                        delta = event.get("delta")
                        if type(idx) is not int or not isinstance(delta, dict):
                            raise ProviderError("provider_protocol")
                        dtype = delta.get("type")
                        if dtype == "text_delta":
                            chunk = delta.get("text")
                            if not isinstance(chunk, str) or not chunk:
                                continue
                            if not forwarded and not chunk.strip():
                                chunk_bytes = len(chunk.encode("utf-8"))
                                if pending_ws_bytes + chunk_bytes <= 256:
                                    pending_whitespace.append(chunk)
                                    pending_ws_bytes += chunk_bytes
                                    if include_progress:
                                        yield ModelProgress(
                                            phase="response", argument_bytes=argument_bytes
                                        )
                                    continue
                            if pending_whitespace:
                                chunk = "".join(pending_whitespace) + chunk
                                pending_whitespace.clear()
                                pending_ws_bytes = 0
                            for part in _texts(chunk):
                                if include_progress:
                                    forwarded = True
                                    yield ModelProgress(
                                        phase="text", argument_bytes=argument_bytes
                                    )
                                forwarded = True
                                yield ModelText(text=part)
                        elif dtype == "input_json_delta":
                            partial = delta.get("partial_json")
                            entry = blocks.get(idx)
                            if (
                                entry is None
                                or entry.get("type") != "tool_use"
                                or not isinstance(partial, str)
                            ):
                                raise ProviderError("provider_protocol")
                            delta_bytes = len(partial.encode("utf-8"))
                            entry["bytes"] += delta_bytes
                            argument_bytes += delta_bytes
                            if (
                                config.max_arguments_bytes is not None
                                and entry["bytes"] > config.max_arguments_bytes
                            ):
                                raise ProviderError("provider_tool_arguments")
                            entry["chunks"].append(partial)
                            if include_progress:
                                forwarded = True
                                yield ModelProgress(
                                    phase="tool_arguments", argument_bytes=argument_bytes
                                )
                                yield ModelToolInput(
                                    id=entry["id"],
                                    name=entry["name"],
                                    stream_id=entry["id"],
                                    delta=partial,
                                )
                        elif dtype in {"thinking_delta", "signature_delta"}:
                            if include_progress:
                                yield ModelProgress(phase="response", argument_bytes=argument_bytes)
                        continue
                    if etype == "content_block_stop":
                        idx = event.get("index")
                        entry = blocks.pop(idx, None) if type(idx) is int else None
                        if entry is not None and entry.get("type") == "tool_use":
                            raw_json = "".join(entry["chunks"]).strip()
                            if raw_json:
                                try:
                                    arguments = parse_json(raw_json)
                                except (ValueError, RecursionError):
                                    raise ProviderError("provider_tool_arguments") from None
                            else:
                                initial = entry.get("initial_input")
                                arguments = initial if isinstance(initial, dict) else {}
                            if not isinstance(arguments, dict):
                                raise ProviderError("provider_tool_arguments")
                            call = ModelToolCall(
                                id=entry["id"],
                                name=entry["name"],
                                arguments=arguments,
                            )
                            completed_calls.append(call)
                            if include_progress:
                                forwarded = True
                                yield ModelProgress(
                                    phase="tool_complete", argument_bytes=argument_bytes
                                )
                                yield ModelToolInput(
                                    id=call.id,
                                    name=call.name,
                                    stream_id=call.id,
                                    complete=True,
                                    arguments=arguments,
                                )
                        continue
                    if etype == "message_delta":
                        u = event.get("usage")
                        if isinstance(u, dict):
                            if type(u.get("output_tokens")) is int:
                                output_tokens = u["output_tokens"]
                            if type(u.get("input_tokens")) is int:
                                input_tokens = u["input_tokens"]
                            if type(u.get("cache_read_input_tokens")) is int:
                                cached_input_tokens = u["cache_read_input_tokens"]
                            if type(u.get("cache_creation_input_tokens")) is int:
                                cache_write_input_tokens = u["cache_creation_input_tokens"]
                        continue
                    if etype == "message_stop":
                        saw_message_stop = True
                        break

            if not saw_message_stop or blocks:
                raise ProviderError("provider_protocol")

            if pending_whitespace and not completed_calls:
                for part in _texts("".join(pending_whitespace)):
                    if include_progress:
                        forwarded = True
                        yield ModelProgress(phase="text", argument_bytes=argument_bytes)
                    forwarded = True
                    yield ModelText(text=part)
                pending_whitespace.clear()
                pending_ws_bytes = 0

            for call in completed_calls:
                forwarded = True
                yield call

            # Anthropic input_tokens excludes cached_read and cache_creation tokens;
            # normalize total input_tokens to full prompt size for consistent context tracking.
            full_input: int | None = None
            if input_tokens is not None:
                full_input = (
                    input_tokens
                    + (cached_input_tokens or 0)
                    + (cache_write_input_tokens or 0)
                )
            total_tokens = (
                (full_input + output_tokens)
                if full_input is not None and output_tokens is not None
                else None
            )
            if full_input is not None or output_tokens is not None:
                forwarded = True
                yield ModelUsage(
                    usage=TokenUsage(
                        input_tokens=full_input,
                        output_tokens=output_tokens,
                        total_tokens=total_tokens,
                        cached_input_tokens=cached_input_tokens,
                        cache_write_input_tokens=cache_write_input_tokens,
                    ),
                    final=True,
                )
            return
        except Exception as error:
            if isinstance(error, ProviderError):
                failure = error
            elif isinstance(error, httpx.TimeoutException):
                failure = ProviderError("provider_timeout")
            elif isinstance(error, httpx.HTTPError):
                failure = ProviderError("provider_network")
            elif isinstance(error, (json.JSONDecodeError, ValueError, RecursionError)):
                failure = ProviderError("provider_protocol")
            else:
                raise
            status = response.status_code if response is not None else None
            retry_class = (
                not forwarded
                and (
                    failure.code in _RETRYABLE_CODES
                    or (failure.code == "provider_http_error" and status in _RETRYABLE_STATUS)
                )
            )
            if retry_class and attempt < _RETRY_ATTEMPTS:
                wait = retry_wait(response, _RETRY_BASE_DELAY * 2 ** (attempt - 1))
                logging.getLogger(__name__).warning(
                    "Provider retry: attempt=%d/%d code=%s status=%s wait_ms=%d wire_api=anthropic",
                    attempt,
                    _RETRY_ATTEMPTS,
                    failure.code,
                    status,
                    round(wait * 1000),
                )
                await asyncio.sleep(wait)
                continue
            raise failure from None
        finally:
            if response is not None:
                await settled(response.aclose())
