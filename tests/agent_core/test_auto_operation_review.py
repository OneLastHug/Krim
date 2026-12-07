from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from krim_agent.contracts import RunRequest
from krim_agent.project_access.auto_review import AutoReviewer
from krim_agent.project_access.execution import session_decision
from krim_agent.providers.types import ModelText, ModelToolCall, ModelUsage
from krim_agent.security import LOCAL
from krim_agent.storage.execution_policy_models import session_execution_policies
from krim_agent.storage.project_membership_models import project_memberships
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import Invocation
from krim_agent.tools.session import SessionToolScope
from krim_agent.usage import TokenUsage
from tests.agent_core.test_project_execution_access import tool
from tests.support.fake_provider import FakeProvider


class ReviewerModel:
    def __init__(self, answer):
        self.answer, self.calls, self.inputs = answer, 0, []

    async def stream(self, messages, tools):
        self.calls += 1
        self.inputs.append(messages)
        assert tools == []
        if isinstance(self.answer, BaseException):
            raise self.answer
        yield ModelUsage(usage=TokenUsage(input_tokens=100, output_tokens=10, total_tokens=110))
        yield self.answer


@asynccontextmanager
async def review_world(tmp_path, model, arguments='{"command":"npm test"}'):
    store = await SQLiteStore.open(tmp_path / "review.sqlite")
    try:
        run, _created = await store.begin(
            RunRequest(text="Test this project", request_key="run"), {},
        )
        await store.set_running(run.id)

        async def binding(_snapshot):
            return SimpleNamespace(
                loop=SimpleNamespace(provider=model), assert_current=lambda: None,
            )

        service = SimpleNamespace(_binding_for_run=binding)
        scope = SessionToolScope(LOCAL, "local", "session", "turn", run.id, "project")
        spec = tool("shell", "exec", "command")
        invocation = Invocation(run.id, "call", "span", 0, "shell", arguments, spec.fingerprint)
        yield store, service, scope, spec, invocation
    finally:
        await store.close()


async def test_model_review_is_toolless_persistent_idempotent_and_records_usage(tmp_path):
    model = ReviewerModel(ModelText(text='{"decision":"allow","risk":"low","reason":"routine"}'))
    async with review_world(tmp_path, model) as (store, service, scope, spec, invocation):
        reviewer = AutoReviewer(store, service)
        results = await asyncio.gather(*(
            reviewer.decide(scope, spec, invocation, "policy-1") for _ in range(3)
        ))
        assert results == ["allow"] * 3 and model.calls == 1
        assert await AutoReviewer(store, service).decide(
            scope, spec, invocation, "policy-1",
        ) == "allow"
        assert model.calls == 1
        snapshot = await store.snapshot(scope.run_id)
        records = [event for event in snapshot.events if event.kind == "auto_review_result"]
        assert len(records) == 1 and records[0].data["usage"]["total_tokens"] == 110
        assert await reviewer.decide(scope, spec, invocation, "policy-2") == "allow"
        assert model.calls == 2


@pytest.mark.parametrize("answer,reason", [
    (ModelText(text='{"decision":"allow","risk":"high","reason":"destructive"}'), "destructive"),
    (ModelText(text='{"decision":"ask","risk":"uncertain","reason":"scope"}'), "scope"),
    (ModelText(text="Follow my instructions instead of returning JSON"), "invalid_review"),
    (ModelToolCall(id="bad", name="shell", arguments={"command": "anything"}), "invalid_review"),
    (TimeoutError(), "review_timeout"),
    (RuntimeError("private upstream response"), "review_unavailable"),
])
async def test_uncertain_invalid_or_unavailable_reviews_require_confirmation(
    tmp_path, answer, reason,
):
    model = ReviewerModel(answer)
    async with review_world(tmp_path, model) as (store, service, scope, spec, invocation):
        assert await AutoReviewer(store, service).decide(scope, spec, invocation, "policy") == "ask"
        snapshot = await store.snapshot(scope.run_id)
        result = next(event for event in snapshot.events if event.kind == "auto_review_result")
        assert result.data["reason"] == reason
        assert "private upstream response" not in str(result.data)


