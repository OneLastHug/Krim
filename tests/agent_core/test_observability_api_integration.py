"""端到端 SQLite + FastAPI 可观测性集成测试（P1）：自动推送、三级脱敏、因果树、分析与状态接口。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from krim_agent.api.server import create_app
from krim_agent.composition import open_application
from krim_agent.observation_diagnostics import ModelPricing, PricingTable
from krim_agent.otel_exporter import (
    LangfuseOtlpConfig,
    LangfuseOtlpExporter,
    OtlpLifecycleObserver,
)
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from krim_agent.runtime.lifecycle import attach_lifecycle
from krim_agent.security import AccessPolicy, Credential, Membership
from krim_agent.sessions.types import SessionCreate, TurnRequest
from tests.support.builtins import builtin_registry, demo_policy

PROMPT_SECRET = "sk-1234567890abcdef123456"
BEARER_SECRET = "eyJhbGciOiJIUzI1NiJ9.liveintegrationsecret"


class _SSE(httpx.AsyncByteStream):
    def __init__(self, events: list[dict[str, Any] | str]) -> None:
        self.events = events

    async def __aiter__(self):
        for event in self.events:
            raw = event if isinstance(event, str) else json.dumps(event, separators=(",", ":"))
            yield f"data: {raw}\n\n".encode()

    async def aclose(self) -> None:
        return None


def _access_policy() -> AccessPolicy:
    return AccessPolicy(
        credentials=(
            Credential(
                principal_id="alice",
                token=SecretStr("alice-token"),
                memberships=(Membership(workspace_id="alpha"),),
            ),
            Credential(
                principal_id="bob",
                token=SecretStr("bob-token"),
                memberships=(Membership(workspace_id="alpha"),),
            ),
            Credential(
                principal_id="admin",
                token=SecretStr("admin-token"),
                memberships=(
                    Membership(workspace_id="alpha", role="admin"),
                    Membership(workspace_id="beta", role="admin"),
                ),
            ),
        )
    )


def _pricing() -> PricingTable:
    return PricingTable(
        version="live-test-2026-12",
        models=(
            ModelPricing(
                model_pattern="claude-sonnet-*",
                input_per_1m=3.0,
                cached_input_per_1m=0.3,
                output_per_1m=15.0,
            ),
        ),
    )


def _mock_provider() -> OpenAICompatibleProvider:
    responses: list[list[dict[str, Any] | str]] = [
        [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call-echo-1",
                                    "type": "function",
                                    "function": {
                                        "name": "echo",
                                        "arguments": json.dumps(
                                            {"text": "token=ghp_1234567890abcdefghij"}
                                        ),
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 120,
                    "total_tokens": 1120,
                    "prompt_tokens_details": {"cached_tokens": 400},
                },
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            "[DONE]",
        ],
        [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": f"Done with Bearer {BEARER_SECRET}"},
                        "finish_reason": None,
                    }
                ],
                "usage": {
                    "prompt_tokens": 1200,
                    "completion_tokens": 80,
                    "total_tokens": 1280,
                    "prompt_tokens_details": {"cached_tokens": 600},
                },
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            "[DONE]",
        ],
    ]
    calls = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        idx = min(calls, len(responses) - 1)
        calls += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_SSE(responses[idx]),
        )

    provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            base_url="https://model.example/v1",
            model="claude-sonnet-4-5",
        )
    )
    provider._client._transport = httpx.MockTransport(respond)
    provider._sealed = provider.binding_token()
    return provider


async def _run_turn(app: Any, token: str, workspace: str, key: str, text: str) -> tuple[Any, Any]:
    principal = app.access_policy.authenticate("Bearer " + token)
    session = await app.sessions.create(principal, workspace, SessionCreate(request_key=key))
    turn = await app.sessions.submit(
        principal,
        workspace,
        session.id,
        TurnRequest(request_key=key + "-turn", text=text, expected_revision=0),
    )
    for _ in range(300):
        current = await app.sessions.turn(principal, workspace, session.id, turn.id)
        if current.status not in {"queued", "running"}:
            return session, current
        await asyncio.sleep(0.02)
    raise AssertionError("turn did not reach terminal state")


def _asgi_client(api: Any, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://krim.test",
        headers={"Authorization": "Bearer " + token},
    )


@pytest.mark.asyncio
async def test_live_turn_auto_pushes_redacted_otlp_and_exposes_all_observability_endpoints(
    tmp_path: Path,
) -> None:
    captured_requests: list[httpx.Request] = []

    def langfuse_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json={"partialSuccess": {}})

    app = await open_application(
        tmp_path / "obs-live.sqlite",
        provider=_mock_provider(),
        registry=builtin_registry(),
        policy=demo_policy,
        access_policy=_access_policy(),
    )
    try:
        app.pricing_table = _pricing()
        otlp_client = httpx.AsyncClient(transport=httpx.MockTransport(langfuse_handler))
        exporter = LangfuseOtlpExporter(
            LangfuseOtlpConfig(
                enabled=True,
                endpoint="http://langfuse.test/api/public/otel/v1/traces",
                public_key=SecretStr("pk-lf-live-test"),
                secret_key=SecretStr("sk-lf-live-secret"),
                project_id="proj-live",
                redaction_level="redacted_io",
                retry_backoff_seconds=0.0,
            ),
            client=otlp_client,
        )
        app.otlp_exporter = exporter
        attach_lifecycle(
            app.service,
            OtlpLifecycleObserver(app.store, exporter, pricing_table=app.pricing_table),
        )

        session, turn = await _run_turn(
            app,
            "alice-token",
            "alpha",
            "live-obs-1",
            f"please echo api_key={PROMPT_SECRET}",
        )
        assert turn.status == "completed"
        assert turn.run_id is not None
        # 等待 RunService._drive 收尾（含 _settle_observer 异步回调）
        await app.service.wait(turn.run_id)

        # 1. 验证 Run 终态已通过 OtlpLifecycleObserver 自动入队并可刷新到 Langfuse
        assert exporter.status().queued_items == 1
        flushed = await exporter.flush()
        assert flushed == 1
        assert len(captured_requests) == 1
        expected_auth = "Basic " + base64.b64encode(
            b"pk-lf-live-test:sk-lf-live-secret"
        ).decode("ascii")
        assert captured_requests[0].headers["Authorization"] == expected_auth
        otlp_text = captured_requests[0].content.decode("utf-8")
        assert "langfuse.observation.input" in otlp_text
        assert "langfuse.observation.output" in otlp_text
        assert PROMPT_SECRET not in otlp_text
        assert BEARER_SECRET not in otlp_text
        assert "ghp_1234567890abcdefghij" not in otlp_text
        assert "[REDACTED" in otlp_text

        api = create_app(application=app)
        async with api.router.lifespan_context(api):
            async with _asgi_client(api, "alice-token") as alice:
                # 2. 单轮 observations 详情：包含 diagnostics 与估算费用，实报 cost 仍为 None
                detail_resp = await alice.get(
                    f"/v2/workspaces/alpha/sessions/{session.id}/turns/{turn.id}/observations"
                )
                assert detail_resp.status_code == 200, detail_resp.text
                detail = detail_resp.json()
                assert detail["cost"] is None and detail["cost_status"] == "unpriced"
                assert detail["diagnostics"] is not None
                assert detail["diagnostics"]["estimated_cost"]["usd"] > 0
                assert detail["diagnostics"]["cache_read_ratio"] is not None
                assert PROMPT_SECRET not in detail_resp.text
                assert BEARER_SECRET not in detail_resp.text

                # 3. 4 层因果树接口 + Langfuse 深链
                tree_resp = await alice.get(
                    f"/v2/workspaces/alpha/sessions/{session.id}/trace-tree"
                )
                assert tree_resp.status_code == 200, tree_resp.text
                tree = tree_resp.json()
                assert tree["schema_version"] == "workflow-trace/1"
                assert tree["summary"]["turn_count"] == 1
                assert tree["external_trace_url"] == (
                    f"http://langfuse.test/project/proj-live/traces/{tree['workflow_trace_id']}"
                )

                # 4. 手动触发 trace-tree 导出接口
                export_resp = await alice.post(
                    f"/v2/workspaces/alpha/sessions/{session.id}/trace-tree/export"
                )
                assert export_resp.status_code == 200, export_resp.text
                export_body = export_resp.json()
                assert export_body["enqueued"] is True
                assert "sk-lf-live-secret" not in export_resp.text
                assert "pk-lf-live-test" not in export_resp.text
                assert await exporter.flush() == 1
                assert len(captured_requests) == 2

                # 5. 工作区聚合分析接口
                analytics_resp = await alice.get("/v2/workspaces/alpha/observations/analytics")
                assert analytics_resp.status_code == 200, analytics_resp.text
                analytics = analytics_resp.json()
                assert analytics["sampled_runs"] == 1
                assert analytics["completed_runs"] == 1
                assert analytics["success_rate"] == 1.0
                assert analytics["total_estimated_cost_usd"] > 0
                assert analytics["by_model"][0]["model"] == "claude-sonnet-4-5"

                # 6. Exporter 状态接口
                status_resp = await alice.get("/v2/workspaces/alpha/observations/exporter/status")
                assert status_resp.status_code == 200, status_resp.text
                status = status_resp.json()
                assert status["enabled"] is True
                assert status["endpoint_host"] == "langfuse.test"
                assert status["sent_batches"] == 2
                assert status["sent_spans"] >= 6
                assert status["redaction_level"] == "redacted_io"
                assert "sk-lf-live-secret" not in status_resp.text

                # 跨工作区无权限访问被拒绝
                forbidden = await alice.get("/v2/workspaces/beta/observations/exporter/status")
                assert forbidden.status_code in {403, 404}

            # 多租户/非会话所有者隔离检查
            async with _asgi_client(api, "bob-token") as bob:
                bob_tree = await bob.get(
                    f"/v2/workspaces/alpha/sessions/{session.id}/trace-tree"
                )
                assert bob_tree.status_code == 404
                bob_analytics = await bob.get("/v2/workspaces/alpha/observations/analytics")
                assert bob_analytics.status_code == 200
                assert bob_analytics.json()["sampled_runs"] == 0

            # schema >= 19 严格隔离个人会话：即便是工作区 admin 也不可越权读取他人私人会话
            async with _asgi_client(api, "admin-token") as admin:
                admin_analytics = await admin.get("/v2/workspaces/alpha/observations/analytics")
                assert admin_analytics.status_code == 200
                assert admin_analytics.json()["sampled_runs"] == 0
    finally:
        await app.close()


@pytest.mark.asyncio
async def test_exporter_status_and_export_when_langfuse_disabled(tmp_path: Path) -> None:
    app = await open_application(
        tmp_path / "obs-disabled.sqlite",
        provider=_mock_provider(),
        registry=builtin_registry(),
        policy=demo_policy,
        access_policy=_access_policy(),
    )
    try:
        session, turn = await _run_turn(
            app, "alice-token", "alpha", "disabled-obs-1", "hello world"
        )
        assert turn.status == "completed"
        api = create_app(application=app)
        async with api.router.lifespan_context(api):
            async with _asgi_client(api, "alice-token") as alice:
                status_resp = await alice.get("/v2/workspaces/alpha/observations/exporter/status")
                assert status_resp.status_code == 200, status_resp.text
                body = status_resp.json()
                assert body["enabled"] is False
                assert body["running"] is False
                assert body["endpoint_host"] == ""
                assert body["redaction_level"] == "metadata_only"

                export_resp = await alice.post(
                    f"/v2/workspaces/alpha/sessions/{session.id}/trace-tree/export"
                )
                assert export_resp.status_code == 404
    finally:
        await app.close()
