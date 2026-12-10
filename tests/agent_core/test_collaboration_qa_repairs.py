from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from test_collaboration_e2e_authority import send, wait_delivery
from test_collaboration_execution import install, seed, wait_terminal
from test_collaboration_execution import send as local_send
from test_execution_environment_resolution import (
    Script,
    environment_application,
    open_room,
    peer_session_id,
)

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import MessageOrigin, MessageRequest, TextBlock
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.execution_environments.views import session_capabilities
from krim_agent.observability import project_trace
from krim_agent.providers.openai_compatible import ProviderError
from krim_agent.security import LOCAL
from krim_agent.sessions.types import ControlRequest, SessionCreate, TurnRequest
from krim_agent.storage import session_lifecycle, session_sidebar
from krim_agent.storage.sandbox_models import sandbox_projects
from krim_agent.storage.session_origins import session_origins
from krim_agent.subagents.mailbox import MailboxWakeups
from tests.support.fake_provider import FakeProvider


async def test_peer_sessions_are_hidden_before_mapping_and_through_lifecycle(tmp_path):
    async with await open_application(tmp_path / "origins.sqlite", provider=FakeProvider()) as app:
        normal = await app.sessions.create(
            LOCAL, "local", SessionCreate(request_key="normal", title="Same role"),
            use_default_project=False,
        )
        internal = await app.sessions.create(
            LOCAL, "local", SessionCreate(request_key="internal", title="Same role"),
            use_default_project=False, origin="collaboration",
        )
        assert [item.id for item in await app.sessions.list(LOCAL, "local", 0, 1)] == [normal.id]
        layout = await session_sidebar.get(app.store, principal=LOCAL, workspace="local")
        assert [item.session_id for item in layout.sessions] == [normal.id]
        assert (await app.sessions.get(LOCAL, "local", internal.id)).id == internal.id
        with pytest.raises(ServiceError, match="key_conflict"):
            await app.sessions.create(
                LOCAL, "local", SessionCreate(request_key="internal", title="Same role"),
                use_default_project=False,
            )
        await app.sessions.control(
            LOCAL, "local", internal.id, "close",
            ControlRequest(request_key="close", expected_revision=internal.revision),
        )
        for action, view in (("archive", "archived"), ("trash", "trash")):
            current = await app.sessions.get(LOCAL, "local", internal.id)
            await session_lifecycle.apply(
                app.store, principal_id="local", workspace="local", session_id=internal.id,
                request_key=action, expected_revision=current.lifecycle_revision, action=action,
            )
            assert await app.sessions.list(LOCAL, "local", 0, 50, view=view) == []


