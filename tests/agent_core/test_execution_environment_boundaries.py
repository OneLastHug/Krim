"""Environment selection, role ceilings, invalidation and real read projections."""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from test_collaboration_e2e_authority import send, wait_delivery
from test_execution_environment_resolution import (
    Script,
    create_session,
    environment_application,
    frozen_session,
    open_room,
    peer_session_id,
)

from krim_agent.api.server import create_app
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.contracts import ParticipantRef
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.contracts import ServiceError
from krim_agent.execution_environments.views import session_capabilities
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import execution_environments as sql
from krim_agent.storage.collaboration_execution_models import execution_deliveries
from krim_agent.storage.models import turns
from krim_agent.storage.sandbox_models import sandbox_session_bindings


async def select_development(world):
    await world.app.development.prepare_project(world.actor, world.project, request_key="prepare")
    return await sql.set_preference(
        world.app.store, principal=world.actor, project_id=world.project,
        mode="development", expected_revision=0,
    )


async def test_prepared_development_does_not_override_default_sandbox(tmp_path, monkeypatch):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        await w.app.development.prepare_project(w.actor, w.project, request_key="prepare")
        decision = await w.app.environments.decide(
            principal=w.actor, project_id=w.project, requested=None,
        )
        assert (decision.kind, decision.selection_source) == ("sandbox", "host")
        explicit = await w.app.sessions.create(w.actor, w.workspace, SessionCreate(
            request_key="explicit-development", project_id=w.project,
            target_key="target-development",
        ))
        assert explicit.target_key == "target-development"


async def test_no_project_source_has_only_nonproject_tools(tmp_path, monkeypatch):
    provider = Script()
    seen = []
    original = provider.stream

    async def capture(messages, tools):
        seen.append({tool["name"] for tool in tools})
        async for item in original(messages, tools):
            yield item
    provider.stream = capture
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as w:
        grant = await open_room(w.app, w.actor, w.workspace, None)
        accepted = await send(w.app, grant, "none", "room", targets=("alpha",), text="讨论")
        await wait_delivery(accepted.deliveries[0].id, w.app)
        session_id = await peer_session_id(w.app, accepted.deliveries[0].id)
        assert await w.app.store.work_read(lambda conn: conn.scalar(
            select(sandbox_session_bindings.c.session_id).where(
                sandbox_session_bindings.c.session_id == session_id,
            )
        )) is None
        assert seen and "plan_read" in seen[0]
        assert not any(name.startswith("sandbox_") or name == "shell" for name in seen[0])
        assert not {"collab_create_agent", "collab_create_conversation", "collab_invite"} & seen[0]
        view = await session_capabilities(w.app, w.actor, w.workspace, session_id)
        assert view["environment"]["kind"] == "none"
        assert view["project_id"] is None
        assert view["context"]["policy"]["reserved_output_tokens"] == 2048
        assert {item["name"] for item in view["last_model_request_tools"]["tools"]} == seen[-1]


async def test_empty_role_tool_tuple_really_means_no_tools(tmp_path, monkeypatch):
    provider = Script()
    captured = []
    original = provider.stream

    async def capture(messages, tools):
        captured.append(list(tools))
        async for item in original(messages, tools):
            yield item
    provider.stream = capture
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as w:
        c = w.app.collaboration
        await c.agents.create(w.actor, w.workspace, AgentConfiguration(
            name="empty", role_prompt="只讨论", tools=(),
        ), agent_id="empty")
        await c.conversations.create(w.actor, w.workspace, ConversationCreate(
            title="empty", project_id=w.project,
            participants=(ParticipantRef(kind="agent", id="empty"),),
        ), conversation_id="empty")
        grant = await c.resolve_human_grant(w.actor, w.workspace, "empty", "message")
        accepted = await send(w.app, grant, "empty", "empty", targets=("empty",), text="讨论")
        await wait_delivery(accepted.deliveries[0].id, w.app)
        assert captured == [[]]
        sid = await peer_session_id(w.app, accepted.deliveries[0].id)
        view = await session_capabilities(w.app, w.actor, w.workspace, sid)
        assert view["role_tool_ceiling"] == []
        assert view["policy_eligible_tools"] == []
        assert view["last_model_request_tools"]["tools"] == []


async def test_unavailable_bound_environment_never_falls_back(tmp_path, monkeypatch):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        await select_development(w)
        session = await create_session(w.app, w.actor, w.workspace, w.project)
        from krim_agent.storage.development_models import development_environments

        record = await w.app.store.work_read(lambda conn: conn.scalar(
            select(development_environments.c.record).where(
                development_environments.c.project_id == w.project,
            )
        ))
        from krim_agent.development.contracts import EnvironmentHandle

        old = await w.app.development.repositories.environments.resolve(
            EnvironmentHandle.model_validate(record["environment"]),
        )
        await w.app.development.repositories.environments.compare_and_swap(old, replace(
            old, revision=old.revision + 1,
            environment=old.environment.model_copy(update={"state": "stopped"}),
        ))
        with pytest.raises(ServiceError, match="environment_not_ready"):
            await create_session(w.app, w.actor, w.workspace, w.project)
        view = await session_capabilities(w.app, w.actor, w.workspace, session.id)
        assert view["binding_error"] == "environment_not_ready"
        assert view["environment"]["kind"] == "development"
        assert view["policy_eligible_tools"] == []
        # The original descriptor remains unchanged; no adapter migration.
        assert (await frozen_session(w.app, session.id))["target_key"] == "target-development"
        if output := os.environ.get("KRIM_ENV_EVIDENCE_DIR"):
            def save():
                destination = Path(output)
                destination.mkdir(parents=True, exist_ok=True)
                with (destination / "unavailable-capabilities.json").open("x") as stream:
                    json.dump(view, stream, ensure_ascii=False, indent=2)
            await asyncio.to_thread(save)


