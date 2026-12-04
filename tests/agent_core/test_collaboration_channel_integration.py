"""S1/S4 and host authority exercised together using real application storage."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from krim_agent.api.server import create_app
from krim_agent.channels.adapters.fake import FakeChannelAdapter
from krim_agent.channels.contracts import EndpointCreate, InstallationCreate
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    ChannelEndpoint,
    VerifiedChannelEvent,
)
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    GrantContext,
    MessageOrigin,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    TextBlock,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.security import LOCAL
from krim_agent.storage.channel_models import (
    channel_endpoint_bindings,
    channel_inbox,
    channel_outbox,
)
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages
from tests.support.fake_provider import FakeProvider

EXTERNAL = ParticipantRef(kind="external", id="person", installation_id="platform")


def event(key="one", *, mentioned=False):
    return VerifiedChannelEvent(
        installation_id="platform", event_id="event-" + key, kind="message",
        endpoint=ChannelEndpoint(installation_id="platform", room_id="native", kind="group"),
        author_id="person", author_kind="human", external_message_id="external-" + key,
        content=(TextBlock(text="Please inspect"),),
        audience=AudienceRequest(kind="agents", agent_ids=("peer",))
        if mentioned else AudienceRequest(),
    )


@pytest.fixture
async def env(tmp_path: Path):
    app = await open_application(
        tmp_path / "app.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True, channels_enabled=True),
    )
    c, channels = app.collaboration, app.channels
    assert c is not None and channels is not None and c.channel_runtime is not None
    # Keep this fixture deterministic while retaining the real services and host.
    await c.channel_runtime.close()
    assert c.execution is not None
    if c.execution._worker is not None:
        c.execution._worker.cancel()
        await asyncio.gather(c.execution._worker, return_exceptions=True)
        c.execution._worker = None
    adapter = FakeChannelAdapter(tmp_path / "remote.sqlite")
    channels.outbox.adapters = {"fake": adapter}
    await c.agents.create(
        LOCAL, "local", AgentConfiguration(name="Peer", role_prompt="Inspect."), agent_id="peer",
    )
    await c.conversations.create(
        LOCAL, "local", ConversationCreate(
            title="Group", participants=(EXTERNAL, ParticipantRef(kind="agent", id="peer")),
        ), conversation_id="room",
    )
    await channels.installations.create(
        LOCAL, InstallationCreate(
            request_key="install", id="platform", workspace_id="local", provider="fake",
            tenant_id="tenant", account_id="bot",
            capabilities=ChannelCapabilities(
                installation_id="platform", revision=1,
                features={name: "supported" for name in (
                    "group", "send", "proactive_send", "query_send", "idempotent_send",
                    "receive_unmentioned", "receive_bot_mentions",
                )},
            ),
        ),
    )
    bind = EndpointCreate(
        request_key="bind", id="binding", endpoint=event().endpoint, conversation_id="room",
        visibility_revision=2, confirm_external_publication=True,
    )
    binding = await channels.installations.bind(LOCAL, bind)
    challenge = await channels.identities.challenge(LOCAL, "platform", "person")
    await channels.identities.confirm_verified(event("identity"), challenge.token)
    value = dict(app=app, c=c, channels=channels, adapter=adapter, bind=bind, binding=binding)
    try:
        yield value
    finally:
        await app.close()


async def provision_external(env):
    c = env["c"]
    grant = GrantContext(
        grant_id="external-" + fingerprint({
            "binding": "binding", "speaker": EXTERNAL.model_dump(mode="json"),
        })[:52],
        revision=1, workspace_id="local", owner_id="local",
        principal=PrincipalRef(principal_id="local", generation=1), requester=EXTERNAL,
        output_audience=OutputAudience(
            conversation_id="room", visibility_revision=2, endpoint_binding_ids=("binding",),
        ), tools=(), may_delegate=False,
    )

    async def write(conn):
        await c.repository.put_grant_in_transaction(conn, grant)

    await env["app"].store.work_write(write, lambda: asyncio.sleep(0))
    return grant


async def rows(env, table):
    return await env["app"].store.work_read(
        lambda conn: conn.scalar(select(func.count()).select_from(table)),
    )


async def public(env, key="public"):
    c = env["c"]
    grant = await c.resolve_human_grant(LOCAL, "local", "room", "message")
    assert grant.output_audience.endpoint_binding_ids == ("binding",)
    return await c.messages.accept(
        MessageRequest(
            request_key=key, conversation_id="room", content=(TextBlock(text="Result"),),
        ),
        sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


async def test_agent_publication_ignores_human_grants_with_matching_readers(env):
    from types import SimpleNamespace

    c, channels, app = env["c"], env["channels"], env["app"]
    accepted = await public(env)
    source = await c.resolve_human_grant(LOCAL, "local", "room", "message")
    speaker = ParticipantRef(kind="agent", id="peer")
    grant = source.model_copy(update={"grant_id": "agent-publication", "requester": speaker})

    async def provision(conn):
        await c.repository.put_grant_in_transaction(conn, grant)
        return True

    await app.store.work_write(provision, lambda: asyncio.sleep(0, result=None))
    message = accepted.message.model_copy(update={
        "sender": speaker, "origin": MessageOrigin(source="agent", source_run_id="peer-run"),
    })
    checked = []

    async def lookup(connection, candidate):
        assert candidate == message
        checked.append(grant.grant_id)
        return grant

    async def close():
        pass

    original = c.execution
    await original.close()
    c.execution = SimpleNamespace(publication_grant_in_transaction=lookup, close=close)
    installation = await channels.installations.get(LOCAL, "platform")
    await app.store.work_read(lambda conn: c.channel_host.publish(
        installation, env["binding"], message, connection=conn,
    ))
    assert checked == [grant.grant_id]


async def test_bind_replay_rotates_only_once_and_requires_publication_consent(env):
    c, channels = env["c"], env["channels"]
    replayed = await channels.installations.bind(LOCAL, env["bind"])
    assert replayed == env["binding"]
    assert (await c.conversations.get(LOCAL, "local", "room")).visibility_revision == 2
    denied = env["bind"].model_copy(update={
        "request_key": "no-consent", "id": "other", "confirm_external_publication": False,
    })
    with pytest.raises(ServiceError, match="permission_denied"):
        await channels.installations.bind(LOCAL, denied)
    assert await rows(env, channel_endpoint_bindings) == 1


async def test_real_inbox_needs_explicit_grant_and_rejects_forged_channel_origin(env):
    channels, c = env["channels"], env["c"]
    await channels.inbox.receive_verified(event("unprovisioned"))
    denied = await channels.inbox.run_once("worker")
    assert denied.status == "failed" and denied.code == "permission_denied"
    assert await rows(env, collab_messages) == 0
    grant = await provision_external(env)
    with pytest.raises(ServiceError, match="permission_denied"):
        await c.messages.accept(
            MessageRequest(request_key="forged", conversation_id="room", content=event().content),
            sender=EXTERNAL, origin=MessageOrigin(
                source="channel", installation_id="platform", external_event_id="forged",
            ), grant=grant,
        )
    assert await rows(env, collab_messages) == 0


async def test_background_duplicate_and_mentions_use_real_message_and_delivery_tables(env):
    await provision_external(env)
    inbox = env["channels"].inbox
    received = await inbox.receive_verified(event("background"))
    accepted = await inbox.run_once("worker")
    assert accepted.status == "accepted"
    duplicate = await inbox.receive_verified(event("background"))
    assert duplicate.id == received.id and duplicate.replayed
    assert await inbox.run_once("worker") is None
    assert await rows(env, collab_messages) == 1
    assert await rows(env, collab_deliveries) == 0
    assert await rows(env, channel_outbox) == 0  # Native input is not echoed.
    await inbox.receive_verified(event("mention", mentioned=True))
    assert (await inbox.run_once("worker")).status == "accepted"
    assert await rows(env, collab_messages) == 2
    assert await rows(env, collab_deliveries) == 1


async def test_identity_revoked_after_claim_cannot_accept_or_wake_peer(env):
    await provision_external(env)
    channels = env["channels"]
    await channels.inbox.receive_verified(event(mentioned=True))
    claim = await channels.inbox.claim("worker")
    await channels.identities.revoke(LOCAL, "platform", "person")
    result = await channels.inbox.process(claim)
    assert result.status == "failed" and result.code == "permission_denied"
    assert await rows(env, collab_messages) == await rows(env, collab_deliveries) == 0


async def test_real_public_message_and_outbox_commit_or_rollback_together(env, monkeypatch):
    c = env["c"]
    original = env["channels"].outbox.enqueue_in_transaction

    async def fail_after_enqueue(conn, message):
        await original(conn, message)
        raise ServiceError("permission_denied", 403)

    monkeypatch.setattr(env["channels"].outbox, "enqueue_in_transaction", fail_after_enqueue)
    with pytest.raises(ServiceError, match="permission_denied"):
        await public(env)
    assert await rows(env, collab_messages) == await rows(env, channel_outbox) == 0
    monkeypatch.setattr(env["channels"].outbox, "enqueue_in_transaction", original)
    accepted = await public(env)
    replay = await public(env)
    assert replay.replayed and replay.message.id == accepted.message.id
    assert await rows(env, collab_messages) == await rows(env, channel_outbox) == 1
    assert (await env["channels"].outbox.run_once("worker")).state == "sent"
    assert env["adapter"].count() == 1
    assert c.messages.origin_admission is env["channels"].inbox


async def test_unbind_rotates_current_visibility_and_fences_pending_transport(env):
    await provision_external(env)
    await public(env)
    channels, c = env["channels"], env["c"]
    await channels.inbox.receive_verified(event("pending"))
    claim = await channels.inbox.claim("worker")
    # A member change can already make the endpoint's stored revision stale.
    conv = await c.conversations.get(LOCAL, "local", "room")
    await c.conversations.set_member(
        LOCAL, "local", "room", ParticipantRef(kind="human", id="new-reader"),
        expected_revision=conv.revision,
    )
    await channels.installations.unbind(LOCAL, "binding", expected_revision=1)
    assert (await c.conversations.get(LOCAL, "local", "room")).visibility_revision == 4
    statuses = await env["app"].store.work_read(lambda conn: conn.scalar(
        select(channel_outbox.c.status),
    ))
    assert statuses == "cancelled"
    inbox_status = await env["app"].store.work_read(lambda conn: conn.scalar(
        select(channel_inbox.c.status),
    ))
    assert inbox_status == "failed"
    with pytest.raises(ServiceError, match="revision_conflict"):
        await channels.inbox.process(claim)
    with pytest.raises(ServiceError, match="not_found"):
        await channels.installations.unbind(LOCAL, "binding", expected_revision=1)
    assert (await c.conversations.get(LOCAL, "local", "room")).visibility_revision == 4


async def test_unknown_send_survives_reopen_and_only_reconciles(env):
    await public(env)
    channels, adapter = env["channels"], env["adapter"]
    adapter.queue("lost_receipt")
    result = await channels.outbox.run_once("worker")
    assert result.state == "unknown" and adapter.count() == 1
    database = env["app"].settings.database
    await env["app"].close()
    async with await open_application(
        database, provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True, channels_enabled=True),
    ) as reopened:
        await reopened.collaboration.channel_runtime.close()
        reopened.channels.outbox.adapters = {"fake": adapter}
        assert (await reopened.channels.outbox.view(result.id)).state == "unknown"
        assert await reopened.channels.outbox.run_once("worker-2") is None
        assert (await reopened.channels.outbox.reconcile(result.id, "lookup")).state == "sent"
        assert len(adapter.calls) == 1 and adapter.count() == 1


async def test_shutdown_settles_started_send_as_unknown_before_closing_store(env):
    from krim_agent.collaboration.channel_runtime import ChannelRuntime
    from krim_agent.storage.sqlite import SQLiteStore

    await public(env)
    app, c, adapter = env["app"], env["c"], env["adapter"]
    database = app.settings.database
    adapter.release = asyncio.Event()
    c.channel_runtime = ChannelRuntime(env["channels"])
    await c.channel_runtime.start()
    await asyncio.wait_for(adapter.entered.wait(), 2)
    await app.close()
    assert all(task.done() for task in c.channel_runtime.tasks)
    store = await SQLiteStore.open(database)
    try:
        state = await store.work_read(lambda conn: conn.scalar(select(channel_outbox.c.status)))
        assert state == "unknown" and adapter.count() == 0
    finally:
        await store.close()


async def test_channels_and_legacy_subagents_share_application_without_replacing_lifecycle(
    tmp_path: Path,
):
    from krim_agent.subagents.configuration import SubagentsConfiguration

    async with await open_application(
        tmp_path / "both.sqlite", provider=FakeProvider(),
        subagent_configuration=SubagentsConfiguration(enabled=True),
        collaboration_configuration=CollaborationConfiguration(enabled=True, channels_enabled=True),
    ) as app:
        from krim_agent.runtime.lifecycle import LifecycleChain

        assert app.subagents is not None
        assert isinstance(app.service.lifecycle, LifecycleChain)
        assert app.subagents in app.service.lifecycle.observers
        assert app.collaboration_resources in app.service.lifecycle.observers
        schemas = app.service.bindings["target-http"].loop.executor.registry.schemas()
        names = {item["name"] for item in schemas}
        assert {"spawn_agent", "send_message", "list_agents"} <= names
        assert app.collaboration.channel_runtime is not None and app.channels is not None
        assert len(app.collaboration.channel_runtime.tasks) == 2


async def test_application_starts_one_worker_pair_and_closes_before_store(tmp_path: Path):
    app = await open_application(
        tmp_path / "workers.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True, channels_enabled=True),
    )
    runtime = app.collaboration.channel_runtime
    tasks = runtime.tasks
    assert len(tasks) == 2
    await app.collaboration.start()
    assert runtime.tasks == tasks
    await app.close()
    assert runtime.closed and all(task.done() for task in tasks) and app.store.closed
    await app.close()


async def test_mounted_http_routes_resolve_live_host_grants_and_explicit_audience(env):
    app = env["app"]
    web = create_app(application=app)
    async with web.router.lifespan_context(web):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
        ) as client:
            base = "/v2/workspaces/local/collaboration/conversations/room/messages"
            content = {"request_key": "http-message", "content": [{"kind": "text", "text": "Hi"}]}
            background = await client.post(base, json=content)
            assert background.status_code == 200, background.text
            result = background.json()
            assert result["deliveries"] == []
            assert result["message"]["output_audience"]["endpoint_binding_ids"] == ["binding"]
            repeated = await client.post(base, json=content)
            assert repeated.status_code == 200 and repeated.json()["replayed"]
            directed = await client.post(base, json={
                **content, "request_key": "http-directed",
                "audience": {"kind": "agents", "agent_ids": ["peer"]},
            })
            assert directed.status_code == 200 and len(directed.json()["deliveries"]) == 1
            assert "grant" not in directed.json()["deliveries"][0]
            assert (await client.get(
                "/v3/channels/installations?workspace_id=local",
            )).status_code == 200
            spoofed = await client.post(base, json={
                **content, "request_key": "spoofed", "sender": {"kind": "agent", "id": "peer"},
            })
            assert spoofed.status_code == 422
    assert await rows(env, collab_messages) == await rows(env, channel_outbox) == 2


async def test_management_routes_are_mounted_and_disabled_features_return_404(tmp_path: Path):
    async with await open_application(tmp_path / "disabled.sqlite", provider=FakeProvider()) as app:
        web = create_app(application=app)
        async with web.router.lifespan_context(web):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1",
            ) as client:
                response = await client.get("/v3/channels/installations?workspace_id=local")
                assert response.status_code == 404, response.text
                assert (await client.get(
                    "/v2/workspaces/local/collaboration/conversations",
                )).status_code == 404
