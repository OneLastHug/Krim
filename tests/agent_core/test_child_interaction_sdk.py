"""A child SDK request parks and resumes its own Run after an exact answer."""

from __future__ import annotations

import asyncio

import httpx
from sqlalchemy import select

from krim_agent.api.server import create_app
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.interaction.contracts import Answer, AnswerRequest
from krim_agent.providers.types import ModelToolCall
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage.subagent_models import subagent_child_runs
from krim_agent.subagents.configuration import SubagentProfileConfiguration, SubagentsConfiguration
from krim_agent.tools.registry import ToolRegistry
from tests.agent_core.test_subagent_collaboration import Scripted, Step


async def test_child_ask_user_parks_and_resumes_same_run(tmp_path):
    database = tmp_path / "child-sdk.sqlite"
    worker = Scripted([Step(deltas=(ModelToolCall(
        id="child-question", name="ask_user", arguments={"questions": [
            {"id": "detail", "prompt": "Which detail?", "mode": "text"},
        ]},
    ),))], fallback="child received answer")
    root = Scripted([Step(deltas=(ModelToolCall(
        id="spawn", name="spawn_agent", arguments={"task": "ask for detail", "name": "helper"},
    ),))], fallback="root available")
    app = await open_application(
        database, settings=Settings(database=database, run_timeout=60), provider=root,
        registry=ToolRegistry(()),
        subagent_configuration=SubagentsConfiguration(
            enabled=True, profiles={"worker": SubagentProfileConfiguration(model="worker")},
            default_profile="worker",
        ), model_routes={"worker": worker},
    )
    try:
        session = await app.sessions.create(LOCAL, "local", SessionCreate(request_key="sdk"))
        await app.sessions.submit(LOCAL, "local", session.id, TurnRequest(
            text="delegate", request_key="sdk-turn", expected_revision=0,
        ))

        async def read(conn):
            return await conn.scalar(select(subagent_child_runs.c.run_id).where(
                subagent_child_runs.c.owner_session_id == session.id,
            ))

        async with asyncio.timeout(30):
            while True:
                run_id = await app.store.work_read(read)
                if run_id is not None and (await app.service.get(run_id)).status == "awaiting":
                    break
                await asyncio.sleep(0.02)
        state = await app.interactions.state(LOCAL, "local", session.id, run_id=run_id)
        assert len(state["pending"]) == 1
        pending = state["pending"][0]
        assert pending["run_id"] == run_id
        assert (await app.interactions.state(LOCAL, "local", session.id))["pending"] == []
        snapshot = await app.store.snapshot(run_id)
        requests = [event for event in snapshot.events if event.kind == "user_input_request"]
        assert len(requests) == 1 and requests[0].data["request_id"] == pending["id"]
        async def child_id(conn):
            return await conn.scalar(select(subagent_child_runs.c.agent_id).where(
                subagent_child_runs.c.run_id == run_id,
            ))

        agent_id = await app.store.work_read(child_id)
        from krim_agent.subagents.scoped import ScopedSubagents
        from krim_agent.subagents.scoped_control import interactions

        direct = await interactions(
            ScopedSubagents(app, LOCAL, "local", session.id, agent_id), run_id,
        )
        assert len(direct["pending"]) == 1
        api = create_app(application=app)
        transport = httpx.ASGITransport(app=api)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client,
        ):
            base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{agent_id}"
            projected = await client.get(f"{base}/runs/{run_id}/interactions")
            assert projected.status_code == 200, projected.text
            payload = projected.json()
            identity = payload["scope"]
            body = {"fence": identity["fence"], "activation_id": identity["activation_id"],
                    "task_id": identity["task_id"], "call_id": requests[0].data["call_id"],
                    "reply": AnswerRequest(
                        request_key="child-answer", expected_revision=1,
                        answers=[Answer(question_id="detail", text="chosen")],
                    ).model_dump(mode="json")}
            url = f"{base}/runs/{run_id}/interactions/{pending['id']}/answer"
            wrong = await client.post(url, json={**body, "call_id": "another-call"})
            assert wrong.status_code == 409, wrong.text
            answered = await client.post(url, json=body)
            assert answered.status_code == 200, answered.text
        async with asyncio.timeout(30):
            while True:
                if (await app.service.get(run_id)).status in {"completed", "failed", "aborted"}:
                    break
                await app.service.reconcile_inputs()
                await asyncio.sleep(0.02)
        final = await app.store.snapshot(run_id)
        assert final.run.status == "completed", final.run
        assert worker.requests == 2
        assert len([event for event in final.events if event.kind == "user_input_reply"]) == 1
        assert len([event for event in final.events if event.kind == "user_input_request"]) == 1
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            replay = await client.post(url, json=body)
            assert replay.status_code == 200, replay.text
            assert replay.json() == answered.json()
        assert worker.requests == 2
    finally:
        await asyncio.wait_for(app.close(), 20)