async def test_create_replay_keeps_original_binding_after_preference_change(tmp_path, monkeypatch):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        request = SessionCreate(request_key="one-create", project_id=w.project)
        first = await w.app.sessions.create(w.actor, w.workspace, request)
        await select_development(w)
        replay = await w.app.sessions.create(w.actor, w.workspace, request)
        assert replay.id == first.id and replay.target_key == "target-http"
        # The old frozen environment rejects a new input rather than switching
        # adapter or reading old tool results under the new authority.
        turn = await w.app.sessions.submit(w.actor, w.workspace, first.id, TurnRequest(
            request_key="new-input", expected_revision=0, text="new",
        ))
        result = await w.app.sessions.wait(w.actor, w.workspace, first.id, turn.id)
        assert result.status == "failed" and result.code == "environment_binding_changed"


async def test_old_delivery_never_creates_a_second_turn_after_environment_change(
    tmp_path, monkeypatch,
):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        grant = await open_room(w.app, w.actor, w.workspace, w.project)
        first = await send(w.app, grant, "once", "room", targets=("alpha",), text="once")
        await wait_delivery(first.deliveries[0].id, w.app)
        await select_development(w)
        replay = await send(w.app, grant, "once", "room", targets=("alpha",), text="once")
        assert replay.replayed and replay.message.id == first.message.id
        count = await w.app.store.work_read(lambda conn: conn.scalar(
            select(func.count()).select_from(execution_deliveries),
        ))
        turns_count = await w.app.store.work_read(lambda conn: conn.scalar(
            select(func.count()).select_from(turns),
        ))
        assert count == turns_count == 1


async def test_capability_api_matches_actual_request_and_frozen_context(tmp_path, monkeypatch):
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as w:
        await select_development(w)
        grant = await open_room(w.app, w.actor, w.workspace, w.project)
        accepted = await send(w.app, grant, "view", "room", targets=("alpha",), text="view")
        await wait_delivery(accepted.deliveries[0].id, w.app)
        sid = await peer_session_id(w.app, accepted.deliveries[0].id)
        api = create_app(application=w.app)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + w.token},
            ) as client,
        ):
            route = f"/v2/workspaces/{w.workspace}/sessions/{sid}/execution-environment"
            response = await client.get(route)
            assert response.status_code == 200, response.text
            data = response.json()
            project_route = (f"/v2/workspaces/{w.workspace}/projects/{w.project}"
                             "/execution-environment")
            preference = await client.get(project_route)
            assert preference.status_code == 200, preference.text
            assert preference.json()["mode"] == "development"
            conflict = await client.put(project_route, json={
                "mode": "sandbox", "expected_revision": 0,
            })
            assert conflict.status_code == 409
        assert data["environment_label"] == "开发工作区"
        assert len(data["environment_tools"]) == 11
        assert data["role"]["role_prompt"] == "Role alpha"
        assert data["role"]["agent"]["version"] == 1
        assert data["context"]["source"] == "session.context_policy"
        assert data["context"]["policy"]["max_tokens"] == 1_000_000
        assert data["last_model_request_tools"]["tools"]
        assert data["binding_error"] is None
        if output := os.environ.get("KRIM_ENV_EVIDENCE_DIR"):
            def save():
                destination = Path(output)
                destination.mkdir(parents=True, exist_ok=True)
                with (destination / "development-capabilities.json").open("x") as stream:
                    json.dump(data, stream, ensure_ascii=False, indent=2)
            await asyncio.to_thread(save)


async def test_capture_sandbox_and_projectless_api_values(tmp_path, monkeypatch):
    captured = {}
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        project_session = await create_session(w.app, w.actor, w.workspace, w.project)
        no_project = await w.app.sessions.create(w.actor, w.workspace, SessionCreate(
            request_key="no-project-capture",
        ), use_default_project=False)
        api = create_app(application=w.app)
        async with (
            api.router.lifespan_context(api),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer " + w.token},
            ) as client,
        ):
            for name, session in (("sandbox", project_session), ("none", no_project)):
                response = await client.get(
                    f"/v2/workspaces/{w.workspace}/sessions/{session.id}/execution-environment",
                )
                assert response.status_code == 200, response.text
                captured[name] = response.json()
        assert len(captured["sandbox"]["environment_tools"]) == 17
        assert captured["none"]["environment_tools"] == []
        assert captured["none"]["project_id"] is None
        if output := os.environ.get("KRIM_ENV_EVIDENCE_DIR"):
            def save():
                destination = Path(output)
                destination.mkdir(parents=True, exist_ok=True)
                for name, value in captured.items():
                    with (destination / (name + "-capabilities.json")).open("x") as stream:
                        json.dump(value, stream, ensure_ascii=False, indent=2)
            await asyncio.to_thread(save)