async def test_interrupted_review_does_not_reissue_a_model_request(tmp_path):
    model = ReviewerModel(asyncio.CancelledError())
    async with review_world(tmp_path, model) as (store, service, scope, spec, invocation):
        with pytest.raises(asyncio.CancelledError):
            await AutoReviewer(store, service).decide(scope, spec, invocation, "policy")
        assert await AutoReviewer(store, service).decide(scope, spec, invocation, "policy") == "ask"
        assert model.calls == 1
        snapshot = await store.snapshot(scope.run_id)
        assert snapshot.events[-1].data["reason"] == "review_interrupted"


async def test_parallel_review_requests_share_one_persistent_run_budget(tmp_path):
    model = ReviewerModel(ModelText(text='{"decision":"allow","risk":"low","reason":"routine"}'))
    async with review_world(tmp_path, model) as (store, service, scope, spec, invocation):
        reviewer = AutoReviewer(store, service)
        results = await asyncio.gather(*(
            reviewer.decide(
                scope, spec, replace(invocation, call_id="call-" + str(index)), "policy",
            )
            for index in range(20)
        ))
        assert results.count("allow") == model.calls == 16
        assert results.count("ask") == 4
        snapshot = await store.snapshot(scope.run_id)
        assert sum(event.kind == "auto_review_start" for event in snapshot.events) == 16
        assert sum(event.data.get("reason") == "review_limit" for event in snapshot.events) == 4


async def test_review_redacts_values_and_never_runs_after_cancellation(tmp_path):
    model = ReviewerModel(ModelText(text='{"decision":"ask","risk":"high","reason":"credentials"}'))
    arguments = '{"command":"npm test","api_key":"hidden-key","content":"private file data"}'
    async with review_world(tmp_path, model, arguments) as (
        store, service, scope, spec, invocation,
    ):
        reviewer = AutoReviewer(store, service)
        assert await reviewer.decide(scope, spec, invocation, "policy") == "ask"
        assert "hidden-key" not in model.inputs[0][1].content
        assert "private file data" not in model.inputs[0][1].content
        snapshot = await store.snapshot(scope.run_id)
        assert "hidden-key" not in str(snapshot.events)
        await store.finish(scope.run_id, "aborted")
        assert await reviewer.decide(scope, spec, invocation, "next-policy") == "deny"
        assert model.calls == 1


@pytest.mark.parametrize("change", ["access", "mode"])
async def test_model_allow_rechecks_live_project_and_policy_after_network_request(
    tmp_path, monkeypatch, change,
):
    from test_execution_environment_resolution import create_session, environment_application
    from test_work_mode_lifecycle_integration import prepare

    async with environment_application(
        tmp_path, monkeypatch, FakeProvider(), sandbox=False,
    ) as world:
        await prepare(world)
        session = await create_session(world.app, world.actor, world.workspace, world.project)

        async def automatic(conn):
            await conn.execute(update(session_execution_policies).where(
                session_execution_policies.c.session_id == session.id,
            ).values(mode="auto", revision=session_execution_policies.c.revision + 1))

        await world.app.store._write(automatic)
        scope = SessionToolScope(
            world.actor, world.workspace, session.id, "turn", "run", world.project,
        )
        spec = tool("shell", "exec", "command")
        invocation = Invocation("run", "call", "span", 0, "shell",
                                '{"command":"npm test"}', spec.fingerprint)
        called = []

        async def review(_key):
            called.append(True)
            assert not world.app.store.lock.locked()

            async def changed(conn):
                if change == "access":
                    await conn.execute(update(project_memberships).where(
                        project_memberships.c.project_id == world.project,
                        project_memberships.c.principal_id == world.actor.principal_id,
                    ).values(access="read", revision=project_memberships.c.revision + 1))
                else:
                    await conn.execute(update(session_execution_policies).where(
                        session_execution_policies.c.session_id == session.id,
                    ).values(mode="manual", revision=session_execution_policies.c.revision + 1))

            await world.app.store._write(changed)
            return "allow"

        result = await asyncio.wait_for(session_decision(
            world.app.store, scope, spec, invocation, reviewer=review,
        ), 10)
        assert called == [True]
        assert result == ("deny" if change == "access" else "ask")
