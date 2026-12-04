"""S6 channel composition: echo, rate limits, restart recovery on the real app.

Existing unit suites prove queue mechanics against a stub host; these tests
prove the same durable behaviors through the assembled Application with the
fake transport, including restart boundaries driven by real channel workers.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy import func, select
from test_collaboration_channel_integration import (
    env as env,
)
from test_collaboration_channel_integration import (
    event as event,
)
from test_collaboration_channel_integration import (
    provision_external as provision_external,
)
from test_collaboration_channel_integration import (
    public as public,
)
from test_collaboration_channel_integration import (
    rows as rows,
)

from krim_agent.channels.adapters.fake import FakeChannelAdapter
from krim_agent.channels.contracts import EndpointCreate, InstallationCreate
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    ChannelEndpoint,
)
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import ParticipantRef
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.security import LOCAL
from krim_agent.storage.channel_models import channel_inbox, channel_outbox
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages

FEATURES = {name: "supported" for name in (
    "group", "send", "proactive_send", "query_send", "idempotent_send",
    "receive_unmentioned", "receive_bot_mentions",
)}


async def channel_app(path, remote, *, live_workers=False, retry_after=0.3):
    app = await open_application(
        path,
        collaboration_configuration=CollaborationConfiguration(enabled=True, channels_enabled=True),
    )
    c = app.collaboration
    assert c.channel_runtime is not None and c.execution is not None
    if not live_workers:
        # Composition already started the worker pair; make processing manual.
        await c.channel_runtime.close()
    if c.execution._worker is not None:
        c.execution._worker.cancel()
        await asyncio.gather(c.execution._worker, return_exceptions=True)
        c.execution._worker = None
    adapter = FakeChannelAdapter(remote, retry_after=retry_after)
    app.channels.outbox.adapters = {"fake": adapter}
    return app, adapter


async def seed_room(app):
    await app.collaboration.agents.create(
        LOCAL, "local", AgentConfiguration(name="Peer", role_prompt="Inspect."), agent_id="peer",
    )
    await app.collaboration.conversations.create(
        LOCAL, "local", ConversationCreate(
            title="Group", participants=(ParticipantRef(kind="agent", id="peer"),),
        ), conversation_id="room",
    )
    await app.channels.installations.create(
        LOCAL, InstallationCreate(
            request_key="install", id="platform", workspace_id="local", provider="fake",
            tenant_id="tenant", account_id="bot",
            capabilities=ChannelCapabilities(
                installation_id="platform", revision=1, features=FEATURES,
            ),
        ),
    )
    return await app.channels.installations.bind(
        LOCAL, EndpointCreate(
            request_key="bind", id="binding",
            endpoint=ChannelEndpoint(installation_id="platform", room_id="native", kind="group"),
            conversation_id="room", visibility_revision=2, confirm_external_publication=True,
        ),
    )


async def scalar(app, column):
    return await app.store.work_read(lambda conn: conn.scalar(select(column)))


async def entries(env, table):
    async def read(conn):
        result = await conn.execute(select(table))
        return [dict(row) for row in result.mappings()]

    return await env["app"].store.work_read(read)


async def wait_for_row(app, table, *, limit=15):
    async with asyncio.timeout(limit):
        while True:
            count = await app.store.work_read(
                lambda conn: conn.scalar(select(func.count()).select_from(table)),
            )
            if count >= 1:
                return
            await asyncio.sleep(0.05)


async def test_echo_before_settlement_is_self_echo_without_reentry(env):
    channels, adapter = env["channels"], env["adapter"]
    echoes = []

    async def echo_inbox(receipt):
        echoes.append(receipt.external_message_id)
        return await channels.inbox.receive_verified(receipt)

    adapter.on_echo = echo_inbox
    accepted = await public(env)
    state = await channels.outbox.run_once("worker")
    assert state.state == "sent" and adapter.count() == 1
    # The fake echoes inside send(), before the receipt settles here.
    assert len(echoes) == 1 and echoes[0] == state.external_message_ids[0]
    receipts = await entries(env, channel_inbox)
    assert len(receipts) == 1 and receipts[0]["code"] == "self_echo"
    assert receipts[0]["status"] == "ignored"
    assert await channels.inbox.run_once("worker") is None
    assert await rows(env, collab_messages) == 1
    assert accepted.message.id == (await entries(env, channel_outbox))[0]["message_id"]


async def test_rate_limit_retry_wait_resumes_through_real_worker_after_reopen(tmp_path: Path):
    database, remote = tmp_path / "rate.sqlite", tmp_path / "remote.sqlite"
    app, adapter = await channel_app(database, remote, live_workers=True)
    await seed_room(app)
    adapter.queue("rate_limit")
    await public({"app": app, "c": app.collaboration})
    await asyncio.wait_for(adapter.entered.wait(), 5)
    async with asyncio.timeout(15):
        while True:
            if await scalar(app, channel_outbox.c.status) == "retry_wait":
                break
            await asyncio.sleep(0.05)
    assert adapter.count() == 0  # rate limit happened before any remote effect
    await app.close()

    reopened, second = await channel_app(database, remote, live_workers=True)
    try:
        async with asyncio.timeout(15):
            while True:
                if await scalar(reopened, channel_outbox.c.status) == "sent":
                    break
                await asyncio.sleep(0.05)
        assert second.count() == 1
        keys = [call.idempotency_key for call in (adapter.calls + second.calls)]
        assert len(keys) == 2 and keys[0] == keys[1]
        assert second.calls[0].attempt_number == 2
        assert await rows({"app": reopened}, collab_messages) == 1
    finally:
        await reopened.close()


async def test_pending_inbound_event_survives_restart_and_accepts_once(env):
    app = env["app"]
    await provision_external(env)
    database = app.settings.database
    await env["channels"].inbox.receive_verified(event("pending", mentioned=True))
    await app.close()

    remote = Path(database).parent / "remote.sqlite"
    reopened, _ = await channel_app(database, remote, live_workers=True)
    try:
        await wait_for_row(reopened, collab_messages)
        await wait_for_row(reopened, collab_deliveries)
        assert await rows({"app": reopened}, collab_messages) == 1
        assert await rows({"app": reopened}, collab_deliveries) == 1
        duplicate = await reopened.channels.inbox.receive_verified(event("pending", mentioned=True))
        assert duplicate.replayed
        await asyncio.sleep(1.2)  # more than two worker polls
        assert await rows({"app": reopened}, collab_messages) == 1
        assert await rows({"app": reopened}, collab_deliveries) == 1
    finally:
        await reopened.close()


async def test_pre_io_timeout_stays_unknown_and_reconcile_finds_nothing(env):
    app, channels, adapter = env["app"], env["channels"], env["adapter"]
    adapter.queue("timeout_before")
    await public(env)
    result = await channels.outbox.run_once("worker")
    assert result.state == "unknown" and adapter.count() == 0
    database = app.settings.database
    await app.close()

    reopened, second = await channel_app(database, Path(database).parent / "remote.sqlite")
    try:
        assert (await reopened.channels.outbox.view(result.id)).state == "unknown"
        assert await reopened.channels.outbox.run_once("worker-2") is None
        resolved = await reopened.channels.outbox.reconcile(result.id, "lookup")
        assert resolved.state == "unknown" and second.lookups and second.calls == []
        assert second.count() == 0
        assert await scalar(reopened, channel_outbox.c.status) == "unknown"
    finally:
        await reopened.close()


async def test_out_of_order_inbound_events_accept_independently(env):
    await provision_external(env)
    channels = env["channels"]
    first = await channels.inbox.receive_verified(event("later", mentioned=True))
    second = await channels.inbox.receive_verified(event("earlier"))
    assert first.id != second.id and not second.replayed
    assert (await channels.inbox.run_once("worker")).status == "accepted"
    assert (await channels.inbox.run_once("worker")).status == "accepted"
    assert await rows(env, collab_messages) == 2
    assert await rows(env, collab_deliveries) == 1
    alias = await channels.inbox.receive_verified(event("later", mentioned=True))
    assert alias.replayed and alias.id == first.id
    assert await channels.inbox.run_once("worker") is None
