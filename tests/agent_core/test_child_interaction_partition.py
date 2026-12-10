"""Real child ownership partitions questions and planning without sibling effects."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import select

from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.interaction.contracts import (
    Answer,
    AnswerRequest,
    AskUserArgs,
    EnterPlanModeArgs,
    ExitPlanModeArgs,
    Question,
)
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage.subagent_models import subagent_child_runs
from krim_agent.subagents.configuration import SubagentProfileConfiguration, SubagentsConfiguration
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.session import SessionToolScope


class GatedModel:
    """Hold a real model request until this test releases its own barrier."""

    def __init__(self, entered, release, spawn=()):
        self.entered, self.release, self.spawn = entered, release, spawn
        self.requests = 0

    async def stream(self, messages, tools):
        first = self.requests == 0
        self.requests += 1
        if first and self.spawn:
            for name in self.spawn:
                yield ModelToolCall(id=f"spawn-{name}", name="spawn_agent",
                                    arguments={"task": name, "name": name, "profile": name})
            return
        self.entered.set()
        async with asyncio.timeout(60):
            await self.release.wait()
        yield ModelText(text="done")

    async def close(self):
        return None


@asynccontextmanager
async def children(path: Path):
    release = asyncio.Event()
    root_ready, alpha_ready, beta_ready = (asyncio.Event() for _ in range(3))
    root = GatedModel(root_ready, release, spawn=("alpha", "beta"))
    providers = {name: GatedModel(ready, release)
                 for name, ready in (("alpha", alpha_ready), ("beta", beta_ready))}
    app = await open_application(
        path, settings=Settings(database=path, run_timeout=60), provider=root,
        registry=ToolRegistry(()),
        subagent_configuration=SubagentsConfiguration(
            enabled=True, default_profile="alpha", max_resident_agents=4,
            profiles={name: SubagentProfileConfiguration(model=name) for name in providers},
        ), model_routes=providers,
    )
    try:
        session = await app.sessions.create(LOCAL, "local", SessionCreate(request_key="partition"))
        turn = await app.sessions.submit(LOCAL, "local", session.id, TurnRequest(
            text="delegate to both", request_key="partition-turn", expected_revision=0,
        ))
        try:
            async with asyncio.timeout(30):
                await asyncio.gather(root_ready.wait(), alpha_ready.wait(), beta_ready.wait())
        except TimeoutError:
            current = await app.sessions.turn(LOCAL, "local", session.id, turn.id)
            events = await app.service.events(current.run_id) if current.run_id else []
            raise AssertionError({
                "root_ready": root_ready.is_set(), "alpha_ready": alpha_ready.is_set(),
                "beta_ready": beta_ready.is_set(),
                "tool_events": [event.data for event in events if event.kind == "tool_end"],
            }) from None
        current = await app.sessions.turn(LOCAL, "local", session.id, turn.id)

        async def read(conn):
            return [dict(row) for row in (await conn.execute(select(subagent_child_runs).where(
                subagent_child_runs.c.owner_session_id == session.id,
            ))).mappings().all()]

        runs = await app.store.work_read(read)
        assert len(runs) == 2
        scopes = [SessionToolScope(LOCAL, "local", session.id, turn.id, row["run_id"])
                  for row in runs]
        parent = SessionToolScope(LOCAL, "local", session.id, turn.id, current.run_id)
        yield app, session, parent, scopes
    finally:
        release.set()
        await asyncio.wait_for(app.close(), 20)


def question():
    return AskUserArgs(questions=[Question(id="q", prompt="Which value?", mode="text")])


def answer(key: str):
    return AnswerRequest(request_key=key, expected_revision=1,
                         answers=[Answer(question_id="q", text="value")])


async def test_sibling_and_parent_questions_coexist_and_exact_reply(tmp_path):
    async with children(tmp_path / "questions.sqlite") as (app, session, parent, scopes):
        service = app.interactions
        first = await service.ask(scopes[0], question(), "child-a")
        second = await service.ask(scopes[1], question(), "child-b")
        root = await service.ask(parent, question(), "parent")
        assert [item["id"] for item in (await service.state(
            LOCAL, "local", session.id,
        ))["pending"]] == [root["id"]]
        for scope, request in zip(scopes, (first, second), strict=True):
            state = await service.state(LOCAL, "local", session.id, run_id=scope.run_id)
            assert [item["id"] for item in state["pending"]] == [request["id"]]
        with pytest.raises(ServiceError, match="not_found"):
            await service.answer(LOCAL, "local", session.id, first["id"], answer("root-forgery"))
        with pytest.raises(ServiceError, match="not_found"):
            await service.answer(LOCAL, "local", session.id, first["id"], answer("wrong-child"),
                                 expected_run_id=scopes[1].run_id)
        saved = await service.answer(LOCAL, "local", session.id, first["id"], answer("exact"),
                                     expected_run_id=scopes[0].run_id)
        assert saved["status"] == "answered"
        assert await service.answer(LOCAL, "local", session.id, first["id"], answer("exact"),
                                    expected_run_id=scopes[0].run_id) == saved
        assert (await service.state(LOCAL, "local", session.id,
                                    run_id=scopes[1].run_id))["pending"][0]["id"] == second["id"]


async def test_child_plan_confirmation_does_not_release_parent_plan(tmp_path):
    async with children(tmp_path / "plans.sqlite") as (app, session, parent, scopes):
        service = app.interactions
        await service.enter_plan_mode(scopes[0], EnterPlanModeArgs(reason="child inspect"), "ca")
        assert (await service.state(LOCAL, "local", session.id))["mode"] == "execute"
        assert (await service.state(LOCAL, "local", session.id,
                                    run_id=scopes[1].run_id))["mode"] == "execute"
        proposal = await service.exit_plan_mode(
            scopes[0], ExitPlanModeArgs(plan="child changes"), "child-plan",
        )
        await service.enter_plan_mode(parent, EnterPlanModeArgs(reason="parent inspect"), "pa")
        await service.answer(LOCAL, "local", session.id, proposal["id"], AnswerRequest(
            request_key="confirm-child", expected_revision=1, confirmed=True,
        ), expected_run_id=scopes[0].run_id)
        assert (await service.state(LOCAL, "local", session.id,
                                    run_id=scopes[0].run_id))["mode"] == "execute"
        assert (await service.state(LOCAL, "local", session.id))["mode"] == "plan"

        class Empty(StrictModel):
            pass

        async def write(_):
            return {}

        async def scoped_write(invocation, parsed, context):
            return {}

        spec = ToolSpec("memory_write", Empty, write, {"type": "object"}, "1", "a" * 64,
                        risk="write", capability="session_write", scoped_executor=scoped_write)
        assert not await service.permits(scopes[0], spec)
        assert not await service.permits(scopes[1], spec)


async def test_child_reply_after_stop_rejects_idempotent_replay(tmp_path):
    async with children(tmp_path / "stopped.sqlite") as (app, session, _, scopes):
        service = app.interactions
        request = await service.ask(scopes[0], question(), "ask-stop")
        reply = answer("before-stop")
        await service.answer(LOCAL, "local", session.id, request["id"], reply,
                             expected_run_id=scopes[0].run_id)
        waiting = await service.ask(scopes[0], question(), "pending-at-stop")
        await app.service.cancel_delegate(scopes[0].run_id)

        async def read_waiting(conn):
            from krim_agent.storage import interaction as interaction_sql

            return await interaction_sql.request(conn, waiting["id"], session.id)

        stopped = await app.store.work_read(read_waiting)
        assert stopped["status"] == "cancelled"
        assert stopped["response"] == {"reason": "run_stopped"}
        with pytest.raises(ServiceError, match="input_revision_conflict"):
            await service.answer(LOCAL, "local", session.id, request["id"], reply,
                                 expected_run_id=scopes[0].run_id)
        assert (await service.state(LOCAL, "local", session.id,
                                    run_id=scopes[1].run_id))["mode"] == "execute"
