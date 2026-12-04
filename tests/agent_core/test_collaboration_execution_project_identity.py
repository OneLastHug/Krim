"""Peer project identity follows the explicit source grant, never account defaults."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import func, select, update

from krim_agent.accounts.service import IdentityService
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
    TextBlock,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.providers.types import ModelText
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sessions.types import SessionCreate
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries,
    execution_segments,
)
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages
from krim_agent.storage.models import sessions, turns
from krim_agent.storage.project_membership_models import project_defaults, project_memberships
from krim_agent.storage.sandbox_models import sandbox_projects, sandbox_session_bindings
from krim_agent.storage.sqlite import SQLiteStore


class ReplyProvider:
    """Stable implementation across application reopen; no network or paid model."""

    def __init__(self):
        self.calls = 0
        self.histories = []

    async def stream(self, messages, tools):
        self.calls += 1
        self.histories.append(list(messages))
        yield ModelText(text="Peer response.")

    async def close(self):
        pass


@asynccontextmanager
async def managed_application(tmp_path: Path, provider=None, *, registry=None, policy=None):
    database = tmp_path / "project-identity.sqlite"
    store = await SQLiteStore.open(database)
    identities = await IdentityService.open(store)
    try:
        bootstrap = await identities.bootstrap("Project identity fixture", request_key="boot")
        token = str(bootstrap.token)
    finally:
        await identities.close()
        await store.close()
    model = provider or ReplyProvider()
    app = await open_application(
        database, provider=model, sandbox_configuration=SandboxConfiguration(),
        registry=registry, policy=policy,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor = app.identities.authenticate("Bearer " + token)
        workspace = actor.memberships[0].workspace_id
        yield app, actor, workspace, model
    finally:
        await app.close()


async def seed_peer(app, actor, workspace, *, project_id=None):
    collaboration = app.collaboration
    await collaboration.agents.create(
        actor, workspace, AgentConfiguration(name="Peer", role_prompt="Inspect the message."),
        agent_id="peer",
    )
    await collaboration.conversations.create(
        actor, workspace, ConversationCreate(
            title="Peer room", project_id=project_id,
            participants=(ParticipantRef(kind="agent", id="peer"),),
        ), conversation_id="room",
    )
    return await collaboration.resolve_human_grant(actor, workspace, "room", "message")


async def send_peer(app, grant, key="input"):
    return await app.collaboration.messages.accept(
        MessageRequest(
            request_key=key, conversation_id="room", content=(TextBlock(text="Please reply."),),
            audience=AudienceRequest(kind="agents", agent_ids=("peer",)),
        ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


async def terminal_delivery(app, identity):
    async with asyncio.timeout(40):
        while True:
            async def read(connection):
                return (await connection.execute(select(collab_deliveries).where(
                    collab_deliveries.c.id == identity,
                ))).mappings().one()
            row = await app.store.work_read(read)
            if row["status"] in {"completed", "failed", "cancelled"}:
                return dict(row)
            await asyncio.sleep(0.025)


async def project_binding(app, session_id):
    async def read(connection):
        return (await connection.execute(select(sandbox_session_bindings).where(
            sandbox_session_bindings.c.session_id == session_id,
        ))).mappings().first()
    return await app.store.work_read(read)


async def test_managed_peer_without_project_replies_without_inheriting_default(tmp_path: Path):
    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        # Ordinary Code sessions keep their historical default-project behavior.
        code = await app.sessions.create(actor, workspace, SessionCreate(request_key="code"))
        default = await project_binding(app, code.id)
        assert default is not None and default["project_id"] is not None
        grant = await seed_peer(app, actor, workspace)
        assert grant.project_id is None
        accepted = await send_peer(app, grant)
        delivery = await terminal_delivery(app, accepted.deliveries[0].id)
        assert delivery["status"] == "completed", (delivery["status"], delivery["code"])
        assert provider.calls == 1
        peer = await project_binding(app, delivery["launch"]["session_id"])
        assert peer is None
        assert delivery["reply_message_id"] is not None


async def settle_mapping(app, identity):
    async with asyncio.timeout(20):
        while True:
            async def read(connection):
                return await connection.scalar(select(execution_deliveries.c.status).where(
                    execution_deliveries.c.delivery_id == identity,
                ))
            if await app.store.work_read(read) != "active":
                return
            await asyncio.sleep(0.025)


async def make_project(app, actor, workspace, key):
    project = await app.sandbox.create_project(
        actor, {"workspace_id": workspace, "title": key}, request_key=key,
    )
    async def ready(connection):
        await connection.execute(update(sandbox_projects).where(
            sandbox_projects.c.project_id == project["project_id"],
        ).values(status="ready"))
        return True
    await app.store.work_write(ready, lambda: asyncio.sleep(0, result=None))
    return project["project_id"]


async def test_default_changes_and_message_replay_keep_projectless_segment(tmp_path: Path):
    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        code = await app.sessions.create(actor, workspace, SessionCreate(request_key="code"))
        old_default = (await project_binding(app, code.id))["project_id"]
        grant = await seed_peer(app, actor, workspace)
        one = await send_peer(app, grant)
        first = await terminal_delivery(app, one.deliveries[0].id)
        assert first["status"] == "completed"
        await settle_mapping(app, one.deliveries[0].id)
        other = await make_project(app, actor, workspace, "other")
        async def change_default(connection):
            await connection.execute(update(project_defaults).where(
                project_defaults.c.principal_id == actor.principal_id,
                project_defaults.c.workspace_id == workspace,
            ).values(project_id=other))
            await connection.execute(update(project_memberships).where(
                project_memberships.c.project_id == old_default,
                project_memberships.c.principal_id == actor.principal_id,
            ).values(access="none", revision=2))
            return True
        await app.store.work_write(change_default, lambda: asyncio.sleep(0, result=None))
        replay = await send_peer(app, grant)
        assert replay.replayed and replay.message.id == one.message.id
        two = await send_peer(app, grant, key="second")
        second = await terminal_delivery(app, two.deliveries[0].id)
        assert second["status"] == "completed"
        assert first["launch"]["session_id"] == second["launch"]["session_id"]
        assert first["launch"]["context_segment_id"] == second["launch"]["context_segment_id"]
        assert await project_binding(app, second["launch"]["session_id"]) is None
        assert provider.calls == 2
        next_code = await app.sessions.create(actor, workspace, SessionCreate(request_key="code2"))
        assert (await project_binding(app, next_code.id))["project_id"] == other
        async def counts(connection):
            return (await connection.scalar(select(func.count()).select_from(turns)),
                    await connection.scalar(select(func.count()).select_from(collab_messages)))
        assert await app.store.work_read(counts) == (2, 4)


async def test_public_rebind_rejects_old_publication_and_creates_fresh_safe_segment(tmp_path: Path):
    from krim_agent.collaboration.contracts import MessageRecord
    from krim_agent.sandbox.bindings import bind_project
    from krim_agent.sandbox.models import BindProjectBody
    from krim_agent.storage import sessions as session_sql

    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        grant = await seed_peer(app, actor, workspace)
        one = await send_peer(app, grant)
        first = await terminal_delivery(app, one.deliveries[0].id)
        assert first["status"] == "completed"
        await settle_mapping(app, one.deliveries[0].id)
        project = await make_project(app, actor, workspace, "rebind")
        session_id = first["launch"]["session_id"]
        session = await session_sql.get_session(app.store, session_id)
        await bind_project(app.sandbox, actor, session_id, BindProjectBody(
            expected_revision=0, expected_session_revision=session.revision, project_id=project,
        ), request_key="rebind-peer")
        async def stale_publication(connection):
            message = MessageRecord.model_validate(await connection.scalar(
                select(collab_messages.c.body).where(
                    collab_messages.c.id == first["reply_message_id"],
                ),
            ))
            return await app.collaboration.execution.publication_grant_in_transaction(
                connection, message,
            )
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.store.work_read(stale_publication)
        replay = await send_peer(app, grant)
        assert replay.replayed
        two = await send_peer(app, grant, key="second")
        second = await terminal_delivery(app, two.deliveries[0].id)
        assert second["status"] == "completed"
        assert second["launch"]["session_id"] != session_id
        assert await project_binding(app, second["launch"]["session_id"]) is None
        assert provider.calls == 2


@pytest.mark.parametrize("mutation", ["rebind", "acl", "acl_revision"])
async def test_explicit_project_drift_cannot_resume_immutable_turn(tmp_path: Path, mutation):
    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        project = await make_project(app, actor, workspace, "explicit")
        grant = await seed_peer(app, actor, workspace, project_id=project)
        execution = app.collaboration.execution
        async with execution._lifecycle:
            execution._worker.cancel()
            await asyncio.gather(execution._worker, return_exceptions=True)
            execution._worker = None
        # Keep input queued while mutating the durable authorization binding.
        create = app.sessions.create
        async def paused_create(*args, **kwargs):
            session = await create(*args, **kwargs)
            async def pause(connection):
                await connection.execute(update(sessions).where(
                    sessions.c.id == session.id,
                ).values(dispatch_paused=True))
                return True
            await app.store.work_write(pause, lambda: asyncio.sleep(0, result=None))
            return session
        app.sessions.create = paused_create
        accepted = await send_peer(app, grant)
        claim = await execution.deliveries.claim("drift", now=time.time(), lease_seconds=120)
        launch = await execution.bind(claim)
        assert (await project_binding(app, launch.session_id))["project_id"] == project
        async def mutate(connection):
            if mutation == "rebind":
                await connection.execute(update(sandbox_session_bindings).where(
                    sandbox_session_bindings.c.session_id == launch.session_id,
                ).values(revision=2))
            else:
                await connection.execute(update(project_memberships).where(
                    project_memberships.c.project_id == project,
                    project_memberships.c.principal_id == actor.principal_id,
                ).values(access="read" if mutation == "acl_revision" else "none", revision=2))
            return True
        await app.store.work_write(mutate, lambda: asyncio.sleep(0, result=None))
        with pytest.raises(
            ServiceError,
            match="permission_denied|not_found|target_binding_changed|environment_binding_changed",
        ):
            await execution.bind(claim)
        async def count(connection):
            return await connection.scalar(select(func.count()).select_from(turns))
        assert await app.store.work_read(count) == 1
        assert provider.calls == 0
        immutable = await execution.deliveries.launch(accepted.deliveries[0].id)
        assert immutable.turn_id == launch.turn_id


async def test_projectless_message_replay_survives_reopen_without_another_turn(tmp_path: Path):
    from krim_agent.sessions.types import ControlRequest
    from krim_agent.storage import sessions as session_sql

    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        grant = await seed_peer(app, actor, workspace)
        accepted = await send_peer(app, grant)
        first = await terminal_delivery(app, accepted.deliveries[0].id)
        assert first["status"] == "completed"
        await settle_mapping(app, accepted.deliveries[0].id)
        await app.close()
        reopened_provider = ReplyProvider()
        reopened = await open_application(
            tmp_path / "project-identity.sqlite", provider=reopened_provider,
            sandbox_configuration=SandboxConfiguration(),
            collaboration_configuration=CollaborationConfiguration(enabled=True),
        )
        try:
            live_actor = reopened.identities.resolve(actor.principal_id)
            refreshed = await reopened.collaboration.resolve_human_grant(
                live_actor, workspace, "room", "message",
            )
            replay = await send_peer(reopened, refreshed)
            assert replay.replayed and replay.deliveries[0].id == accepted.deliveries[0].id
            assert reopened_provider.calls == 0 and provider.calls == 1
            session = await session_sql.get_session(reopened.store, first["launch"]["session_id"])
            # Store recovery pauses old Session queues; resume is explicit.
            if session.dispatch_paused:
                await reopened.sessions.control(
                    live_actor, workspace, session.id, "resume", ControlRequest(
                        request_key="resume-peer", expected_revision=session.revision,
                    ),
                )
            new = await send_peer(reopened, refreshed, key="after-reopen")
            second = await terminal_delivery(reopened, new.deliveries[0].id)
            assert second["status"] == "completed"
            assert second["launch"]["session_id"] == first["launch"]["session_id"]
            assert await project_binding(reopened, second["launch"]["session_id"]) is None
            async def counts(connection):
                return (await connection.scalar(select(func.count()).select_from(turns)),
                        await connection.scalar(select(func.count()).select_from(collab_messages)))
            assert await reopened.store.work_read(counts) == (2, 4)
            assert reopened_provider.calls == 1
        finally:
            await reopened.close()


@pytest.mark.parametrize("tool_name", ["read", "write"])
async def test_projectless_grant_cannot_invoke_project_tools_by_default_project_id(
    tmp_path: Path, tool_name,
):
    from pydantic import Field

    from krim_agent.contracts import StrictModel
    from krim_agent.providers.types import ModelToolCall
    from krim_agent.tools.core import ToolSpec
    from krim_agent.tools.registry import ToolRegistry

    effects = []
    target_project = {}
    class ProjectArguments(StrictModel):
        project_id: str
        path: str = Field(min_length=1)
    class ToolProvider(ReplyProvider):
        async def stream(self, messages, tools):
            self.calls += 1
            yield ModelToolCall(
                id="project-attempt", name=tool_name,
                arguments={"project_id": target_project["id"], "path": "private.txt"},
            )
    async def unavailable(arguments):
        raise AssertionError("Use scoped executor")
    async def execute(invocation, arguments, context):
        effects.append(arguments.path)
        return {"read_or_written": arguments.path}
    async def allow(invocation):
        return "allow"
    definition = ToolSpec(
        name=tool_name, parameters=ProjectArguments, executor=unavailable,
        scoped_executor=execute, capability=tool_name, risk=tool_name,
        output_schema={"type": "object"}, version="test/1", implementation_digest="e" * 64,
    )
    async with managed_application(
        tmp_path, ToolProvider(), registry=ToolRegistry((definition,)), policy=allow,
    ) as (app, actor, workspace, provider):
        project = await make_project(app, actor, workspace, "ungranted")
        target_project["id"] = project
        grant = await seed_peer(app, actor, workspace)
        accepted = await send_peer(app, grant)
        delivery = await terminal_delivery(app, accepted.deliveries[0].id)
        assert delivery["status"] in {"failed", "cancelled"}
        assert provider.calls == 1 and effects == []
        assert await project_binding(app, delivery["launch"]["session_id"]) is None
        turn = await app.sessions.turn(
            actor, workspace, delivery["launch"]["session_id"], delivery["launch"]["turn_id"],
        )
        events = await app.service.events(turn.run_id)
        assert not any(event.kind == "tool_start" for event in events)


async def test_old_project_policy_segment_is_not_reused_for_a_new_message(tmp_path: Path):
    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        grant = await seed_peer(app, actor, workspace)
        one = await send_peer(app, grant)
        first = await terminal_delivery(app, one.deliveries[0].id)
        assert first["status"] == "completed"
        await settle_mapping(app, one.deliveries[0].id)
        async def old_policy(connection):
            segment = (await connection.execute(select(execution_segments).where(
                execution_segments.c.id == first["launch"]["context_segment_id"],
            ))).mappings().one()
            await connection.execute(update(execution_segments).where(
                execution_segments.c.id == segment["id"],
            ).values(context_key=fingerprint({
                "grant": grant.context_key(), "agent": segment["agent"], "project_revision": None,
            })))
            return True
        await app.store.work_write(old_policy, lambda: asyncio.sleep(0, result=None))
        replay = await send_peer(app, grant)
        assert replay.replayed and replay.deliveries[0].id == one.deliveries[0].id
        two = await send_peer(app, grant, key="new-policy")
        second = await terminal_delivery(app, two.deliveries[0].id)
        assert second["status"] == "completed"
        assert second["launch"]["session_id"] != first["launch"]["session_id"]
        assert second["launch"]["context_segment_id"] != first["launch"]["context_segment_id"]
        assert provider.calls == 2
        immutable = await app.collaboration.deliveries.launch(one.deliveries[0].id)
        assert immutable.turn_id == first["launch"]["turn_id"]


async def test_different_source_actor_still_denied_before_session_or_model(tmp_path: Path):
    from krim_agent.accounts.models import CreateAccountBody
    from krim_agent.security import Membership

    async with managed_application(tmp_path) as (app, actor, workspace, provider):
        await seed_peer(app, actor, workspace)
        created = await app.identities.create_account(actor, CreateAccountBody(
            display_name="Source", memberships=(Membership(workspace_id=workspace),),
        ), request_key="source-account")
        issued = await app.identities.issue_key(
            actor, created.account.principal_id, {}, request_key="source-key",
        )
        source = app.identities.authenticate("Bearer " + str(issued.token))
        conversation = await app.collaboration.conversations.get(actor, workspace, "room")
        await app.collaboration.conversations.set_member(
            actor, workspace, "room", ParticipantRef(kind="human", id=source.principal_id),
            expected_revision=conversation.revision,
        )
        grant = await app.collaboration.resolve_human_grant(source, workspace, "room", "message")
        accepted = await send_peer(app, grant)
        delivery = await terminal_delivery(app, accepted.deliveries[0].id)
        assert delivery["status"] == "cancelled" and delivery["code"] == "permission_denied"
        assert delivery["launch"] is None and provider.calls == 0
        async def count(connection):
            return await connection.scalar(select(func.count()).select_from(turns))
        assert await app.store.work_read(count) == 0
