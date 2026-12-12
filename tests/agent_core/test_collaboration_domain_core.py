"""Real SQLite domain tests; no fake dispatcher or model calls."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Column, String, Table, func, insert, select

from krim_agent.api.collaboration import CollaborationDomain, mount_collaboration
from krim_agent.collaboration.agents import AgentConfiguration, AgentService
from krim_agent.collaboration.contracts import (
    AgentRef,
    AudienceRequest,
    GrantContext,
    MentionBlock,
    MessageOrigin,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    QuoteBlock,
    TextBlock,
    TurnLaunch,
)
from krim_agent.collaboration.conversations import ConversationCreate, ConversationService
from krim_agent.collaboration.deliveries import DeliveryService
from krim_agent.collaboration.messages import MessageEdit, MessageService
from krim_agent.collaboration.repository import CollaborationRepository
from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL, Membership, PrincipalContext
from krim_agent.storage.collaboration_models import (
    COLLABORATION_TABLE_NAMES,
    collab_conversations,
    collab_deliveries,
    collab_events,
    collab_message_revisions,
    collab_messages,
    migrate_collaboration,
)
from krim_agent.storage.models import metadata
from krim_agent.storage.sqlite import SQLiteStore

HUMAN = ParticipantRef(kind="human", id="local")
A = ParticipantRef(kind="agent", id="agent-a")
B = ParticipantRef(kind="agent", id="agent-b")
ORIGIN = MessageOrigin(source="krim")


class Authorizer:
    """Account fake, real persisted collaboration checks; catches lock reentry."""

    def __init__(self, repository: CollaborationRepository) -> None:
        self.repository = repository
        self.generation = 1
        self.blocked: set[str] = set()

    async def recheck(self, grant, *, connection=None):
        assert connection is not None
        if grant.principal.generation != self.generation:
            raise ServiceError("permission_denied", 403)
        await self.repository.check_grant_in_transaction(connection, grant)

    async def target(self, grant, agent, *, operation, connection=None):
        await self.recheck(grant, connection=connection)
        if agent.agent_id in self.blocked:
            raise ServiceError("permission_denied", 403)
        await self.repository.check_target_in_transaction(
            connection, grant, agent, operation=operation
        )

    async def publication(self, grant, audience, *, connection=None):
        await self.recheck(grant, connection=connection)
        await self.repository.check_publication_in_transaction(connection, grant, audience)


class RecordingOriginAdmission:
    """Controlled verified ingress boundary; real S4 claim checks belong to S4."""

    def __init__(self, store):
        self.store = store
        self.calls = []

    async def validate_admission_in_transaction(self, conn, request, *, sender, origin, grant):
        assert self.store.lock.locked()
        assert origin.source == "channel"
        assert sender == grant.requester
        assert request.conversation_id == grant.output_audience.conversation_id
        # A live query proves the hook borrows the active database transaction.
        await conn.scalar(select(func.count()).select_from(collab_messages))
        self.calls.append((request.request_key, sender, origin, grant))


class TestOnlyAgentAdmission:
    """Explicit fixture mapping only; never a production producer authorizer."""

    __test__ = False

    def __init__(self, store):
        self.store = store
        self.calls = []
        self.producers = {
            "producing-run": (A, "group"),
            "dm-run": (A, "dm"),
            "peer-run": (A, "group"),
        }

    async def __call__(self, conn, request, *, sender, origin, grant):
        assert self.store.lock.locked() and conn.in_transaction()
        if (
            origin.source != "agent"
            or sender.kind != "agent"
            or self.producers.get(origin.source_run_id) != (sender, request.conversation_id)
            or grant.output_audience.conversation_id != request.conversation_id
        ):
            raise ServiceError("permission_denied", 403)
        await conn.scalar(select(func.count()).select_from(collab_messages))
        self.calls.append((request.request_key, sender, origin, grant))


class Domain:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self.repo = CollaborationRepository(store)
        self.auth = Authorizer(self.repo)
        self.agents = AgentService(store)
        self.conversations = ConversationService(store)
        self.origin_admission = RecordingOriginAdmission(store)
        self.agent_origin_admission = TestOnlyAgentAdmission(store)
        self.messages = MessageService(
            store,
            self.auth,
            origin_admission=self.origin_admission,
            agent_origin_admission=self.agent_origin_admission,
        )
        self.deliveries = DeliveryService(store, self.auth)

    async def grant(
        self,
        conversation_id="group",
        requester=HUMAN,
        *,
        identity=None,
        revision=1,
        allowed=None,
        endpoints=(),
    ):
        conv = await self.store.work_read(
            lambda conn: self.repo.conversation_in_transaction(conn, conversation_id),
        )
        grant = GrantContext(
            grant_id=identity
            or (
                f"grant-{conversation_id}-{requester.kind}-"
                f"{requester.installation_id or 'local'}-{requester.id}"
            ),
            revision=revision,
            workspace_id="local",
            owner_id="local",
            principal=PrincipalRef(principal_id="local", generation=self.auth.generation),
            requester=requester,
            output_audience=OutputAudience(
                conversation_id=conversation_id,
                visibility_revision=conv["visibility_revision"],
                endpoint_binding_ids=endpoints,
            ),
        )

        async def write(conn):
            await self.repo.put_grant_in_transaction(conn, grant, allowed_agent_ids=allowed)

        await self.store.work_write(write, lambda: self._none())
        return grant

    async def _none(self):
        return None

    async def accept(
        self,
        key,
        *,
        audience=None,
        grant=None,
        content=None,
        sender=HUMAN,
        origin=ORIGIN,
        conversation_id="group",
        **kwargs,
    ):
        return await self.messages.accept(
            MessageRequest(
                request_key=key,
                conversation_id=conversation_id,
                content=content or (TextBlock(text="hello"),),
                audience=audience or AudienceRequest(),
                **kwargs,
            ),
            sender=sender,
            origin=origin,
            grant=grant or await self.grant(conversation_id),
        )

    async def count(self, table):
        return await self.store.work_read(
            lambda conn: conn.scalar(
                select(func.count()).select_from(
                    table,
                )
            )
        )


@pytest.fixture
async def domain(tmp_path: Path):
    store = await SQLiteStore.open(tmp_path / "collaboration.sqlite")
    # Explicit module migration; C0 owns the version number and registration.
    async with store.engine.begin() as conn:
        await migrate_collaboration(conn)
        await migrate_collaboration(conn)
    value = Domain(store)
    for identity in ("agent-a", "agent-b"):
        await value.agents.create(
            LOCAL,
            "local",
            AgentConfiguration(
                name="Same display name",
                role_prompt="Peer role",
                may_delegate=True,
            ),
            agent_id=identity,
        )
    await value.conversations.create(
        LOCAL,
        "local",
        ConversationCreate(
            title="Group",
            participants=(A, B),
        ),
        conversation_id="group",
    )
    try:
        yield value
    finally:
        await store.close()


async def test_explicit_audience_only_and_atomic_replay(domain):
    d = domain
    grant = await d.grant()
    recorded = await d.accept(
        "record",
        grant=grant,
        content=(
            TextBlock(text="@all_agents in code is inert"),
            MentionBlock(target="all_agents"),
        ),
    )
    quoted = await d.accept(
        "quote", grant=grant, content=(QuoteBlock(message_id=recorded.message.id, text="@agent-a"),)
    )
    assert not recorded.deliveries and not quoted.deliveries
    audience = AudienceRequest(kind="agents", agent_ids=(A.id, B.id))
    first = await d.accept("two", grant=grant, audience=audience)
    again = await d.accept("two", grant=grant, audience=audience)
    assert len(first.deliveries) == 2
    assert again.message == first.message and again.replayed
    assert [x.id for x in first.deliveries] == [x.id for x in again.deliveries]
    assert await d.count(collab_messages) == 3
    assert await d.count(collab_deliveries) == 2
    with pytest.raises(ServiceError, match="key_conflict"):
        await d.accept("two", grant=grant, audience=audience, content=(TextBlock(text="changed"),))
    assert await d.count(collab_messages) == 3


async def test_all_agents_freezes_members_and_excludes_sender(domain):
    d = domain
    grant = await d.grant(requester=A)
    message = await d.accept(
        "all",
        grant=grant,
        sender=A,
        origin=MessageOrigin(source="agent", source_run_id="producing-run"),
        audience=AudienceRequest(kind="all_agents"),
    )
    assert message.message.audience.agent_ids == (B.id,)
    assert message.deliveries[0].target == AgentRef(agent_id=B.id, version=1)
    await d.agents.configure(
        LOCAL,
        "local",
        B.id,
        AgentConfiguration(name="Updated", role_prompt="Changed"),
        expected_version=1,
    )
    assert message.deliveries[0].target.version == 1
    claim = await d.deliveries.claim("worker", now=time.time(), lease_seconds=60)
    assert claim.delivery.target.version == 1


async def test_partial_rejection_persisted_and_replayed(domain):
    d = domain
    grant = await d.grant(allowed=(A.id,))
    message = await d.accept(
        "limited",
        grant=grant,
        audience=AudienceRequest(
            kind="agents",
            agent_ids=(A.id, B.id, "missing"),
        ),
    )
    assert message.message.audience.agent_ids == (A.id,)
    assert {r.agent_id for r in message.message.audience.rejected} == {B.id, "missing"}
    assert len(message.deliveries) == 1
    assert (
        await d.accept(
            "limited",
            grant=grant,
            audience=AudienceRequest(
                kind="agents",
                agent_ids=(A.id, B.id, "missing"),
            ),
        )
    ).message.audience == message.message.audience


async def test_direct_has_one_response_target_and_agent_reply_no_wake(domain):
    d = domain
    await d.conversations.create(
        LOCAL,
        "local",
        ConversationCreate(
            kind="direct",
            title="DM",
            participants=(A,),
        ),
        conversation_id="dm",
    )
    grant = await d.grant("dm")
    sent = await d.accept("dm-in", grant=grant, conversation_id="dm")
    assert sent.message.audience.kind == "direct"
    assert sent.message.audience.agent_ids == (A.id,)
    ag = await d.grant("dm", requester=A)
    reply = await d.accept(
        "reply",
        grant=ag,
        conversation_id="dm",
        sender=A,
        origin=MessageOrigin(source="agent", source_run_id="dm-run"),
    )
    assert reply.deliveries == ()
    with pytest.raises(ServiceError, match="invalid_input"):
        await d.accept(
            "bad-target",
            grant=grant,
            conversation_id="dm",
            audience=AudienceRequest(kind="agents", agent_ids=(B.id,)),
        )
    assert len(await d.conversations.list(LOCAL, "local")) == 2


async def test_membership_change_revokes_grants_and_pending_delivery(domain):
    d = domain
    old_grant = await d.grant()
    await d.accept("before", grant=old_grant, audience=AudienceRequest(kind="all_agents"))
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", B, expected_revision=conv.revision, status="left"
    )
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.messages.messages(old_grant, conversation_id="group", after_seq=0, through_seq=99)
    assert await d.deliveries.claim("worker", now=time.time(), lease_seconds=60) is None
    grant = await d.grant(revision=2)
    statuses = await d.deliveries.list(grant, conversation_id="group")
    # Existing members and owner retain prior delivery visibility after membership changes (C-B4).
    assert len(statuses) == 2
    assert all(status["status"] == "cancelled" for status in statuses)
    rows = await d.store.work_read(lambda conn: conn.execute(select(collab_deliveries.c.status)))
    assert all(status == "cancelled" for status in rows.scalars())
    after = await d.accept("after", grant=grant, audience=AudienceRequest(kind="all_agents"))
    assert after.message.audience.agent_ids == (A.id,)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.grant(requester=B)


async def test_new_member_cannot_read_older_messages_or_events(domain):
    d = domain
    await d.accept("old")
    guest = PrincipalContext("guest", 1, (Membership(workspace_id="local"),))
    participant = ParticipantRef(kind="human", id="guest")
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", participant, expected_revision=conv.revision,
        share_history=False,
    )
    guest_grant = await d.grant(requester=participant)
    assert (
        await d.messages.messages(guest_grant, conversation_id="group", after_seq=0, through_seq=99)
        == ()
    )
    events = await d.messages.events(guest_grant, conversation_id="group", after_seq=0)
    assert all(event.kind != "message.accepted" for event in events)
    assert (await d.conversations.get(guest, "local", "group")).id == "group"
    # Existing owner still retains access to prior history (C-B4 / A2).
    owner_grant = await d.grant(revision=2)
    assert len(await d.messages.messages(
        owner_grant, conversation_id="group", after_seq=0, through_seq=99,
    )) == 1


async def test_paused_targets_hold_and_resume_without_new_message(domain):
    d = domain
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", A, expected_revision=conv.revision, status="paused"
    )
    grant = await d.grant()
    sent = await d.accept(
        "paused", grant=grant, audience=AudienceRequest(kind="agents", agent_ids=(A.id,))
    )
    assert sent.deliveries[0].status == "held"
    assert await d.deliveries.claim("worker", now=time.time(), lease_seconds=60) is None
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", A, expected_revision=conv.revision, status="active"
    )
    claim = await d.deliveries.claim("worker", now=time.time(), lease_seconds=60)
    assert claim.delivery.id == sent.deliveries[0].id


async def test_stale_epoch_cannot_finish_release_or_bind_and_launch_survives(domain):
    d = domain
    await d.accept("work", audience=AudienceRequest(kind="agents", agent_ids=(A.id,)))
    now = time.time()
    one = await d.deliveries.claim("worker-one", now=now, lease_seconds=10)
    launch = TurnLaunch(
        delivery_id=one.delivery.id,
        agent_thread_id="thread",
        context_segment_id="segment",
        session_id="session",
        turn_id="turn",
    )

    async def bind(conn):
        await seed_turn(conn, launch)
        return await d.deliveries.bind_launch_in_transaction(conn, one, launch)

    await d.store.work_write(bind, lambda: d._none())
    two = await d.deliveries.claim("worker-two", now=now + 11, lease_seconds=60)
    assert two.epoch == one.epoch + 1
    for operation in (d.deliveries.finish(one, "completed"), d.deliveries.release(one)):
        with pytest.raises(ServiceError, match="revision_conflict"):
            await operation

    async def rebind(conn):
        return await d.deliveries.bind_launch_in_transaction(
            conn, two, launch.model_copy(update={"turn_id": "must-not-replace"})
        )

    assert await d.store.work_write(rebind, lambda: d._none()) == launch
    assert await d.deliveries.launch(one.delivery.id) == launch
    await d.deliveries.finish(two, "completed")
    await d.deliveries.finish(two, "completed")
    assert await d.deliveries.claim("another", now=now + 1000, lease_seconds=60) is None


async def test_expired_unreclaimed_worker_rejected(domain):
    d = domain
    await d.accept("expired", audience=AudienceRequest(kind="agents", agent_ids=(A.id,)))
    claim = await d.deliveries.claim("worker", now=time.time() - 100, lease_seconds=1)
    with pytest.raises(ServiceError, match="revision_conflict"):
        await d.deliveries.finish(claim, "completed")


async def test_revoke_and_generation_change_fence_queued_workers(domain):
    d = domain
    grant = await d.grant()
    await d.accept("queued", grant=grant, audience=AudienceRequest(kind="all_agents"))
    d.auth.generation = 2
    assert await d.deliveries.claim("worker", now=time.time(), lease_seconds=60) is None
    assert await d.count(collab_deliveries) == 2


async def test_concurrent_replay_and_sequence_allocation(domain):
    d = domain
    grant = await d.grant()
    results = await asyncio.gather(*(d.accept(f"concurrent-{i}", grant=grant) for i in range(15)))
    assert sorted(r.message.seq for r in results) == list(range(1, 16))
    duplicates = await asyncio.gather(
        *(
            d.accept("same", grant=grant, audience=AudienceRequest(kind="all_agents"))
            for _ in range(10)
        )
    )
    assert len({r.message.id for r in duplicates}) == 1
    assert await d.count(collab_deliveries) == 2
    events = await d.messages.events(grant, conversation_id="group", after_seq=0)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))


async def test_publication_failure_rolls_back_entire_acceptance(domain):
    d = domain
    outbox = Table("test_s1_outbox", metadata, Column("message_id", String, primary_key=True))
    async with d.store.engine.begin() as conn:
        await conn.run_sync(lambda sync: outbox.create(sync))

    class Publication:
        fail = True

        async def enqueue_in_transaction(self, conn, message):
            await conn.execute(insert(outbox).values(message_id=message.id))
            if self.fail:
                raise ServiceError("invalid_input", 422)

    publication = Publication()
    d.messages.publication = publication
    before_events = await d.count(collab_events)
    with pytest.raises(ServiceError, match="invalid_input"):
        await d.accept("atomic", audience=AudienceRequest(kind="all_agents"))
    assert await d.count(collab_messages) == 0
    assert await d.count(collab_deliveries) == 0
    assert await d.count(outbox) == 0
    assert await d.count(collab_events) == before_events
    publication.fail = False
    accepted = await d.accept("atomic", audience=AudienceRequest(kind="all_agents"))
    assert accepted.message.seq == 1 and await d.count(outbox) == 1
    await d.accept("atomic", audience=AudienceRequest(kind="all_agents"))
    assert await d.count(outbox) == 1
    metadata.remove(outbox)


async def test_commit_response_loss_recovers_durable_acceptance(domain, monkeypatch):
    d = domain
    grant = await d.grant()
    original = d.store._write

    async def lost(operation):
        await original(operation)
        raise OSError("lost commit response")

    monkeypatch.setattr(d.store, "_write", lost)
    accepted = await d.accept("lost", grant=grant, audience=AudienceRequest(kind="all_agents"))
    assert accepted.replayed and len(accepted.deliveries) == 2
    assert d.store.healthy
    assert await d.count(collab_messages) == 1


async def test_edit_revision_reply_and_cross_scope_quote(domain):
    d = domain
    grant = await d.grant()
    first = await d.accept("first", grant=grant, audience=AudienceRequest(kind="all_agents"))
    edited = await d.messages.edit(
        first.message.id,
        MessageEdit(
            request_key="edit",
            expected_revision=1,
            content=(TextBlock(text="@agent-a edited but not retriggered"),),
        ),
        sender=HUMAN,
        grant=grant,
    )
    assert edited.revision == 2
    assert await d.count(collab_deliveries) == 2
    reply = await d.accept("reply", grant=grant, reply_to=first.message.id)
    assert reply.message.reply_to == first.message.id
    await d.conversations.create(
        LOCAL,
        "local",
        ConversationCreate(
            title="Private",
            kind="direct",
            participants=(A,),
        ),
        conversation_id="private",
    )
    secret = await d.accept("secret", conversation_id="private")
    with pytest.raises(ServiceError):
        await d.accept("leak", grant=grant, content=(QuoteBlock(message_id=secret.message.id),))


async def test_external_identity_scoped_by_installation(domain):
    d = domain
    p1 = ParticipantRef(kind="external", id="same", installation_id="install-one")
    p2 = ParticipantRef(kind="external", id="same", installation_id="install-two")
    for p in (p1, p2):
        conv = await d.conversations.get(LOCAL, "local", "group")
        await d.conversations.set_member(
            LOCAL, "local", "group", p, expected_revision=conv.revision
        )
    g1, g2 = await d.grant(requester=p1), await d.grant(requester=p2)
    for p, grant in ((p1, g1), (p2, g2)):
        await d.accept(
            "same-key",
            grant=grant,
            sender=p,
            origin=MessageOrigin(
                source="channel", installation_id=p.installation_id, external_event_id="same-event"
            ),
        )
    assert await d.count(collab_messages) == 2


async def test_creator_cannot_control_other_members_agent_or_delivery(domain):
    d = domain
    guest = PrincipalContext("guest", 1, (Membership(workspace_id="local"),))
    with pytest.raises(ServiceError):
        await d.agents.get(guest, "local", A.id)
    p = ParticipantRef(kind="human", id="guest")
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(LOCAL, "local", "group", p, expected_revision=conv.revision)
    sent = await d.accept(
        "guest",
        grant=await d.grant(requester=p),
        sender=p,
        audience=AudienceRequest(kind="agents", agent_ids=(A.id,)),
    )
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.deliveries.cancel(await d.grant(), sent.deliveries[0].id)


async def test_api_uses_host_resolved_grant_and_forbids_authority_in_body(domain):
    d = domain
    grant = await d.grant()
    app = FastAPI()

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal = LOCAL
        return await call_next(request)

    @app.exception_handler(ServiceError)
    async def error(request, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    async def resolve(actor, workspace, conversation, operation):
        return grant

    mount_collaboration(
        app,
        CollaborationDomain(d.agents, d.conversations, d.messages, d.deliveries),
        resolve_grant=resolve,
    )
    prefix = "/v2/workspaces/local/collaboration/conversations/group"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = {
            "request_key": "api",
            "content": [{"kind": "text", "text": "hello"}],
            "audience": {"kind": "all_agents"},
        }
        good = await client.post(prefix + "/messages", json=body)
        assert good.status_code == 200, good.text
        assert len(good.json()["deliveries"]) == 2
        assert "grant" not in good.json()["deliveries"][0]
        for field in ("grant", "sender", "origin"):
            bad = await client.post(prefix + "/messages", json={**body, field: {}})
            assert bad.status_code == 422
        assert (await client.get(prefix + "/messages")).status_code == 200
        assert (await client.get(prefix + "/events")).status_code == 200
        assert (await client.get(prefix + "/deliveries")).status_code == 200


async def test_tables_and_migration_are_append_only(domain):
    d = domain
    async with d.store.engine.begin() as conn:
        tables = set(
            (
                await conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                )
            ).scalars()
        )
    assert COLLABORATION_TABLE_NAMES <= tables
    assert {"sessions", "turns", "subagent_members", "subagent_messages"} <= tables


async def seed_turn(conn, launch):
    from krim_agent.storage.models import sessions, turns

    now = time.time()
    await conn.execute(
        insert(sessions).values(
            id=launch.session_id,
            workspace_id="local",
            owner_id="local",
            create_key=launch.session_id,
            request_hash="0" * 64,
            title="Peer",
            target_key="echo",
            target={},
            context_policy={},
            revision=1,
            status="open",
            dispatch_paused=False,
            created_at=now,
        )
    )
    await conn.execute(
        insert(turns).values(
            id=launch.turn_id,
            session_id=launch.session_id,
            workspace_id="local",
            owner_id="local",
            request_key=launch.turn_id,
            request_hash="0" * 64,
            text="Peer input",
            status="queued",
            ordinal=1,
            accepted_revision=1,
            projection_version="test",
            created_at=now,
        )
    )


async def test_park_resume_uses_same_launch_and_fences_previous_worker(domain):
    d = domain
    await d.accept("park", audience=AudienceRequest(kind="agents", agent_ids=(A.id,)))
    claim = await d.deliveries.claim("worker", now=time.time(), lease_seconds=60)
    launch = TurnLaunch(
        delivery_id=claim.delivery.id,
        agent_thread_id="thread",
        context_segment_id="segment",
        session_id="park-session",
        turn_id="park-turn",
    )

    async def bind(conn):
        await seed_turn(conn, launch)
        await d.deliveries.bind_launch_in_transaction(conn, claim, launch)

    await d.store.work_write(bind, lambda: d._none())
    renewed = await d.deliveries.renew(claim, lease_seconds=90)
    with pytest.raises(ServiceError, match="revision_conflict"):
        await d.deliveries.finish(claim, "completed")
    await d.deliveries.set_waiting(renewed, "waiting_input")
    assert await d.deliveries.claim("other", now=time.time() + 1000, lease_seconds=60) is None
    await d.deliveries.resume(claim.delivery.id)
    next_claim = await d.deliveries.claim("resumed", now=time.time(), lease_seconds=60)
    assert next_claim.epoch > claim.epoch
    assert await d.deliveries.launch(claim.delivery.id) == launch
    with pytest.raises(ServiceError, match="revision_conflict"):
        await d.deliveries.release(renewed)
    await d.deliveries.finish(next_claim, "completed")


async def test_binding_requires_real_turn_and_rolls_back_with_turn_insert(domain):
    from krim_agent.storage.models import turns

    d = domain
    await d.accept("bind", audience=AudienceRequest(kind="agents", agent_ids=(A.id,)))
    claim = await d.deliveries.claim("worker", now=time.time(), lease_seconds=60)
    launch = TurnLaunch(
        delivery_id=claim.delivery.id,
        agent_thread_id="thread",
        context_segment_id="segment",
        session_id="atomic-session",
        turn_id="atomic-turn",
    )

    async def missing(conn):
        await d.deliveries.bind_launch_in_transaction(conn, claim, launch)

    with pytest.raises(ServiceError, match="invalid_input"):
        await d.store.work_write(missing, lambda: d._none())

    async def rollback(conn):
        await seed_turn(conn, launch)
        await d.deliveries.bind_launch_in_transaction(conn, claim, launch)
        raise ServiceError("invalid_input", 422)

    with pytest.raises(ServiceError, match="invalid_input"):
        await d.store.work_write(rollback, lambda: d._none())
    assert await d.deliveries.launch(claim.delivery.id) is None
    assert await d.count(turns) == 0


async def test_durable_revocation_cancels_active_epoch_and_is_not_reissuable(domain):
    d = domain
    grant = await d.grant()
    sent = await d.accept(
        "revoke", grant=grant, audience=AudienceRequest(kind="agents", agent_ids=(A.id,))
    )
    claim = await d.deliveries.claim("worker", now=time.time(), lease_seconds=60)

    async def revoke(conn):
        await d.repo.revoke_grant_in_transaction(conn, grant.grant_id, expected_revision=1)

    await d.store.work_write(revoke, lambda: d._none())
    with pytest.raises(ServiceError, match="revision_conflict"):
        await d.deliveries.finish(claim, "completed")
    with pytest.raises(ServiceError, match="key_conflict"):
        await d.grant()
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept("after-revocation", grant=grant)
    assert await d.deliveries.claim("next", now=time.time(), lease_seconds=60) is None
    assert sent.deliveries[0].id == claim.delivery.id


async def test_join_leave_rejoin_does_not_restore_old_context(domain):
    d = domain
    old = await d.accept("old")
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", B, expected_revision=conv.revision, status="left"
    )
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", B, expected_revision=conv.revision, share_history=False
    )
    rejoined_grant = await d.grant(requester=B, revision=2)
    assert (
        await d.messages.messages(
            rejoined_grant, conversation_id="group", after_seq=0, through_seq=99
        )
        == ()
    )
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept(
            "quote-old", grant=rejoined_grant, content=(QuoteBlock(message_id=old.message.id),)
        )
    owner_grant = await d.grant(revision=2)
    assert len(await d.messages.messages(
        owner_grant, conversation_id="group", after_seq=0, through_seq=99
    )) == 1
    current = await d.accept("new", grant=owner_grant, audience=AudienceRequest(kind="all_agents"))
    assert current.message.audience.agent_ids == (A.id, B.id)


async def test_agent_gateway_selection_requires_host_validation(domain):
    from krim_agent.model_gateway.contracts import GatewaySelection

    d = domain
    config = AgentConfiguration(
        name="Selected",
        role_prompt="Role",
        model_selection=GatewaySelection(gateway_id="default", model_id="configured"),
    )
    with pytest.raises(ServiceError, match="provider_not_configured"):
        await d.agents.create(LOCAL, "local", config, agent_id="selected")
    seen = []

    async def validate(actor, selection):
        seen.append((actor.principal_id, selection))

    d.agents.validate_model = validate
    view = await d.agents.create(LOCAL, "local", config, agent_id="selected")
    assert view.configuration.model_selection == config.model_selection
    assert seen == [("local", config.model_selection)]


async def test_no_publication_hook_cannot_accept_external_endpoint_intent(domain):
    d = domain
    grant = await d.grant(endpoints=("external-binding",))
    with pytest.raises(ServiceError, match="provider_not_configured"):
        await d.accept("missing-outbox", grant=grant)
    assert await d.count(collab_messages) == 0


async def test_external_dm_preserves_actual_participant_not_installer(domain):
    d = domain
    external = ParticipantRef(kind="external", id="person", installation_id="install")
    await d.conversations.create(
        LOCAL,
        "local",
        ConversationCreate(
            kind="direct",
            title="External DM",
            participants=(A,),
        ),
        conversation_id="external-dm",
        initiator=external,
    )
    grant = await d.grant("external-dm", requester=external)
    message = await d.accept(
        "external-dm-message",
        conversation_id="external-dm",
        grant=grant,
        sender=external,
        origin=MessageOrigin(
            source="channel", installation_id="install", external_event_id="dm-event"
        ),
    )
    assert message.message.audience.agent_ids == (A.id,)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.conversations.get(LOCAL, "local", "external-dm")


async def test_message_cannot_substitute_another_human_member(domain):
    d = domain
    guest = ParticipantRef(kind="human", id="guest")
    conv = await d.conversations.get(LOCAL, "local", "group")
    await d.conversations.set_member(
        LOCAL, "local", "group", guest, expected_revision=conv.revision
    )
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept("forged-human", grant=await d.grant(), sender=guest)
    assert await d.count(collab_messages) == 0


async def test_restart_recovers_existing_delivery_launch_without_duplicate_turn(domain):
    d = domain
    grant = await d.grant()
    accepted = await d.accept(
        "restart", grant=grant, audience=AudienceRequest(kind="agents", agent_ids=(A.id,))
    )
    now = time.time()
    claim = await d.deliveries.claim("before-restart", now=now, lease_seconds=60)
    launch = TurnLaunch(
        delivery_id=claim.delivery.id,
        agent_thread_id="restart-thread",
        context_segment_id="restart-segment",
        session_id="restart-session",
        turn_id="restart-turn",
    )

    async def bind(conn):
        await seed_turn(conn, launch)
        await d.deliveries.bind_launch_in_transaction(conn, claim, launch)

    await d.store.work_write(bind, lambda: d._none())
    database = Path(d.store.engine.url.database.removeprefix("file:"))
    await d.store.close()
    reopened = await SQLiteStore.open(database)
    try:
        restored = Domain(reopened)
        reclaimed = await restored.deliveries.claim("after-restart", now=now + 61, lease_seconds=60)
        assert reclaimed.delivery.id == accepted.deliveries[0].id
        assert await restored.deliveries.launch(reclaimed.delivery.id) == launch
        replayed = await restored.accept(
            "restart", grant=grant, audience=AudienceRequest(kind="agents", agent_ids=(A.id,))
        )
        assert replayed.replayed and replayed.message.id == accepted.message.id
        assert await restored.count(collab_messages) == 1
        assert await restored.count(collab_deliveries) == 1
    finally:
        await reopened.close()


async def test_external_reader_rotation_invalidates_grants_and_execution(domain):
    d = domain
    grant = await d.grant()
    await d.accept("reader-rotation", grant=grant, audience=AudienceRequest(kind="all_agents"))

    async def rotate(conn):
        return await d.repo.rotate_visibility_in_transaction(
            conn, "group", expected_visibility_revision=grant.output_audience.visibility_revision
        )

    assert await d.store.work_write(rotate, lambda: d._none()) == 2
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept("old-reader-grant", grant=grant)
    assert await d.deliveries.claim("worker", now=time.time(), lease_seconds=60) is None


async def test_independent_migration_preserves_existing_session_rows(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from krim_agent.storage.collaboration_models import COLLABORATION_TABLES
    from krim_agent.storage.models import sessions

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.sqlite'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: metadata.create_all(sync, tables=[sessions]))
            await conn.execute(
                insert(sessions).values(
                    id="kept",
                    workspace_id="local",
                    owner_id="local",
                    create_key="kept",
                    request_hash="0" * 64,
                    title="Existing",
                    target_key="echo",
                    target={},
                    context_policy={},
                    revision=1,
                    status="open",
                    dispatch_paused=False,
                    created_at=1.0,
                )
            )
            before = dict((await conn.execute(select(sessions))).mappings().one())
            await migrate_collaboration(conn)
            await migrate_collaboration(conn)
            after = dict((await conn.execute(select(sessions))).mappings().one())
            assert before == after
            for table in COLLABORATION_TABLES:
                assert await conn.scalar(select(func.count()).select_from(table)) == 0
    finally:
        await engine.dispose()


async def test_domain_authority_adapter_validates_full_durable_scope_in_same_connection(domain):
    d = domain
    grant = await d.grant(allowed=(A.id,))
    target = AgentRef(agent_id=A.id, version=1)
    changes = (
        {"grant_id": "unregistered"},
        {"revision": 2},
        {"workspace_id": "elsewhere"},
        {"owner_id": "another-owner"},
        {"principal": PrincipalRef(principal_id="another-principal", generation=1)},
        {"principal": PrincipalRef(principal_id="local", generation=2)},
        {"requester": B},
        {"project_id": "another-project"},
        {"tools": ("write_file",)},
        {"may_delegate": True},
        {
            "output_audience": grant.output_audience.model_copy(
                update={"conversation_id": "elsewhere"}
            )
        },
        {"output_audience": grant.output_audience.model_copy(update={"visibility_revision": 2})},
        {
            "output_audience": grant.output_audience.model_copy(
                update={"endpoint_binding_ids": ("another-endpoint",)}
            )
        },
    )

    async def check(conn):
        await d.repo.validate_grant(conn, grant)
        await d.repo.validate_target(conn, grant, target, operation="wake")
        await d.repo.validate_target(conn, grant, target, operation="message")
        await d.repo.validate_publication(conn, grant, grant.output_audience)
        # Execution lineage does not widen authority or create another grant.
        await d.repo.validate_grant(conn, grant.model_copy(update={"parent_run_id": "lineage"}))
        for change in changes:
            modified = grant.model_copy(update=change)
            for operation in (
                d.repo.validate_grant(conn, modified),
                d.repo.validate_target(conn, modified, target, operation="wake"),
                d.repo.validate_publication(conn, modified, modified.output_audience),
            ):
                with pytest.raises(ServiceError, match="permission_denied"):
                    await operation
        with pytest.raises(ServiceError, match="permission_denied"):
            await d.repo.validate_target(
                conn, grant, AgentRef(agent_id=B.id, version=1), operation="wake"
            )
        with pytest.raises(ServiceError, match="permission_denied"):
            await d.repo.validate_target(
                conn, grant, AgentRef(agent_id=A.id, version=999), operation="wake"
            )
        with pytest.raises(ServiceError, match="permission_denied"):
            await d.repo.validate_publication(
                conn,
                grant,
                grant.output_audience.model_copy(update={"endpoint_binding_ids": ("extra",)}),
            )

    # work_read already holds the non-reentrant SQLiteStore lock.
    await asyncio.wait_for(d.store.work_read(check), timeout=5)


async def channel_input(d, *, request_key="channel-input"):
    participant = ParticipantRef(kind="external", id="caller", installation_id="installation")
    await d.conversations.create(
        LOCAL,
        "local",
        ConversationCreate(kind="direct", title="Channel", participants=(A,)),
        conversation_id="channel-dm",
        initiator=participant,
    )
    grant = await d.grant("channel-dm", requester=participant)
    request = MessageRequest(
        request_key=request_key,
        conversation_id="channel-dm",
        content=(TextBlock(text="verified input"),),
    )
    origin = MessageOrigin(
        source="channel", installation_id="installation", external_event_id="external-event"
    )
    return request, participant, origin, grant


async def test_new_channel_message_requires_origin_admission_hook(domain):
    d = domain
    request, sender, origin, grant = await channel_input(d)
    d.messages.origin_admission = None
    before_events = await d.count(collab_events)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert await d.count(collab_messages) == 0
    assert await d.count(collab_deliveries) == 0
    assert await d.count(collab_events) == before_events
    assert (
        await d.repo.store.work_read(
            lambda conn: d.repo.conversation_in_transaction(conn, "channel-dm"),
        )
    )["message_seq"] == 0


@pytest.mark.parametrize("changed_fact", ["installation", "endpoint", "claim"])
async def test_channel_admission_rechecks_current_facts_after_prepare(domain, changed_fact):
    from sqlalchemy import update

    d = domain
    request, sender, origin, grant = await channel_input(d)
    facts = Table(
        "test_s1_admission_facts",
        metadata,
        Column("id", String, primary_key=True),
        Column("status", String, nullable=False),
    )
    try:
        async with d.store.engine.begin() as conn:
            await conn.run_sync(lambda sync: facts.create(sync))
            await conn.execute(
                insert(facts),
                [
                    {"id": identity, "status": "valid"}
                    for identity in ("installation", "endpoint", "claim")
                ],
            )
        prepared = tuple(
            await d.store.work_read(
                lambda conn: conn.execute(select(facts.c.status)),
            )
        )
        assert all(row[0] == "valid" for row in prepared)

        expected = (request, sender, origin, grant)

        class Admission:
            calls = 0

            async def validate_admission_in_transaction(
                self,
                conn,
                req,
                *,
                sender,
                origin,
                grant,
            ):
                self.calls += 1
                assert d.store.lock.locked()
                assert (req, sender, origin, grant) == expected
                statuses = (await conn.execute(select(facts.c.status))).scalars().all()
                if any(status != "valid" for status in statuses):
                    raise ServiceError("permission_denied", 403)

        class Publication:
            calls = 0

            async def enqueue_in_transaction(self, conn, message):
                self.calls += 1

        admission, publication = Admission(), Publication()
        d.messages.origin_admission = admission
        d.messages.publication = publication

        async def invalidate(conn):
            await conn.execute(
                update(facts).where(facts.c.id == changed_fact).values(status="revoked")
            )

        await d.store.work_write(invalidate, lambda: d._none())
        before_events = await d.count(collab_events)
        with pytest.raises(ServiceError, match="permission_denied"):
            await asyncio.wait_for(
                d.messages.accept(request, sender=sender, origin=origin, grant=grant), timeout=5
            )
        assert admission.calls == 1 and publication.calls == 0
        assert await d.count(collab_messages) == 0
        assert await d.count(collab_deliveries) == 0
        assert await d.count(collab_events) == before_events
    finally:
        async with d.store.engine.begin() as conn:
            await conn.run_sync(lambda sync: facts.drop(sync, checkfirst=True))
        metadata.remove(facts)


async def test_channel_replay_does_not_revalidate_consumed_inbox_claim(domain):
    d = domain
    request, sender, origin, grant = await channel_input(d)
    accepted = await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert len(d.origin_admission.calls) == 1
    assert len(accepted.deliveries) == 1
    # Acceptance is already committed. Replaying it must not require an active
    # Inbox claim or enqueue another delivery, even when the claim was consumed.
    d.messages.origin_admission = None
    replay = await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert replay.replayed and replay.message == accepted.message
    assert await d.count(collab_messages) == 1
    assert await d.count(collab_deliveries) == 1
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.messages.accept(
            request.model_copy(update={"request_key": "new-event"}),
            sender=sender,
            origin=origin,
            grant=grant,
        )


async def test_channel_admission_not_called_for_krim_or_agent_origin(domain):
    d = domain
    await d.accept("human")
    await d.accept(
        "peer",
        grant=await d.grant(requester=A),
        sender=A,
        origin=MessageOrigin(source="agent", source_run_id="peer-run"),
    )
    assert d.origin_admission.calls == []


async def test_channel_commit_response_loss_confirms_without_rechecking_claim(domain, monkeypatch):
    d = domain
    request, sender, origin, grant = await channel_input(d)
    original = d.store._write

    async def lost(operation):
        await original(operation)
        d.messages.origin_admission = None
        raise OSError("commit response lost")

    monkeypatch.setattr(d.store, "_write", lost)
    accepted = await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert accepted.replayed and len(d.origin_admission.calls) == 1
    assert len(accepted.deliveries) == 1
    assert await d.count(collab_messages) == 1
    assert d.store.healthy


def collaboration_api_for_tests(**kwargs):
    app = FastAPI(**kwargs)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal = LOCAL
        return await call_next(request)

    @app.exception_handler(ServiceError)
    async def error(request, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    return app


async def test_api_default_mount_resolves_application_after_lifespan_start(domain):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    d = domain
    grant = await d.grant()
    calls = []

    class Host:
        domain = CollaborationDomain(d.agents, d.conversations, d.messages, d.deliveries)

        async def resolve_human_grant(self, actor, workspace, conversation, operation):
            calls.append((actor.principal_id, workspace, conversation, operation))
            return grant

    @asynccontextmanager
    async def lifespan(app):
        app.state.application = SimpleNamespace(collaboration=Host())
        try:
            yield
        finally:
            app.state.application.collaboration = None

    app = collaboration_api_for_tests(lifespan=lifespan)
    mount_collaboration(app)
    prefix = "/v2/workspaces/local/collaboration"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(prefix + "/agents")).status_code == 404
        assert (await client.get(prefix + "/conversations/group/messages")).status_code == 404
        async with app.router.lifespan_context(app):
            assert (await client.get(prefix + "/agents")).status_code == 200
            assert (await client.get(prefix + "/conversations")).status_code == 200
            body = {
                "request_key": "lazy-api",
                "content": [{"kind": "text", "text": "input"}],
                "audience": {"kind": "agents", "agent_ids": [A.id]},
            }
            sent = await client.post(prefix + "/conversations/group/messages", json=body)
            assert sent.status_code == 200, sent.text
            assert len(sent.json()["deliveries"]) == 1
            assert (await client.get(prefix + "/conversations/group/messages")).status_code == 200
            assert (await client.get(prefix + "/conversations/group/events")).status_code == 200
            assert (await client.get(prefix + "/conversations/group/deliveries")).status_code == 200
        assert (await client.get(prefix + "/agents")).status_code == 404
        assert (await client.get(prefix + "/conversations/group/messages")).status_code == 404
    assert calls == [
        ("local", "local", "group", "message"),
        ("local", "local", "group", "read"),
        ("local", "local", "group", "read"),
        ("local", "local", "group", "read"),
    ]


async def test_api_explicit_mount_takes_priority_over_missing_application(domain):
    from types import SimpleNamespace

    d = domain
    grant = await d.grant()
    app = collaboration_api_for_tests()
    app.state.application = SimpleNamespace(collaboration=None)

    async def resolve(actor, workspace, conversation, operation):
        return grant

    mount_collaboration(
        app,
        CollaborationDomain(d.agents, d.conversations, d.messages, d.deliveries),
        resolve_grant=resolve,
    )
    prefix = "/v2/workspaces/local/collaboration"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(prefix + "/agents")).status_code == 200
        assert (await client.get(prefix + "/conversations/group/messages")).status_code == 200


async def test_api_lazy_resolver_still_checks_authenticated_identity(domain):
    from types import SimpleNamespace

    d = domain
    grant = await d.grant()
    app = collaboration_api_for_tests()

    async def mismatched(actor, workspace, conversation, operation):
        return grant.model_copy(
            update={"principal": PrincipalRef(principal_id="another-principal", generation=1)}
        )

    app.state.application = SimpleNamespace(
        collaboration=SimpleNamespace(
            domain=CollaborationDomain(d.agents, d.conversations, d.messages, d.deliveries),
            resolve_human_grant=mismatched,
        )
    )
    mount_collaboration(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v2/workspaces/local/collaboration/conversations/group/messages"
        )
        assert response.status_code == 403


@pytest.mark.parametrize("state", ["missing", "no-application", "disabled", "no-domain"])
async def test_api_disabled_lazy_mount_returns_not_found(domain, state):
    from types import SimpleNamespace

    app = collaboration_api_for_tests()
    if state == "no-application":
        app.state.application = None
    elif state == "disabled":
        app.state.application = SimpleNamespace(collaboration=None)
    elif state == "no-domain":
        app.state.application = SimpleNamespace(collaboration=SimpleNamespace(domain=None))
    mount_collaboration(app)
    prefix = "/v2/workspaces/local/collaboration"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for suffix in (
            "/agents",
            "/conversations",
            "/conversations/group",
            "/conversations/group/members",
            "/conversations/group/messages",
            "/conversations/group/events",
            "/conversations/group/deliveries",
        ):
            response = await client.get(prefix + suffix)
            assert response.status_code == 404, (state, suffix, response.text)
            assert response.json() == {"error": "not_found"}


async def test_conversation_project_validator_borrows_creation_and_replay_connection(domain):
    from krim_agent.storage.collaboration_models import collab_conversations

    d = domain
    calls = []
    before = await d.count(collab_conversations)

    async def validate_project(conn, actor, project_id, workspace_id):
        assert d.store.lock.locked() and conn.in_transaction()
        assert actor == LOCAL and project_id == "authorized-project" and workspace_id == "local"
        calls.append(await conn.scalar(select(func.count()).select_from(collab_conversations)))

    d.conversations.validate_project = validate_project
    body = ConversationCreate(
        title="Project group", participants=(A,), project_id="authorized-project"
    )
    created = await asyncio.wait_for(
        d.conversations.create(LOCAL, "local", body, conversation_id="project-group"), timeout=5
    )
    replayed = await asyncio.wait_for(
        d.conversations.create(LOCAL, "local", body, conversation_id="project-group"), timeout=5
    )
    assert replayed == created and created.project_id == "authorized-project"
    assert calls == [before, before + 1]
    assert await d.count(collab_conversations) == before + 1


async def test_conversation_project_rejection_precedes_all_creation_writes(domain):
    from krim_agent.storage.collaboration_models import collab_conversations, collab_members

    d = domain
    before = tuple(
        [await d.count(table) for table in (collab_conversations, collab_members, collab_events)]
    )

    async def reject(conn, actor, project_id, workspace_id):
        assert d.store.lock.locked() and conn.in_transaction()
        assert workspace_id == "local"
        raise ServiceError("permission_denied", 403)

    d.conversations.validate_project = reject
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.conversations.create(
            LOCAL,
            "local",
            ConversationCreate(title="Denied", participants=(A,), project_id="denied-project"),
            conversation_id="denied-project-group",
        )
    after = tuple(
        [await d.count(table) for table in (collab_conversations, collab_members, collab_events)]
    )
    assert after == before


async def test_conversation_project_revocation_blocks_existing_creation_replay(domain):
    from sqlalchemy import MetaData, update

    from krim_agent.storage.collaboration_models import collab_conversations

    d = domain
    # Controlled host decision; production C0 owns the actual project ACL.
    facts = Table(
        "project_validation_fact",
        MetaData(),
        Column("id", String, primary_key=True),
        Column("status", String, nullable=False),
    )
    async with d.store.engine.begin() as conn:
        await conn.run_sync(facts.create)
        await conn.execute(insert(facts).values(id="project", status="allowed"))

    async def validate_project(conn, actor, project_id, workspace_id):
        assert d.store.lock.locked()
        assert project_id == "project"
        status = await conn.scalar(select(facts.c.status).where(facts.c.id == project_id))
        if status != "allowed":
            raise ServiceError("permission_denied", 403)

    d.conversations.validate_project = validate_project
    body = ConversationCreate(title="Project", participants=(A,), project_id="project")
    await d.conversations.create(LOCAL, "local", body, conversation_id="replay-project")
    before = await d.count(collab_conversations), await d.count(collab_events)

    async def revoke(conn):
        await conn.execute(update(facts).where(facts.c.id == "project").values(status="revoked"))

    await d.store.work_write(revoke, lambda: d._none())
    with pytest.raises(ServiceError, match="permission_denied"):
        await asyncio.wait_for(
            d.conversations.create(LOCAL, "local", body, conversation_id="replay-project"),
            timeout=5,
        )
    assert (await d.count(collab_conversations), await d.count(collab_events)) == before


async def test_conversation_without_project_does_not_call_project_validator(domain):
    d = domain

    async def must_not_run(conn, actor, project_id, workspace_id):
        raise AssertionError("No project requires no project ACL lookup")

    d.conversations.validate_project = must_not_run
    body = ConversationCreate(title="Unbound")
    created = await d.conversations.create(LOCAL, "local", body, conversation_id="unbound")
    assert await d.conversations.create(LOCAL, "local", body, conversation_id="unbound") == created


async def test_conversation_project_confirmation_rechecks_after_commit_response_loss(
    domain, monkeypatch
):
    d = domain
    calls = []

    async def validate_project(conn, actor, project_id, workspace_id):
        # First call runs inside work_write (holds store.lock + open tx);
        # confirmation runs inside WAL work_read.
        if not calls:
            assert d.store.lock.locked() and conn.in_transaction()
        calls.append(project_id)

    d.conversations.validate_project = validate_project
    original = d.store._write

    async def lost(operation):
        await original(operation)
        raise OSError("lost creation commit response")

    monkeypatch.setattr(d.store, "_write", lost)
    created = await d.conversations.create(
        LOCAL,
        "local",
        ConversationCreate(title="Confirmed project", project_id="project"),
        conversation_id="confirm-project",
    )
    assert created.id == "confirm-project" and calls == ["project", "project"]
    assert d.store.healthy


async def test_conversation_project_revoked_during_confirmation_is_not_returned(
    domain, monkeypatch
):
    from krim_agent.storage.collaboration_models import collab_conversations

    d = domain
    allowed = True
    calls = 0

    async def validate_project(conn, actor, project_id, workspace_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert d.store.lock.locked()
        if not allowed:
            raise ServiceError("permission_denied", 403)

    d.conversations.validate_project = validate_project
    original = d.store._write

    async def lost_then_revoked(operation):
        nonlocal allowed
        await original(operation)
        allowed = False
        raise OSError("commit response lost before revocation")

    monkeypatch.setattr(d.store, "_write", lost_then_revoked)
    # Existing SQLiteStore exposes uncertain commit recovery as storage_unavailable
    # when confirmation cannot be authorized, never as a leaked success receipt.
    with pytest.raises(ServiceError, match="storage_unavailable"):
        await d.conversations.create(
            LOCAL,
            "local",
            ConversationCreate(title="Revoked project", project_id="project"),
            conversation_id="revoked-confirmation",
        )
    assert calls == 2
    assert (
        await d.store.work_read(
            lambda conn: conn.scalar(
                select(collab_conversations.c.id).where(
                    collab_conversations.c.id == "revoked-confirmation"
                )
            )
        )
        == "revoked-confirmation"
    )


async def test_new_agent_message_requires_explicit_host_producer_guard(domain):
    d = domain
    grant = await d.grant(requester=A)
    d.messages.agent_origin_admission = None
    before_events = await d.count(collab_events)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept(
            "missing-agent-guard",
            grant=grant,
            sender=A,
            origin=MessageOrigin(source="agent", source_run_id="producing-run"),
            audience=AudienceRequest(kind="all_agents"),
        )
    assert await d.count(collab_messages) == 0
    assert await d.count(collab_deliveries) == 0
    assert await d.count(collab_events) == before_events
    assert d.origin_admission.calls == []


@pytest.mark.parametrize("sender,run_id", [(B, "producing-run"), (A, "unknown-run")])
async def test_agent_origin_guard_rejects_wrong_peer_and_unknown_run(domain, sender, run_id):
    d = domain
    grant = await d.grant(requester=sender)
    before_events = await d.count(collab_events)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept(
            "forged-producer",
            grant=grant,
            sender=sender,
            origin=MessageOrigin(source="agent", source_run_id=run_id),
            audience=AudienceRequest(kind="all_agents"),
        )
    assert await d.count(collab_messages) == 0
    assert await d.count(collab_deliveries) == 0
    assert await d.count(collab_events) == before_events


async def test_agent_origin_guard_rechecks_live_fact_before_any_publication(domain):
    from sqlalchemy import MetaData, update

    d = domain
    grant = await d.grant(requester=A)
    facts = Table(
        "agent_producer_fact",
        MetaData(),
        Column("run_id", String, primary_key=True),
        Column("status", String, nullable=False),
    )
    async with d.store.engine.begin() as conn:
        await conn.run_sync(facts.create)
        await conn.execute(insert(facts).values(run_id="producer", status="active"))
    prepared = await d.store.work_read(lambda conn: conn.scalar(select(facts.c.status)))
    assert prepared == "active"

    async def guard(conn, request, *, sender, origin, grant):
        assert d.store.lock.locked() and conn.in_transaction()
        status = await conn.scalar(
            select(facts.c.status).where(facts.c.run_id == origin.source_run_id)
        )
        if status != "active":
            raise ServiceError("permission_denied", 403)

    class Publication:
        calls = 0

        async def enqueue_in_transaction(self, conn, message):
            self.calls += 1

    publication = Publication()
    d.messages.agent_origin_admission = guard
    d.messages.publication = publication

    async def stop_producer(conn):
        await conn.execute(
            update(facts).where(facts.c.run_id == "producer").values(status="stopped")
        )

    await d.store.work_write(stop_producer, lambda: d._none())
    before_events = await d.count(collab_events)
    with pytest.raises(ServiceError, match="permission_denied"):
        await asyncio.wait_for(
            d.accept(
                "stopped-producer",
                sender=A,
                grant=grant,
                origin=MessageOrigin(source="agent", source_run_id="producer"),
                audience=AudienceRequest(kind="all_agents"),
            ),
            timeout=5,
        )
    assert publication.calls == 0
    assert await d.count(collab_messages) == 0
    assert await d.count(collab_deliveries) == 0
    assert await d.count(collab_events) == before_events


async def test_agent_origin_guard_retains_host_context_and_shares_write_transaction(domain):
    from contextvars import ContextVar

    d = domain
    grant = await d.grant(requester=A)
    current = ContextVar("test_only_agent_producer", default=None)
    seen = []

    async def guard(conn, request, *, sender, origin, grant):
        assert current.get() == ("producing-run", A.id)
        assert d.store.lock.locked() and conn.in_transaction()
        assert sender == A and origin.source_run_id == "producing-run"
        assert await conn.scalar(select(func.count()).select_from(collab_messages)) == 0
        seen.append(request.request_key)

    d.messages.agent_origin_admission = guard
    token = current.set(("producing-run", A.id))
    try:
        accepted = await d.accept(
            "context-producer",
            sender=A,
            grant=grant,
            origin=MessageOrigin(source="agent", source_run_id="producing-run"),
            audience=AudienceRequest(kind="all_agents"),
        )
    finally:
        current.reset(token)
    assert seen == ["context-producer"] and accepted.message.audience.agent_ids == (B.id,)
    assert await d.count(collab_messages) == 1
    assert await d.count(collab_deliveries) == 1


async def test_agent_committed_replay_does_not_require_live_producer_again(domain):
    d = domain
    grant = await d.grant(requester=A)
    origin = MessageOrigin(source="agent", source_run_id="producing-run")
    accepted = await d.accept(
        "peer-replay",
        sender=A,
        grant=grant,
        origin=origin,
        audience=AudienceRequest(kind="all_agents"),
    )
    assert len(d.agent_origin_admission.calls) == 1
    d.messages.agent_origin_admission = None
    replay = await d.accept(
        "peer-replay",
        sender=A,
        grant=grant,
        origin=origin,
        audience=AudienceRequest(kind="all_agents"),
    )
    assert replay.replayed and replay.message == accepted.message
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.accept("new-peer-input", sender=A, grant=grant, origin=origin)
    assert await d.count(collab_messages) == 1
    assert await d.count(collab_deliveries) == 1


async def test_agent_guard_not_called_for_human_or_channel_input(domain):
    d = domain

    async def reject_agent(conn, request, *, sender, origin, grant):
        raise AssertionError("Only agent input uses the producer hook")

    d.messages.agent_origin_admission = reject_agent
    await d.accept("human-with-agent-guard")
    request, sender, origin, grant = await channel_input(d)
    await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert len(d.origin_admission.calls) == 1


async def test_agent_commit_response_loss_confirms_without_live_producer(domain, monkeypatch):
    d = domain
    grant = await d.grant(requester=A)
    original = d.store._write

    async def lost(operation):
        await original(operation)
        d.messages.agent_origin_admission = None
        raise OSError("agent commit response lost")

    monkeypatch.setattr(d.store, "_write", lost)
    accepted = await d.accept(
        "peer-commit-loss",
        sender=A,
        grant=grant,
        origin=MessageOrigin(source="agent", source_run_id="producing-run"),
        audience=AudienceRequest(kind="all_agents"),
    )
    assert accepted.replayed and len(d.agent_origin_admission.calls) == 1
    assert await d.count(collab_messages) == 1 and await d.count(collab_deliveries) == 1
    assert d.store.healthy


async def message_side_effects(domain):
    async def read(conn):
        counts = tuple(
            [
                await conn.scalar(select(func.count()).select_from(table))
                for table in (
                    collab_messages,
                    collab_message_revisions,
                    collab_deliveries,
                    collab_events,
                )
            ]
        )
        sequences = await conn.execute(
            select(
                collab_conversations.c.id,
                collab_conversations.c.message_seq,
                collab_conversations.c.event_seq,
            ).order_by(collab_conversations.c.id)
        )
        return counts, tuple(tuple(row) for row in sequences)

    return await domain.store.work_read(read)


async def origin_sender_input(domain, kind, source, *, key="origin-sender"):
    external = ParticipantRef(kind="external", id="external", installation_id="installation")
    if kind == "external":
        conv = await domain.conversations.get(LOCAL, "local", "group")
        await domain.conversations.set_member(
            LOCAL, "local", "group", external, expected_revision=conv.revision
        )
    sender = {"human": HUMAN, "agent": A, "external": external}[kind]
    origins = {
        "krim": ORIGIN,
        "channel": MessageOrigin(
            source="channel", installation_id="installation", external_event_id="event"
        ),
        "agent": MessageOrigin(source="agent", source_run_id="producing-run"),
    }
    request = MessageRequest(
        request_key=key,
        conversation_id="group",
        content=(TextBlock(text="origin and sender"),),
        audience=AudienceRequest(kind="agents", agent_ids=(B.id,)),
    )
    return request, sender, origins[source], await domain.grant(requester=sender)


@pytest.mark.parametrize("kind", ["human", "external", "agent"])
@pytest.mark.parametrize("source", ["krim", "channel", "agent"])
async def test_new_message_origin_sender_matrix(domain, kind, source):
    d = domain
    request, sender, origin, grant = await origin_sender_input(d, kind, source)
    matches = {"krim": "human", "channel": "external", "agent": "agent"}[source] == kind
    published = []

    class Publication:
        async def enqueue_in_transaction(self, conn, message):
            assert d.store.lock.locked() and conn.in_transaction()
            published.append(message.id)

    d.messages.publication = Publication()
    if not matches:

        class UnexpectedChannel:
            async def validate_admission_in_transaction(self, conn, request, **kwargs):
                raise AssertionError("Mismatched sender reached the channel hook")

        async def unexpected_agent(conn, request, **kwargs):
            raise AssertionError("Mismatched sender reached the producer guard")

        d.messages.origin_admission = UnexpectedChannel()
        d.messages.agent_origin_admission = unexpected_agent
        before = await message_side_effects(d)
        with pytest.raises(ServiceError, match="permission_denied") as error:
            await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
        assert error.value.status == 403
        assert await message_side_effects(d) == before
        assert published == []
    else:
        accepted = await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
        assert accepted.message.sender == sender and accepted.message.origin == origin
        assert len(accepted.deliveries) == 1
        assert published == [accepted.message.id]
        assert len(d.origin_admission.calls) == (source == "channel")
        assert len(d.agent_origin_admission.calls) == (source == "agent")


async def test_agent_cannot_use_krim_origin_with_human_requester_grant(domain):
    d = domain
    d.messages.agent_origin_admission = None
    before = await message_side_effects(d)
    with pytest.raises(ServiceError, match="permission_denied") as error:
        await d.accept(
            "agent-as-human-input",
            sender=A,
            grant=await d.grant(),
            origin=ORIGIN,
            audience=AudienceRequest(kind="all_agents"),
        )
    assert error.value.status == 403
    assert await message_side_effects(d) == before
    assert d.origin_admission.calls == []


@pytest.mark.parametrize("source", ["channel", "agent"])
async def test_matching_origin_sender_still_requires_live_guard(domain, source):
    d = domain
    kind = {"channel": "external", "agent": "agent"}[source]
    request, sender, origin, grant = await origin_sender_input(d, kind, source)
    calls = []

    async def reject(conn, request, **kwargs):
        assert d.store.lock.locked() and conn.in_transaction()
        calls.append(source)
        raise ServiceError("permission_denied", 403)

    class Channel:
        validate_admission_in_transaction = staticmethod(reject)

    d.messages.origin_admission = Channel()
    d.messages.agent_origin_admission = reject
    before = await message_side_effects(d)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert calls == [source]
    assert await message_side_effects(d) == before


@pytest.mark.parametrize("kind", ["agent", "external"])
async def test_origin_sender_check_preserves_replay_authority_and_hash_order(domain, kind):
    d = domain
    source = {"agent": "agent", "external": "channel"}[kind]
    request, sender, valid_origin, grant = await origin_sender_input(d, kind, source)
    accepted = await d.messages.accept(request, sender=sender, origin=valid_origin, grant=grant)
    d.messages.origin_admission = None
    d.messages.agent_origin_admission = None
    before = await message_side_effects(d)
    replay = await d.messages.accept(request, sender=sender, origin=valid_origin, grant=grant)
    assert replay.replayed and replay.message == accepted.message
    assert replay.deliveries == accepted.deliveries
    # The original receipt wins over the new-message origin check: changing
    # provenance on this key is still a hash conflict, not a fresh admission.
    with pytest.raises(ServiceError, match="key_conflict"):
        await d.messages.accept(request, sender=sender, origin=ORIGIN, grant=grant)
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.messages.accept(
            request.model_copy(update={"request_key": "new-mismatched-input"}),
            sender=sender,
            origin=ORIGIN,
            grant=grant,
        )
    assert await message_side_effects(d) == before

    async def revoke(conn):
        await d.repo.revoke_grant_in_transaction(conn, grant.grant_id, expected_revision=1)

    await d.store.work_write(revoke, lambda: d._none())
    before = await message_side_effects(d)
    for origin in (ORIGIN, valid_origin):
        with pytest.raises(ServiceError, match="permission_denied"):
            await d.messages.accept(request, sender=sender, origin=origin, grant=grant)
    assert await message_side_effects(d) == before


@pytest.mark.parametrize(
    "workspace_id,project_workspace",
    [
        ("local", "local"),
        ("local", "other"),
        ("other", "local"),
        ("other", "other"),
    ],
)
async def test_project_callback_rejects_cross_workspace_creation(
    domain,
    workspace_id,
    project_workspace,
):
    from sqlalchemy import MetaData

    from krim_agent.storage.collaboration_models import collab_conversations, collab_members

    d = domain
    actor = PrincipalContext(
        "local",
        1,
        (
            Membership(workspace_id="local"),
            Membership(workspace_id="other"),
        ),
    )
    projects = Table(
        "test_host_project_workspace",
        MetaData(),
        Column("id", String, primary_key=True),
        Column("workspace_id", String, nullable=False),
    )
    async with d.store.engine.begin() as conn:
        await conn.run_sync(projects.create)
        await conn.execute(insert(projects).values(id="project", workspace_id=project_workspace))
    seen = []

    async def validate_project(conn, current_actor, project_id, target_workspace):
        assert d.store.lock.locked() and conn.in_transaction()
        assert current_actor == actor
        current_actor.member(target_workspace, write=True)
        actual_workspace = await conn.scalar(
            select(projects.c.workspace_id).where(projects.c.id == project_id)
        )
        seen.append(target_workspace)
        if actual_workspace != target_workspace:
            raise ServiceError("permission_denied", 403)

    d.conversations.validate_project = validate_project
    body = ConversationCreate(title="Scoped project", project_id="project")
    before = tuple(
        [await d.count(table) for table in (collab_conversations, collab_members, collab_events)]
    )
    if workspace_id != project_workspace:
        with pytest.raises(ServiceError, match="permission_denied"):
            await d.conversations.create(
                actor, workspace_id, body, conversation_id="scoped-project"
            )
        assert (
            tuple(
                [
                    await d.count(table)
                    for table in (collab_conversations, collab_members, collab_events)
                ]
            )
            == before
        )
        assert seen == [workspace_id]
    else:
        created = await d.conversations.create(
            actor, workspace_id, body, conversation_id="scoped-project"
        )
        replayed = await d.conversations.create(
            actor, workspace_id, body, conversation_id="scoped-project"
        )
        assert created == replayed and created.workspace_id == workspace_id
        assert seen == [workspace_id, workspace_id]


async def test_project_workspace_rechecked_before_existing_creation_replay(domain):
    from sqlalchemy import MetaData, update

    from krim_agent.storage.collaboration_models import collab_conversations, collab_members

    d = domain
    actor = PrincipalContext(
        "local",
        1,
        (
            Membership(workspace_id="local"),
            Membership(workspace_id="other"),
        ),
    )
    projects = Table(
        "test_host_project_moved_workspace",
        MetaData(),
        Column("id", String, primary_key=True),
        Column("workspace_id", String, nullable=False),
    )
    async with d.store.engine.begin() as conn:
        await conn.run_sync(projects.create)
        await conn.execute(insert(projects).values(id="project", workspace_id="local"))
    seen = []

    async def validate_project(conn, current_actor, project_id, target_workspace):
        assert d.store.lock.locked() and conn.in_transaction()
        seen.append(target_workspace)
        project_workspace = await conn.scalar(
            select(projects.c.workspace_id).where(projects.c.id == project_id)
        )
        if project_workspace != target_workspace:
            raise ServiceError("permission_denied", 403)

    d.conversations.validate_project = validate_project
    body = ConversationCreate(title="Project replay", project_id="project")
    await d.conversations.create(actor, "local", body, conversation_id="workspace-replay")
    before = tuple(
        [await d.count(table) for table in (collab_conversations, collab_members, collab_events)]
    )

    async def move_project(conn):
        await conn.execute(
            update(projects).where(projects.c.id == "project").values(workspace_id="other")
        )

    await d.store.work_write(move_project, lambda: d._none())
    with pytest.raises(ServiceError, match="permission_denied"):
        await d.conversations.create(actor, "local", body, conversation_id="workspace-replay")
    assert seen == ["local", "local"]
    assert (
        tuple(
            [
                await d.count(table)
                for table in (collab_conversations, collab_members, collab_events)
            ]
        )
        == before
    )
