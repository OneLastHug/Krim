"""Regression tests for Stage 4 follow-up: whitespace retry, persistent file worker,
272K per-model context window, native Anthropic protocol, and gateway connection tests.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from krim_agent.config import Settings
from krim_agent.configuration import ExecutionConfiguration, ModelConfiguration
from krim_agent.contracts import Message, ServiceError
from krim_agent.development.file_worker import _run_payload, mutate
from krim_agent.development.service import PreviewInput, PreviewStatusInput
from krim_agent.model_gateway.contracts import GatewayModel, GatewayTestRequest
from krim_agent.model_gateway.discovery import (
    discover_models,
)
from krim_agent.model_gateway.discovery import (
    test_gateway_connection as probe_gateway_connection,
)
from krim_agent.providers.anthropic_protocol import (
    anthropic_endpoint,
    build_anthropic_payload,
)
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from krim_agent.providers.types import ModelText, ModelToolCall, ModelUsage
from krim_agent.sessions.service import resolve_session_context_policy


def _sse_bytes(events: list[str]) -> bytes:
    return "".join(f"data: {item}\n\n" for item in events).encode("utf-8")


def _anthropic_sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_leading_whitespace_keepalive_does_not_block_transient_retry() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            body = _sse_bytes([
                json.dumps({
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "gpt-test",
                    "choices": [{"index": 0, "delta": {"content": " "}, "finish_reason": None}],
                }),
                json.dumps({
                    "error": {"code": "upstream_http2_stream_error", "type": "upstream_error"},
                }),
            ])
            return httpx.Response(
                200,
                stream=httpx.ByteStream(body),
                headers={"Content-Type": "text/event-stream"},
            )
        body = _sse_bytes([
            json.dumps({
                "id": "c2",
                "object": "chat.completion.chunk",
                "created": 2,
                "model": "gpt-test",
                "choices": [
                    {"index": 0, "delta": {"content": "OK_RETRIED"}, "finish_reason": None}
                ],
            }),
            json.dumps({
                "id": "c2",
                "object": "chat.completion.chunk",
                "created": 2,
                "model": "gpt-test",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }),
            "[DONE]",
        ])
        return httpx.Response(
            200,
            stream=httpx.ByteStream(body),
            headers={"Content-Type": "text/event-stream"},
        )

    config = OpenAICompatibleConfig(
        base_url="https://api.example.test/v1",
        model="gpt-test",
        api_key=SecretStr("sk-test"),
    )
    provider = OpenAICompatibleProvider(config)
    provider._client._transport = httpx.MockTransport(handler)
    provider._sealed = provider.binding_token()
    try:
        chunks = [
            ev.text
            async for ev in provider.stream([Message(role="user", content="hi")], [])
            if isinstance(ev, ModelText)
        ]
    finally:
        await provider.close()
    assert attempts == 2
    assert "".join(chunks) == "OK_RETRIED"


def test_file_worker_serve_loop_handles_multiple_requests(tmp_path: Path) -> None:
    worker_dir = Path(__file__).resolve().parents[2] / "src" / "krim_agent" / "development"
    code = (
        f"import sys; sys.path.insert(0, {str(worker_dir)!r}); "
        f"import file_worker as fw; "
        f"orig = fw.mutate; "
        f"fw.mutate = lambda _root, req: orig({str(tmp_path)!r}, req); "
        f"fw.serve_loop()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        req1 = json.dumps({
            "operation": "write",
            "path": "nested/hello.txt",
            "content": "a\nb\nc\n",
            "expected_sha256": None,
            "create_parents": True,
        }).encode("utf-8")
        d1 = hashlib.sha256(req1).hexdigest()
        proc.stdin.write(f"{d1} {len(req1)}\n".encode("ascii") + req1)
        proc.stdin.flush()
        resp1 = json.loads(proc.stdout.readline().decode("utf-8"))
        assert resp1["ok"] is True
        assert resp1["created"] is True
        sha1 = resp1["sha256"]

        req2 = json.dumps({
            "operation": "edit",
            "path": "nested/hello.txt",
            "expected_sha256": sha1,
            "edits": [
                {"old_string": "a", "new_string": "A"},
                {"old_string": "c", "new_string": "C"},
            ],
        }).encode("utf-8")
        d2 = hashlib.sha256(req2).hexdigest()
        proc.stdin.write(f"{d2} {len(req2)}\n".encode("ascii") + req2)
        proc.stdin.flush()
        resp2 = json.loads(proc.stdout.readline().decode("utf-8"))
        assert resp2["ok"] is True
        assert resp2["replacements"] == 2
        assert (tmp_path / "nested" / "hello.txt").read_text(encoding="utf-8") == "A\nb\nC\n"

        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_default_272k_context_and_per_model_override() -> None:
    exec_cfg = ExecutionConfiguration()
    assert exec_cfg.context_window_tokens == 272_000
    assert exec_cfg.context_compaction_trigger_tokens is None

    settings = Settings(context_window_tokens=272_000)
    host_provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(base_url="https://api.example.test/v1", model="gpt-6")
    )
    binding = SimpleNamespace(
        loop=SimpleNamespace(provider=host_provider),
        settings=settings,
    )
    policy = resolve_session_context_policy(settings, binding)
    assert policy.max_tokens == 272_000
    assert policy.compaction_trigger_tokens == int(272_000 * 0.88)

    local_provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            base_url="http://127.0.0.1:11434/v1",
            model="qwen-local",
            context_window_tokens=64_000,
            compaction_trigger_tokens=50_000,
        )
    )
    local_binding = SimpleNamespace(
        loop=SimpleNamespace(provider=local_provider),
        settings=settings,
    )
    local_policy = resolve_session_context_policy(settings, local_binding)
    assert local_policy.max_tokens == 64_000
    assert local_policy.compaction_trigger_tokens == 50_000

    with pytest.raises(ValueError):
        GatewayModel(
            id="m1",
            display_name="M1",
            context_window_tokens=32_000,
            compaction_trigger_tokens=32_000,
        )
    m = ModelConfiguration(
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-4-5",
        wire_api="anthropic",
        context_window_tokens=272_000,
    )
    assert m.context_window_tokens == 272_000


@pytest.mark.asyncio
async def test_native_anthropic_streaming_tools_thinking_and_retry() -> None:
    expected_url = "https://api.anthropic.com/v1/messages"
    assert anthropic_endpoint("https://api.anthropic.com", "/messages") == expected_url
    assert anthropic_endpoint("https://api.anthropic.com/v1", "/messages") == expected_url

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.headers["x-api-key"] == "sk-ant-test"
        assert request.headers["anthropic-version"] == "2023-06-01"
        if attempts == 1:
            sse = _anthropic_sse([
                ("message_start", {
                    "type": "message_start", "message": {"usage": {"input_tokens": 10}},
                }),
                ("content_block_start", {
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }),
                ("content_block_delta", {
                    "type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": " "},
                }),
                ("error", {
                    "type": "error",
                    "error": {"type": "overloaded_error", "message": "busy"},
                }),
            ])
            return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})
        sse = _anthropic_sse([
            ("message_start", {
                "type": "message_start",
                "message": {"usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 50,
                    "cache_creation_input_tokens": 20,
                }},
            }),
            ("content_block_start", {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "plan..."},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("content_block_start", {
                "type": "content_block_start", "index": 1,
                "content_block": {"type": "text", "text": ""},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 1,
                "delta": {"type": "text_delta", "text": "Done."},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
            ("content_block_start", {
                "type": "content_block_start", "index": 2,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {}},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '{"path":"a.py"}'},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 2}),
            ("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 42},
            }),
            ("message_stop", {"type": "message_stop"}),
        ])
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    config = OpenAICompatibleConfig(
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-4-5",
        wire_api="anthropic",
        api_key=SecretStr("sk-ant-test"),
        thinking="enabled",
        reasoning_effort="low",
    )
    payload = build_anthropic_payload(
        config,
        [
            Message(role="system", content="You are helpful."),
            Message(role="user", content="check a.py"),
        ],
        [{"name": "read", "description": "Read file", "input_schema": {"type": "object"}}],
        None,
    )
    assert payload["system"] == "You are helpful."
    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 2048}

    provider = OpenAICompatibleProvider(config)
    provider._client._transport = httpx.MockTransport(handler)
    provider._sealed = provider.binding_token()
    try:
        events = [
            ev
            async for ev in provider.stream(
                [Message(role="system", content="sys"), Message(role="user", content="hi")],
                [{"name": "read", "description": "Read", "input_schema": {"type": "object"}}],
            )
        ]
    finally:
        await provider.close()

    assert attempts == 2
    texts = [e.text for e in events if isinstance(e, ModelText)]
    calls = [e for e in events if isinstance(e, ModelToolCall)]
    usages = [e for e in events if isinstance(e, ModelUsage)]
    assert "".join(texts) == "Done."
    assert len(calls) == 1 and calls[0].id == "toolu_1" and calls[0].arguments == {"path": "a.py"}
    assert len(usages) == 1
    assert usages[0].usage.input_tokens == 170
    assert usages[0].usage.cached_input_tokens == 50
    assert usages[0].usage.cache_write_input_tokens == 20
    assert usages[0].usage.output_tokens == 42


@pytest.mark.asyncio
async def test_anthropic_discovery_and_connection_test() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "sk-ant-probe"
        assert request.headers["anthropic-version"] == "2023-06-01"
        if request.method == "GET" and request.url.path.endswith("/v1/models"):
            return httpx.Response(
                200,
                json={
                    "data": [{
                        "id": "claude-sonnet-4-5",
                        "display_name": "Claude Sonnet 4.5",
                        "context_window": 200000,
                    }]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/v1/messages"):
            return httpx.Response(
                200, json={"id": "msg_1", "content": [{"type": "text", "text": "ok"}]}
            )
        return httpx.Response(404)

    cfg = OpenAICompatibleConfig(
        base_url="https://api.anthropic.com",
        model="claude-sonnet-4-5",
        wire_api="anthropic",
        api_key=SecretStr("sk-ant-probe"),
    )
    transport = httpx.MockTransport(handler)
    discovered = await discover_models(cfg, transport=transport)
    assert len(discovered) == 1
    assert discovered[0]["id"] == "claude-sonnet-4-5"
    assert discovered[0]["context_window_tokens"] == 200000

    res = await probe_gateway_connection(cfg, model_id="claude-sonnet-4-5", transport=transport)
    assert res["ok"] is True
    assert res["protocol"] == "anthropic"
    assert res["model_id"] == "claude-sonnet-4-5"

    def auth_fail(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"type": "authentication_error"}})

    with pytest.raises(ServiceError) as exc:
        await probe_gateway_connection(
            cfg, model_id="claude-sonnet-4-5", transport=httpx.MockTransport(auth_fail)
        )
    assert exc.value.code == "provider_auth"
    assert exc.value.status == 502

    assert PreviewInput().preview_id is None
    assert PreviewStatusInput().preview_id is None
    req = GatewayTestRequest(
        base_url="https://api.anthropic.com/v1",
        wire_api="anthropic",
        expected_revision=0,
        model_id="claude-sonnet-4-5",
    )
    assert req.wire_api == "anthropic"
    assert _run_payload({"operation": "invalid", "path": "x"})[0] == 1
    assert mutate is not None