async def test_schema28_upgrade_backfills_only_authoritative_peer_sessions(tmp_path):
    path = tmp_path / "migration.sqlite"
    app = await open_application(
        path, provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        service = await install(app)
        grant = await seed(app, names=("alpha",))
        await local_send(app, grant, targets=("alpha",))
        delivery = (await wait_terminal(app, service, count=1))[0]
        internal_id = delivery["launch"]["session_id"]
        normal = await app.sessions.create(
            LOCAL, "local", SessionCreate(request_key="normal", title="alpha"),
            use_default_project=False,
        )
    finally:
        await app.close()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE session_origins")
        conn.execute("DROP TABLE collab_project_changes")
        conn.execute("PRAGMA user_version=28")
    async with await open_application(path, provider=FakeProvider()) as upgraded:
        visible = await upgraded.sessions.list(LOCAL, "local", 0, 50)
        assert [item.id for item in visible] == [normal.id]
        assert (await upgraded.sessions.get(LOCAL, "local", internal_id)).id == internal_id
        assert await upgraded.store.work_read(lambda conn: conn.scalar(select(
            session_origins.c.origin,
        ).where(session_origins.c.session_id == internal_id))) == "collaboration"


async def test_group_project_binding_keeps_old_grants_frozen(tmp_path, monkeypatch):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        service = w.app.collaboration.conversations
        group = await service.create(
            w.actor, w.workspace, ConversationCreate(title="Project group"),
        )
        old_grant = await w.app.collaboration.resolve_human_grant(
            w.actor, w.workspace, group.id, "message",
        )
        original_message = await w.app.collaboration.messages.accept(
            MessageRequest(
                request_key="before-binding", conversation_id=group.id,
                content=(TextBlock(text="Preserve this project discussion"),),
            ), sender=old_grant.requester, origin=MessageOrigin(source="krim"), grant=old_grant,
        )
        bound = await service.set_project(
            w.actor, w.workspace, group.id, w.project,
            expected_revision=group.revision, request_key="bind",
        )
        assert bound.project_id == w.project
        assert bound.revision == group.revision + 1
        assert bound.visibility_revision == group.visibility_revision
        replay = await service.set_project(
            w.actor, w.workspace, group.id, w.project,
            expected_revision=group.revision, request_key="bind",
        )
        assert replay == bound
        with pytest.raises(ServiceError, match="permission_denied"):
            await w.app.collaboration.authorizer.recheck(old_grant)
        current_grant = await w.app.collaboration.resolve_human_grant(
            w.actor, w.workspace, group.id, "read",
        )
        history = await w.app.collaboration.messages.messages(
            current_grant, conversation_id=group.id, after_seq=0, through_seq=100,
        )
        assert [message.id for message in history] == [original_message.message.id]
        another = await w.app.sandbox.create_project(
            w.actor, {"workspace_id": w.workspace, "title": "Next project"}, request_key="next",
        )
        with pytest.raises(ServiceError, match="revision_conflict"):
            await service.set_project(
                w.actor, w.workspace, group.id, another["project_id"],
                expected_revision=group.revision, request_key="stale",
            )
        changed = await service.set_project(
            w.actor, w.workspace, group.id, another["project_id"],
            expected_revision=bound.revision, request_key="switch",
        )
        assert changed.project_id == another["project_id"]
        late_replay = await service.set_project(
            w.actor, w.workspace, group.id, w.project,
            expected_revision=group.revision, request_key="bind",
        )
        assert late_replay == bound
        current = await service.get(w.actor, w.workspace, group.id)
        assert current.project_id == another["project_id"]


async def test_unprepared_project_allows_discussion_but_fences_tools(tmp_path, monkeypatch):
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as w:
        await w.app.store.work_write(
            lambda conn: conn.execute(update(sandbox_projects).where(
                sandbox_projects.c.project_id == w.project,
            ).values(status="unprovisioned")), AsyncMock(return_value=None),
        )
        grant = await open_room(w.app, w.actor, w.workspace, w.project)
        receipt = await send(
            w.app, grant, "discuss", "room", targets=("alpha",), text="Discuss the plan",
        )
        await wait_delivery(receipt.deliveries[0].id, w.app)
        session_id = await peer_session_id(w.app, receipt.deliveries[0].id)
        capabilities = await session_capabilities(w.app, w.actor, w.workspace, session_id)
        assert capabilities["environment"]["kind"] == "none"
        assert capabilities["environment"]["identity"]["discussion_only"] is True
        assert provider.calls
        assert all(not item["eligible"] for item in capabilities["tools"]
                   if item["name"] in {"read", "write", "shell", "spawn_agent"})


async def test_queued_group_delivery_prevents_project_switch(tmp_path, monkeypatch):
    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as w:
        await install(w.app)
        grant = await open_room(w.app, w.actor, w.workspace, w.project)
        await send(w.app, grant, "queued", "room", targets=("alpha",), text="Inspect")
        another = await w.app.sandbox.create_project(
            w.actor, {"workspace_id": w.workspace, "title": "Other"}, request_key="other",
        )
        group = await w.app.collaboration.conversations.get(w.actor, w.workspace, "room")
        with pytest.raises(ServiceError, match="workspace_busy"):
            await w.app.collaboration.conversations.set_project(
                w.actor, w.workspace, "room", another["project_id"],
                expected_revision=group.revision, request_key="switch-busy",
            )
        current = await w.app.collaboration.conversations.get(w.actor, w.workspace, "room")
        assert current.project_id == w.project and current.revision == group.revision


async def test_lost_publish_is_recovered_before_wait_deadline():
    wakeups = MailboxWakeups()
    ready = asyncio.Event()
    rows = []

    async def read(_cursor):
        ready.set()
        return list(rows)

    waiter = asyncio.create_task(wakeups.wait("parent", 0, read, seconds=30))
    await ready.wait()
    rows.append({"seq": 1, "kind": "result", "code": "provider_http_error"})
    assert await asyncio.wait_for(waiter, 3) == rows
    await wakeups.close()


async def test_model_http_failure_keeps_a_closed_failed_trace(tmp_path):
    class FailingProvider:
        async def stream(self, messages, tools):
            raise ProviderError("provider_http_error", 401)
            yield

        async def close(self):
            pass

    async with await open_application(
        tmp_path / "failure.sqlite", provider=FailingProvider(),
    ) as app:
        session = await app.sessions.create(LOCAL, "local", SessionCreate(request_key="s"))
        turn = await app.sessions.submit(LOCAL, "local", session.id, TurnRequest(
            request_key="t", text="Run", expected_revision=session.revision,
        ))
        finished = await app.sessions.wait(LOCAL, "local", session.id, turn.id)
        assert finished.status == "failed" and finished.code == "provider_http_error"
        trace = project_trace(await app.store.snapshot(finished.run_id))
        assert trace.complete
        span = next(item for item in trace.spans if item.kind == "model")
        assert span.status == "error" and span.attributes["http_status"] == 401
        snapshot = await app.store.snapshot(finished.run_id)
        identified = replace(snapshot, target={
            **snapshot.target, "provider": {"config": {"model": "configured-model"}},
        })
        model_span = next(item for item in project_trace(identified).spans if item.kind == "model")
        assert model_span.attributes["model"] == "configured-model"


async def test_child_http_failure_notifies_parent_and_repeated_settlement_is_safe(tmp_path):
    from test_subagent_service_integration import Scripted, settle

    from krim_agent.providers.types import ModelToolCall
    from krim_agent.storage.subagent_models import subagent_child_runs, subagent_results
    from krim_agent.subagents.configuration import (
        SubagentProfileConfiguration,
        SubagentsConfiguration,
    )
    from krim_agent.tools.registry import ToolRegistry

    parent = Scripted([ModelToolCall(
        id="spawn", name="spawn_agent", arguments={"task": "Inspect", "profile": "worker"},
    )])
    worker = Scripted([ProviderError("provider_http_error", 401)])
    async with await open_application(
        tmp_path / "child.sqlite", provider=parent, registry=ToolRegistry(()),
        subagent_configuration=SubagentsConfiguration(
            enabled=True, profiles={"worker": SubagentProfileConfiguration(model="worker")},
            default_profile="worker",
        ), model_routes={"worker": worker},
    ) as app:
        session = await app.sessions.create(LOCAL, "local", SessionCreate(request_key="parent"))
        turn = await app.sessions.submit(LOCAL, "local", session.id, TurnRequest(
            request_key="work", text="Delegate and report failures", expected_revision=0,
        ))
        _turn, result = await settle(app, session.id, turn.id)
        assert result.status == "completed"
        assert any("provider_http_error" in str(messages) for messages in parent.histories[1:])
        child_run = await app.store.work_read(
            lambda conn: conn.scalar(select(subagent_child_runs.c.run_id)),
        )
        await app.subagents.on_settled(child_run, "failed", "provider_http_error")
        count = await app.store.work_read(lambda conn: conn.execute(select(subagent_results.c.id)))
        assert len(count.all()) == 1
