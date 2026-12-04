"""Automatic peer dispatch through production composition; no helper installs."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from test_collaboration_channel_integration import env as env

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
from krim_agent.contracts import ServiceError
from krim_agent.providers.types import ModelText
from krim_agent.security import LOCAL
from krim_agent.sessions.types import ControlRequest, TurnRequest
from krim_agent.storage import sessions as sql
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.subagents.configuration import SubagentsConfiguration
from krim_agent.tools.session import SESSION_CAPABILITIES


class PeerScript:
    def __init__(self, *, gated=False):
        self.entered = {name: asyncio.Event() for name in ("alpha", "beta")}
        self.release = asyncio.Event()
        if not gated:
            self.release.set()
        self.histories = []
        self.schemas = []

    async def stream(self, messages, tools) -> AsyncIterator[ModelText]:
        role = next(name for name in self.entered if any(
            message.role == "system" and "Role " + name in message.content for message in messages
        ))
        self.histories.append(list(messages))
        self.schemas.append(tools)
        self.entered[role].set()
        await self.release.wait()
        yield ModelText(text="Reply from " + role + "; @beta remains ordinary text.")

    async def close(self):
        pass


async def seed(app, names=("alpha", "beta")):
    c = app.collaboration
    for name in names:
        await c.agents.create(
            LOCAL, "local", AgentConfiguration(name=name, role_prompt="Role " + name),
            agent_id=name,
        )
    await c.conversations.create(
        LOCAL, "local", ConversationCreate(
            title="Peers", participants=tuple(ParticipantRef(kind="agent", id=name)
                                               for name in names),
        ), conversation_id="room",
    )
    return await c.resolve_human_grant(LOCAL, "local", "room", "message")


async def send(app, grant, key, *, targets=()):
    return await app.collaboration.messages.accept(
        MessageRequest(
            request_key=key, conversation_id="room", content=(TextBlock(text="Please inspect"),),
            audience=(AudienceRequest(kind="agents", agent_ids=targets)
                      if targets else AudienceRequest()),
        ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


async def terminal_deliveries(app, count):
    async with asyncio.timeout(60):
        while True:
            rows = await app.store.work_read(lambda conn: conn.execute(select(collab_deliveries)))
            values = [dict(row) for row in rows.mappings()]
            if len(values) == count and all(row["status"] in {
                "completed", "failed", "cancelled",
            } for row in values):
                return values
            assert app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def test_application_automatically_dispatches_independent_peers_with_frozen_roles(tmp_path):
    provider = PeerScript(gated=True)
    app = await open_application(
        tmp_path / "automatic.sqlite", provider=provider,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
        subagent_configuration=SubagentsConfiguration(enabled=True),
    )
    try:
        c = app.collaboration
        assert c.execution is not None and c.execution._worker is not None
        grant = await seed(app)
        background = await send(app, grant, "background")
        assert background.deliveries == ()
        accepted = await send(app, grant, "directed", targets=("alpha", "beta"))
        assert len(accepted.deliveries) == 2
        await asyncio.wait_for(asyncio.gather(
            provider.entered["alpha"].wait(), provider.entered["beta"].wait(),
        ), 40)
        assert len(provider.histories) == 2
        provider.release.set()
        deliveries = await terminal_deliveries(app, 2)
        assert all(row["status"] == "completed" for row in deliveries), deliveries
        assert len({row["launch"]["session_id"] for row in deliveries}) == 2
        assert len({row["launch"]["turn_id"] for row in deliveries}) == 2
        turns = [await sql.get_turn(app.store, row["launch"]["turn_id"]) for row in deliveries]
        assert len({turn.run_id for turn in turns}) == 2
        for row, turn in zip(deliveries, turns, strict=True):
            context = (await app.store.snapshot(turn.run_id)).session_context
            assert "Role " + row["target_agent_id"] in context.frozen.system_prompt
        history = await c.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert len(history) == 4
        replies = [message for message in history if message.sender.kind == "agent"]
        assert {message.sender.id for message in replies} == {"alpha", "beta"}
        assert all(message.audience.agent_ids == () for message in replies)
        replay = await send(app, grant, "directed", targets=("alpha", "beta"))
        assert replay.replayed and replay.message.id == accepted.message.id
        assert len(await terminal_deliveries(app, 2)) == 2
        names = {tool["name"] for tools in provider.schemas for tool in tools}
        assert {"collab_send", "collab_read", "send_message", "list_agents"} <= names
        # Bundle is installed, but this role did not opt in to delegation.
        assert "spawn_agent" not in names
        assert "spawn_agent" in {tool["name"] for tool in
                                  app.service.bindings["target-http"].loop.executor.registry.schemas()}
        binding = app.service.bindings["target-http"]
        binding.assert_current()
        assert c.execution in app.service.lifecycle.observers
        assert app.collaboration_resources in app.service.lifecycle.observers
        assert app.subagents in app.service.lifecycle.observers
    finally:
        provider.release.set()
        await app.close()
    assert c.execution.closed and app.collaboration_resources.closed and app.store.closed


async def test_startup_scope_guard_rejects_queued_input_without_delivery_in_peer_session(tmp_path):
    path = tmp_path / "queued.sqlite"
    provider = PeerScript()
    configuration = CollaborationConfiguration(enabled=True)
    app = await open_application(path, provider=provider, collaboration_configuration=configuration)
    grant = await seed(app, names=("alpha",))
    await send(app, grant, "first", targets=("alpha",))
    delivered = (await terminal_deliveries(app, 1))[0]
    peer_session = delivered["launch"]["session_id"]
    settings = app.settings
    await app.close()
    store = await SQLiteStore.open(path)
    try:
        session = await sql.get_session(store, peer_session)
        orphan = await sql.submit(
            store, peer_session,
            TurnRequest(request_key="unbound", text="Do not execute",
                        expected_revision=session.revision),
            settings, actor=LOCAL,
        )
    finally:
        await store.close()
    replay_provider = PeerScript()
    reopened = await asyncio.wait_for(open_application(
        path, provider=replay_provider, collaboration_configuration=configuration,
    ), 30)
    try:
        session = await reopened.sessions.get(LOCAL, "local", peer_session)
        assert session.dispatch_paused and replay_provider.histories == []
        await reopened.sessions.control(
            LOCAL, "local", peer_session, "resume",
            ControlRequest(request_key="resume-queued", expected_revision=session.revision),
        )
        try:
            finished = await asyncio.wait_for(
                reopened.sessions.wait(LOCAL, "local", peer_session, orphan.id), 30,
            )
        except TimeoutError:
            current = await asyncio.wait_for(sql.get_turn(reopened.store, orphan.id), 5)
            tasks = []
            for task in asyncio.all_tasks():
                if task is not asyncio.current_task() and not task.done():
                    tasks.append((task.get_name(), [
                        (frame.f_code.co_filename, frame.f_code.co_name, frame.f_lineno)
                        for frame in task.get_stack(limit=5)
                    ]))
            raise AssertionError((current, tasks)) from None
        assert finished.status == "failed" and finished.code == "permission_denied"
        assert replay_provider.histories == []
    finally:
        await asyncio.wait_for(reopened.close(), 30)


async def test_real_issued_agent_publication_uses_exact_grant_and_rechecks_message(env):
    from krim_agent.storage.collaboration_execution_models import execution_publications

    app, c, channels = env["app"], env["c"], env["channels"]
    grant = await c.resolve_human_grant(LOCAL, "local", "room", "message")
    for index in range(2):
        await send(app, grant, "channel-" + str(index), targets=("peer",))
        await c.execution.run_once()
        deliveries = await terminal_deliveries(app, index + 1)
        assert all(row["status"] == "completed" for row in deliveries), deliveries
    history = await c.messages.messages(
        grant, conversation_id="room", after_seq=0, through_seq=100,
    )
    replies = [message for message in history if message.sender.kind == "agent"]
    assert len(replies) == 2
    installation = await channels.installations.get(LOCAL, "platform")
    issued = []
    for message in replies:
        selected = await app.store.work_read(
            lambda conn, message=message: (
                c.execution.publication_grant_in_transaction(conn, message)
            ),
        )
        proof = await app.store.work_read(lambda conn, message=message: conn.scalar(
            select(execution_publications.c.grant_id).where(
                execution_publications.c.run_id == message.origin.source_run_id,
                execution_publications.c.request_key == message.request_key,
            ),
        ))
        assert selected.grant_id == proof
        issued.append(proof)
        await app.store.work_read(lambda conn, message=message: c.channel_host.publish(
            installation, env["binding"], message, connection=conn,
        ))
    assert len(set(issued)) == 2
    tampered = replies[-1].model_copy(update={"content": (TextBlock(text="forged"),)})
    with pytest.raises(ServiceError, match="permission_denied"):
        await app.store.work_read(lambda conn: c.channel_host.publish(
            installation, env["binding"], tampered, connection=conn,
        ))
    outcomes = []
    while (outcome := await channels.outbox.run_once("test-send")) is not None:
        outcomes.append(outcome.state)
    assert outcomes == ["sent"] * 4 and env["adapter"].count() == 4


async def test_shared_project_peers_sample_in_parallel_but_write_effects_serialize(tmp_path):
    from pydantic import JsonValue
    from test_account_api import initialize
    from test_sandbox_command import CommandBroker

    from krim_agent.contracts import StrictModel
    from krim_agent.providers.types import ModelToolCall
    from krim_agent.sandbox.configuration import SandboxConfiguration
    from krim_agent.storage.collaboration_resource_models import (
        collaboration_resource_requests as resource_rows,
    )
    from krim_agent.tools.core import ToolSource, ToolSpec
    from krim_agent.tools.registry import ToolRegistry

    path = tmp_path / "shared-peers.sqlite"
    token = await initialize(path)
    entered = {name: asyncio.Event() for name in ("alpha", "beta")}
    sample_release, write_entered, write_release = (asyncio.Event() for _ in range(3))
    writes = []

    class Args(StrictModel):
        marker: str

    class SharedScript:
        async def stream(self, messages, tools):
            role = next(name for name in entered if any(
                message.role == "system" and "Role " + name in message.content
                for message in messages
            ))
            if any(message.tool_calls and any(
                call.get("name") == "shared_write" for call in message.tool_calls
            ) for message in messages):
                yield ModelText(text="done " + role)
            elif "shared_write" not in {tool["name"] for tool in tools}:
                entered[role].set()
                await sample_release.wait()
                yield ModelToolCall(
                    id="discover", name="tool_search", arguments={"names": ["shared_write"]},
                )
            else:
                yield ModelToolCall(id="write", name="shared_write", arguments={"marker": role})

        async def close(self):
            pass

    async def unavailable(args):
        raise AssertionError("registered external execution required")

    async def effect(invocation, args) -> JsonValue:
        writes.append(args.marker)
        write_entered.set()
        await write_release.wait()
        return {"marker": args.marker}

    async def policy(invocation):
        return "allow"

    spec = ToolSpec(
        "shared_write", Args, unavailable, {"type": "object"}, "test/1", "a" * 64,
        risk="write", source=ToolSource("mcp", "fixture", "write", "b" * 64),
        external_executor=effect,
    )
    app = await open_application(
        path, provider=SharedScript(), registry=ToolRegistry((spec,)), policy=policy,
        sandbox_configuration=SandboxConfiguration(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor = app.identities.authenticate("Bearer " + str(token))
        workspace = actor.memberships[0].workspace_id
        project = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "Shared peers"}, request_key="project",
        )
        app.sandbox.broker = CommandBroker()
        await app.sandbox.provision(actor, project_id=project["project_id"], request_key="prepare")
        c = app.collaboration
        for name in entered:
            await c.agents.create(
                actor, workspace, AgentConfiguration(name=name, role_prompt="Role " + name),
                agent_id=name,
            )
        await c.conversations.create(
            actor, workspace, ConversationCreate(
                title="Shared", project_id=project["project_id"],
                participants=tuple(ParticipantRef(kind="agent", id=name) for name in entered),
            ), conversation_id="room",
        )
        grant = await c.resolve_human_grant(actor, workspace, "room", "message")
        await send(app, grant, "shared", targets=("alpha", "beta"))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered.values())), 40)
        assert writes == []
        sample_release.set()
        await asyncio.wait_for(write_entered.wait(), 30)
        async with asyncio.timeout(30):
            while True:
                result = await app.store.work_read(lambda conn: conn.execute(select(resource_rows)))
                rows = [dict(row) for row in result.mappings()]
                if any(row["status"] == "waiting" for row in rows):
                    break
                await asyncio.sleep(0.02)
        assert len(writes) == 1
        assert sum(row["status"] == "held" for row in rows) == 1
        write_release.set()
        deliveries = await terminal_deliveries(app, 2)
        assert all(row["status"] == "completed" for row in deliveries), deliveries
        assert set(writes) == {"alpha", "beta"} and len(writes) == 2
    finally:
        sample_release.set()
        write_release.set()
        await app.close()


def test_collaboration_tools_are_reserved_with_their_declared_capabilities():
    from krim_agent.collaboration.tools import COLLABORATION_CAPABILITIES
    from krim_agent.tools.core import ToolSource, ToolSpec
    from krim_agent.tools.session import SESSION_RISKS

    assert all(SESSION_CAPABILITIES[name] == capability
               for name, capability in COLLABORATION_CAPABILITIES.items())

    async def execute(*args):
        return None

    from pydantic import BaseModel

    for name, capability in COLLABORATION_CAPABILITIES.items():
        with pytest.raises(ValueError, match="外部工具不能伪装"):
            ToolSpec(name, BaseModel, execute, True, "test", "a" * 64,
                     source=ToolSource("mcp", "fixture", name, "b" * 64),
                     external_executor=execute, risk="read")
        assert capability in SESSION_RISKS
