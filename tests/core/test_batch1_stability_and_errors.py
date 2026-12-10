"""Batch 1 hardening regressions: provider error taxonomy & retry, adapter deadlock,
structured API error catalog, and partial token usage observability.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from krim_agent.agent_sdk.adapter import _Entry, _ExecutionSlots
from krim_agent.api.errors import (
    ERROR_CATALOG,
    catalog_missing_codes,
    describe_error,
    format_service_error,
    format_validation_error,
)
from krim_agent.contracts import ERROR_CODES, Message, RunEvent, RunView, ServiceError
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
    ProviderError,
)
from krim_agent.providers.types import ModelText
from krim_agent.runtime.contracts import RunSnapshot
from krim_agent.runtime.facts import project_facts
from tests.core.test_http_provider import HTTPFixture, collect, frame


def test_error_catalog_covers_every_declared_error_code() -> None:
    missing = catalog_missing_codes()
    assert missing == set(), f"Missing ERROR_CATALOG entries: {sorted(missing)}"
    valid_categories = {"auth", "model", "environment", "tool", "input", "system"}
    for code in ERROR_CODES:
        desc = describe_error(code)
        assert desc.category in valid_categories
        assert isinstance(desc.retryable, bool)
        assert desc.message.strip() and "请求未完成，请检查操作及运行状态" not in desc.message
        assert desc.hint.strip()
        assert code in ERROR_CATALOG


class _ProbeBody(BaseModel):
    workspace_id: str = Field(min_length=1)
    secret_note: int


@pytest.fixture
def instant_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    real_sleep = asyncio.sleep
    waits: list[float] = []

    async def record(delay: float, *args: Any, **kwargs: Any) -> None:
        waits.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record)
    return waits


def test_format_service_error_and_validation_error_never_leak_secrets() -> None:
    payload = format_service_error(ServiceError("provider_rate_limited", 429))
    err = payload["error"]
    assert isinstance(err, dict)
    assert err["code"] == "provider_rate_limited"
    assert err["category"] == "model"
    assert err["retryable"] is True
    assert "429" in str(err["message"])
    assert err["hint"]

    app = FastAPI()

    @app.post("/probe")
    async def probe(body: _ProbeBody) -> dict[str, Any]:
        return body.model_dump()

    @app.exception_handler(RequestValidationError)
    async def on_invalid(_request: Any, exc: RequestValidationError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(format_validation_error(exc), status_code=422)

    async def call() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.post("/probe", json={"secret_note": "TOP_SECRET_VALUE_999"})

    response = asyncio.run(call())
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["code"] == "invalid_input"
    assert body["category"] == "input"
    assert body["retryable"] is False
    assert "workspace_id" in body["message"]
    assert "TOP_SECRET_VALUE_999" not in response.text
    fields = {item["field"] for item in body["fields"]}
    assert "body.workspace_id" in fields and "body.secret_note" in fields


@pytest.mark.parametrize(
    "raw_error",
    [
        {"code": "upstream_error", "message": "DO_NOT_LOG_SECRET"},
        {"type": "bad_gateway", "message": "DO_NOT_LOG_SECRET"},
        {"code": "channel_error", "message": "DO_NOT_LOG_SECRET"},
        {"type": "api_error", "message": "DO_NOT_LOG_SECRET"},
        {"status": 502, "message": "DO_NOT_LOG_SECRET"},
    ],
)
async def test_transient_gateway_stream_errors_retry_and_sanitize_logs(
    instant_sleep: list[float],
    raw_error: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0
    async with HTTPFixture() as fixture:
        original = fixture.script

        def script(body: dict[str, Any]) -> list[bytes]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return [frame({"error": raw_error})]
            return original(body)

        fixture.script = script
        with caplog.at_level(logging.WARNING, logger="krim_agent.providers.openai_compatible"):
            received = await collect(fixture)
        assert "".join(e.text for e in received if isinstance(e, ModelText)) == "你好🙂"
        assert len(fixture.requests) == 2
    assert [w for w in instant_sleep if w > 0] == [0.5]
    assert "DO_NOT_LOG_SECRET" not in caplog.text
    assert "Provider stream error:" in caplog.text


async def test_http_error_logs_model_and_status_without_leaking_key(
    instant_sleep: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    async with HTTPFixture(status=404) as fixture:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleConfig(
                base_url=fixture.url, model="missing-model-v9", api_key="sk-secret-key-xyz"
            )
        )
        try:
            with caplog.at_level(logging.WARNING, logger="krim_agent.providers.openai_compatible"):
                with pytest.raises(ProviderError, match="provider_model_not_found"):
                    _ = [e async for e in provider.stream([Message(role="user", content="hi")], [])]
        finally:
            await provider.close()
    assert "model=missing-model-v9" in caplog.text
    assert "status=404" in caplog.text
    assert "code=provider_model_not_found" in caplog.text
    assert "sk-secret-key-xyz" not in caplog.text


def test_project_facts_preserves_observed_token_usage_on_incomplete_run() -> None:
    run = RunView(
        id="run-partial",
        request_key="rk-1",
        status="failed",
        trace_id="t1",
        root_span_id="s1",
        created_at=1.0,
        finished_at=2.0,
        code="provider_upstream_unavailable",
        stop_requested=False,
    )
    events = (
        RunEvent(
            run_id="run-partial",
            seq=0,
            event_id="e0",
            kind="model_start",
            data={"step_index": 0},
            at=1.0,
        ),
        RunEvent(
            run_id="run-partial",
            seq=1,
            event_id="e1",
            kind="usage",
            data={
                "step_index": 0,
                "final": True,
                "usage": {"input_tokens": 12000, "output_tokens": 350, "total_tokens": 12350},
            },
            at=1.1,
        ),
        RunEvent(
            run_id="run-partial",
            seq=2,
            event_id="e2",
            kind="model_end",
            data={"step_index": 0},
            at=1.2,
        ),
        RunEvent(
            run_id="run-partial",
            seq=3,
            event_id="e3",
            kind="model_start",
            data={"step_index": 1},
            at=1.3,
        ),
        RunEvent(
            run_id="run-partial",
            seq=4,
            event_id="e4",
            kind="model_end",
            data={"step_index": 1, "status": "failed"},
            at=1.5,
        ),
    )
    facts = project_facts(
        RunSnapshot(
            run=run,
            request={"request_key": "rk-1", "text": "hi"},
            target={"provider": {"kind": "openai_compatible", "model": "test"}},
            events=events,
        )
    )
    assert facts.usage_complete is False
    # Backward-compatible token_usage stays None for incomplete totals
    assert facts.token_usage == {"input_tokens": None, "output_tokens": None, "total_tokens": None}
    # Observed partial consumption is now preserved!
    assert facts.observed_token_usage == {
        "steps": 1,
        "input_tokens": 12000,
        "output_tokens": 350,
        "total_tokens": 12350,
    }


async def test_execution_slots_before_startup_gate_never_deadlocks() -> None:
    """Regression for T4 Step 8 AB-BA lock inversion between _ExecutionSlots and startup_gate."""
    startup_gate = asyncio.Lock()
    timeline: list[tuple[str, str]] = []

    class _Spec:
        def __init__(self, concurrency: str) -> None:
            self.concurrency = concurrency

    class _Admission:
        def __init__(self, concurrency: str) -> None:
            self.spec = _Spec(concurrency)
            self.decision = "allow"

    class _Inv:
        def __init__(self, name: str) -> None:
            self.name = name

    e0 = _Entry(_Inv("exclusive_op"), _Admission("exclusive"), None, asyncio.Event())  # type: ignore[arg-type]
    e1 = _Entry(_Inv("read_1"), _Admission("parallel"), None, asyncio.Event())  # type: ignore[arg-type]
    e2 = _Entry(_Inv("read_2"), _Admission("parallel"), None, asyncio.Event())  # type: ignore[arg-type]
    slots = _ExecutionSlots(2, [e0, e1, e2])

    async def noop() -> None:
        return None

    async def run_entry(entry: _Entry, start_delay: float) -> None:
        if start_delay:
            await asyncio.sleep(start_delay)
        await slots.enter(entry, noop)
        entry.slot_held = True
        try:
            async with startup_gate:
                timeline.append(("enter", entry.invocation.name))
                await asyncio.sleep(0.01)
            timeline.append(("exit", entry.invocation.name))
        finally:
            entry.slot_held = False
            await slots.leave(entry)

    # Parallel reads intentionally race ahead of exclusive e0
    await asyncio.wait_for(
        asyncio.gather(
            run_entry(e0, 0.04),
            run_entry(e1, 0.0),
            run_entry(e2, 0.005),
        ),
        timeout=2.0,
    )
    assert timeline[:2] == [("enter", "exclusive_op"), ("exit", "exclusive_op")]
    assert {name for ev, name in timeline[2:] if ev == "exit"} == {"read_1", "read_2"}


async def test_development_tool_search_then_write_succeeds_without_execution_error(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify tool_search(limit=100, query='') followed by write('app.py') completes cleanly."""
    import time
    from dataclasses import replace

    from krim_agent.api.server import create_app
    from krim_agent.composition import open_application
    from krim_agent.config import Settings
    from krim_agent.development.configuration import DevelopmentConfiguration
    from krim_agent.development.contracts import OutputPage, ProcessHandle
    from krim_agent.development.ports import command_digest
    from krim_agent.development.service import DevelopmentService
    from krim_agent.providers.types import ModelToolCall
    from krim_agent.sandbox.configuration import SandboxConfiguration
    from tests.agent_core.test_account_api import initialize
    from tests.coding_agent.test_development_entrypoint import ProjectBroker

    class SearchThenWriteModel:
        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, messages: Any, tools: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                assert any(item["name"] == "tool_search" for item in tools)
                yield ModelToolCall(
                    id="call-search-1",
                    name="tool_search",
                    arguments={"query": "", "limit": 25, "activate": True},
                )
            elif self.calls == 2:
                assert any(item["name"] == "write" for item in tools)
                yield ModelToolCall(
                    id="call-write-1",
                    name="write",
                    arguments={"path": "app.py", "content": "print('ok')\n"},
                )
            else:
                yield ModelText(text="done")

        async def close(self) -> None:
            return None

    db_path = tmp_path / "application.sqlite"
    token = await initialize(db_path)
    environments = tmp_path / "environments"
    environments.mkdir(mode=0o700)
    configuration = DevelopmentConfiguration(
        image_id="sha256:" + "a" * 64,
        broker_environments_root=environments,
        private_state_root=tmp_path / "private",
    )
    sandbox_configuration = SandboxConfiguration(broker_socket=tmp_path / "fixture.sock")

    async def supervisor(_self: Any) -> None:
        return None

    monkeypatch.setattr(DevelopmentService, "start_supervisor", supervisor)
    model = SearchThenWriteModel()
    app = await open_application(
        db_path,
        settings=Settings(database=db_path),
        provider=model,
        development_configuration=configuration,
        sandbox_configuration=sandbox_configuration,
    )
    assert app.development is not None and app.sandbox is not None
    development = app.development
    broker = ProjectBroker(environments)
    app.sandbox.broker = broker

    async def start(handle: Any) -> Any:
        record = await development.repositories.environments.resolve(handle)
        ready = replace(
            record,
            revision=record.revision + 1,
            environment=record.environment.model_copy(update={"state": "ready"}),
        )
        await development.repositories.environments.compare_and_swap(record, ready)
        return ready.environment

    async def terminal_submit(request: Any, *, stdin_chunks: Any = None) -> ProcessHandle:
        await development.authorize_terminal(request, "submit")
        reservation = await development.repositories.processes.reserve(
            request, command_digest(request)
        )
        assert reservation.execute
        return ProcessHandle(
            **{**reservation.record.handle.model_dump(), "state": "exited", "exit_code": 0}
        )

    async def read_output(handle: Any, cursor: int) -> OutputPage:
        return OutputPage(
            process_id=handle.process_id,
            cursor=cursor,
            next_cursor=11,
            eof=True,
            text='{"ok":true}',
        )

    async def stop_run(_ownership: Any) -> None:
        return None

    monkeypatch.setattr(development.environments, "start", start)
    monkeypatch.setattr(development.terminal, "submit", terminal_submit)
    monkeypatch.setattr(development.terminal, "read_output", read_output)
    monkeypatch.setattr(development.terminal, "stop_run", stop_run)

    api = create_app(application=app)
    try:
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api),
                base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + token},
            ) as client,
        ):
            me = (await client.get("/v2/me")).json()
            workspace = me["workspaces"][0]["workspace_id"]
            project = await client.post(
                "/v2/me/sandbox/projects",
                json={"request_key": "create-p", "workspace_id": workspace, "title": "SearchWrite"},
            )
            assert project.status_code == 201, project.text
            project_id = project.json()["project_id"]
            prepared = await client.post(
                f"/v2/me/development/projects/{project_id}/prepare",
                json={"request_key": "prep"},
            )
            assert prepared.status_code == 200, prepared.text
            granted = await client.put(
                f"/v2/me/development/projects/{project_id}/grant",
                json={
                    "expected_revision": 0,
                    "expires_at": time.time() + 300,
                    "requires_approval": False,
                },
            )
            assert granted.status_code == 410, granted.text
            assert granted.json()["error"]["code"] == "session_execution_policy_required"
            assert granted.json()["error"]["category"] == "auth"
            session = await client.post(
                f"/v2/workspaces/{workspace}/sessions",
                json={
                    "request_key": "sess",
                    "target_key": "target-development",
                    "project_id": project_id,
                },
            )
            assert session.status_code == 201, session.text
            session_id = session.json()["id"]
            turn = await client.post(
                f"/v2/workspaces/{workspace}/sessions/{session_id}/turns",
                json={
                    "request_key": "turn-1",
                    "text": "Discover tools then write app.py",
                    "expected_revision": session.json()["revision"],
                },
            )
            assert turn.status_code == 202, turn.text
            turn_id = turn.json()["id"]
            actor = app.identities.authenticate("Bearer " + token)
            try:
                async with asyncio.timeout(20):
                    while True:
                        current = await app.sessions.turn(actor, workspace, session_id, turn_id)
                        if current.run_id is not None:
                            run = await app.service.get(current.run_id)
                            if run.status in {"awaiting", "completed", "failed", "aborted"}:
                                break
                        await asyncio.sleep(0.1)
            except TimeoutError:
                current = await app.sessions.turn(actor, workspace, session_id, turn_id)
                snap = await app.store.snapshot(current.run_id) if current.run_id else None
                ev = (
                    [(e.kind, e.data.get("name"), e.data.get("status"), e.data.get("code"))
                     for e in snap.events]
                    if snap is not None
                    else None
                )
                raise AssertionError(
                    f"timed out: turn={current.status} run_id={current.run_id} "
                    f"run={snap.run.status if snap else None} calls={model.calls} events={ev}"
                ) from None
            if run.status == "awaiting":
                from krim_agent.contracts import ApprovalReply

                pending = await app.service.approvals(run.id)
                assert len(pending) == 1
                req = pending[0]
                await app.service.reply_approval(
                    run.id,
                    req["request_id"],
                    ApprovalReply(
                        request_key="allow-write",
                        call_id=req["call_id"],
                        tool_hash=req["tool_hash"],
                        arguments_hash=req["arguments_hash"],
                        allow=True,
                    ),
                )
                run = await asyncio.wait_for(app.service.wait(run.id), 10)
            if run.status != "completed":
                snap = await app.store.snapshot(run.id)
                summary = [
                    (e.kind, e.data.get("name"), e.data.get("status"), e.data.get("code"))
                    for e in snap.events
                ]
                raise AssertionError(
                    f"run.status={run.status} code={run.code} calls={model.calls} events={summary}"
                )
            assert model.calls == 3
            facts = await app.service.result(run.id)
            assert [tool.name for tool in facts.tools] == ["tool_search", "write"]
            assert isinstance(facts.tools[1].value, dict), facts.tools[1]
            assert facts.tools[1].value.get("ok") is True, facts.tools[1]
            assert facts.tools[1].value.get("exit_code") == 0, facts.tools[1]
    finally:
        await app.close()
        broker.files.close()
