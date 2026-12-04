"""Real SQLite channel state: duplicate delivery, identity, leases and uncertain sends."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
from sqlalchemy import JSON, Column, Integer, String, Table, insert, select, update

from krim_agent.channels.adapters.fake import FakeChannelAdapter
from krim_agent.channels.contracts import EndpointCreate, InstallationCreate
from krim_agent.channels.service import ChannelService
from krim_agent.collaboration.channel_contracts import (
    ChannelCapabilities,
    ChannelEndpoint,
    VerifiedChannelEvent,
)
from krim_agent.collaboration.contracts import (
    AcceptedMessage,
    AudienceRequest,
    AudienceSnapshot,
    GrantContext,
    MessageOrigin,
    MessageRecord,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    TextBlock,
)
from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL, Membership, PrincipalContext
from krim_agent.storage.channel_models import (
    channel_attempts,
    channel_endpoint_bindings,
    channel_inbox,
    channel_outbox,
)
from krim_agent.storage.models import metadata
from krim_agent.storage.sqlite import SQLiteStore


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self):
        return self.now


class Host:
    def __init__(self):
        self.enabled = True
        self.publish_enabled = True
        self.generations = {"local": 1, "other": 1}
        self.grant_revision = 1
        self.seen = []

    async def principal(self, actor, *, connection):
        assert connection.in_transaction()
        if not self.enabled or self.generations.get(actor.principal_id) != actor.generation:
            raise ServiceError("permission_denied", 403)

    async def manage_endpoint(self, actor, installation, binding, *, connection, replay=False):
        await self.principal(actor, connection=connection)
        if binding.conversation_id != "room-one":
            raise ServiceError("permission_denied", 403)

    async def unmanage_endpoint(self, actor, installation, binding, *, connection):
        await self.principal(actor, connection=connection)
        if binding.conversation_id != "room-one":
            raise ServiceError("permission_denied", 403)

    async def inbound_grant(self, installation, binding, event, identity, *, connection):
        if not self.enabled:
            raise ServiceError("permission_denied", 403)
        self.seen.append((event.sender(), identity))
        return GrantContext(
            grant_id="shared-grant",
            revision=self.grant_revision,
            workspace_id=installation.workspace_id,
            owner_id=installation.owner_id,
            principal=PrincipalRef(principal_id="local", generation=1),
            requester=event.sender(),
            output_audience=OutputAudience(
                conversation_id=binding.conversation_id,
                visibility_revision=binding.visibility_revision,
                endpoint_binding_ids=(binding.id,),
            ),
        )

    async def publish(self, installation, binding, message, *, connection):
        assert connection.in_transaction()
        if not self.enabled or not self.publish_enabled:
            raise ServiceError("permission_denied", 403)
        if message.output_audience.visibility_revision != binding.visibility_revision:
            raise ServiceError("permission_denied", 403)

    async def identity_generation(self, principal_id, *, connection):
        if principal_id not in self.generations:
            raise ServiceError("permission_denied", 403)
        return self.generations[principal_id]


class DurableAcceptor:
    """A test consumer of MessageAcceptor that commits MessagePublication atomically."""

    def __init__(self, store, table, clock):
        self.store, self.table, self.clock = store, table, clock
        self.publication = None
        self.admission = None
        self.calls = 0
        self.entered = None
        self.release = None

    async def accept(self, request, *, sender, origin, grant, **_):
        self.calls += 1
        if self.entered:
            self.entered.set()
        if self.release:
            await self.release.wait()

        async def operation(conn):
            if self.admission is not None:
                await self.admission.validate_admission_in_transaction(
                    conn,
                    request,
                    sender=sender,
                    origin=origin,
                    grant=grant,
                )
            previous = await conn.scalar(
                select(self.table.c.message).where(
                    self.table.c.request_key == request.request_key,
                )
            )
            if previous is not None:
                return AcceptedMessage(
                    message=MessageRecord.model_validate(previous), replayed=True
                )
            count = len((await conn.execute(select(self.table.c.request_key))).all())
            message = MessageRecord(
                id=f"message-{count + 1}",
                workspace_id=grant.workspace_id,
                conversation_id=request.conversation_id,
                topic_id=request.topic_id,
                seq=count + 1,
                request_key=request.request_key,
                sender=sender,
                origin=origin,
                content=request.content,
                audience=AudienceSnapshot(kind="none", membership_revision=1),
                output_audience=grant.output_audience,
                created_at=self.clock(),
                reply_to=request.reply_to,
            )
            await conn.execute(
                insert(self.table).values(
                    request_key=request.request_key,
                    message=message.model_dump(mode="json"),
                )
            )
            if self.publication:
                await self.publication.enqueue_in_transaction(conn, message)
            return AcceptedMessage(message=message)

        async def confirm():
            return None

        return await self.store.work_write(operation, confirm)


@pytest.fixture
async def env(tmp_path):
    # A registered test table lets the real store reopen and validate its full schema.
    table = Table(
        "test_channel_public_messages",
        metadata,
        Column("request_key", String, primary_key=True),
        Column("message", JSON),
    )
    clock, host = Clock(), Host()
    path = tmp_path / "app.sqlite"
    store = await SQLiteStore.open(path)
    acceptor = DurableAcceptor(store, table, clock)
    adapter = FakeChannelAdapter(tmp_path / "remote.sqlite")
    service = ChannelService(store, host, acceptor, {"fake": adapter}, clock=clock, max_chars=64)
    acceptor.publication = service.outbox
    value = {
        "store": store,
        "path": path,
        "table": table,
        "clock": clock,
        "host": host,
        "acceptor": acceptor,
        "adapter": adapter,
        "service": service,
        "tmp": tmp_path,
    }
    try:
        yield value
    finally:
        await value["store"].close()
        metadata.remove(table)


async def install(env, name="first", *, proactive=True):
    service = env["service"]
    features = {
        "group": "supported",
        "direct": "supported",
        "send": "supported",
        "receive_unmentioned": "supported",
        "receive_bot_mentions": "supported",
        "query_send": "supported",
        "idempotent_send": "supported",
        "proactive_send": "supported" if proactive else "unsupported",
    }
    record = await service.installations.create(
        LOCAL,
        InstallationCreate(
            request_key="create-" + name,
            id=name,
            workspace_id="local",
            provider="fake",
            tenant_id="tenant-" + name,
            account_id="bot-" + name,
            capabilities=ChannelCapabilities(installation_id=name, revision=1, features=features),
        ),
    )
    endpoint = ChannelEndpoint(installation_id=name, room_id="native-room", kind="group")
    binding = await service.installations.bind(
        LOCAL,
        EndpointCreate(
            request_key="bind-" + name,
            id="binding-" + name,
            endpoint=endpoint,
            conversation_id="room-one",
            visibility_revision=1,
            confirm_external_publication=True,
        ),
    )
    return record, binding


def incoming(name="first", key="one", *, author="person", kind="message", **changes):
    fields = dict(
        installation_id=name,
        event_id="event-" + key,
        kind=kind,
        endpoint=ChannelEndpoint(installation_id=name, room_id="native-room", kind="group"),
        author_id=author,
        author_kind="human",
        external_message_id="external-" + key,
        content=(TextBlock(text="background material"),),
        audience=AudienceRequest(),
    )
    fields.update(changes)
    return VerifiedChannelEvent.model_validate(fields)


async def public(env, key="outgoing", *, text="A result", reply_to=None):
    grant = GrantContext(
        grant_id="human-grant",
        revision=1,
        workspace_id="local",
        owner_id="local",
        principal=PrincipalRef(principal_id="local", generation=1),
        requester=ParticipantRef(kind="human", id="local"),
        output_audience=OutputAudience(
            conversation_id="room-one",
            visibility_revision=1,
            endpoint_binding_ids=("binding-first",),
        ),
    )
    return await env["acceptor"].accept(
        MessageRequest(
            request_key=key,
            conversation_id="room-one",
            content=(TextBlock(text=text),),
            reply_to=reply_to,
        ),
        sender=grant.requester,
        origin=MessageOrigin(source="krim"),
        grant=grant,
    )


async def rows(env, table):
    async def read(conn):
        return [dict(row) for row in (await conn.execute(select(table))).mappings()]

    return await env["store"].work_read(read)


async def test_installations_idempotency_owner_scope_and_restart(env):
    record, binding = await install(env)
    other = PrincipalContext("other", 1, (Membership(workspace_id="local"),))
    with pytest.raises(ServiceError, match="not_found"):
        await env["service"].installations.get(other, "first")
    assert binding.endpoint.thread_id is None
    await env["store"].close()
    env["store"] = await SQLiteStore.open(env["path"])
    restored = ChannelService(env["store"], env["host"], env["acceptor"], {}, clock=env["clock"])
    assert await restored.installations.get(LOCAL, "first") == record


async def test_transport_and_message_duplicates_do_not_reinvoke_acceptor(env):
    await install(env)
    inbox = env["service"].inbox
    receipt = await inbox.receive_verified(incoming())
    assert receipt.status == "pending" and env["acceptor"].calls == 0
    assert (await inbox.receive_verified(incoming())).replayed
    alias = incoming(event_id="another-delivery-id")
    assert (await inbox.receive_verified(alias)).id == receipt.id
    result = await inbox.run_once("worker")
    assert result.status == "accepted" and env["acceptor"].calls == 1
    assert len(await rows(env, env["table"])) == 1
    assert await rows(env, channel_outbox) == []  # no echo to the originating endpoint
    assert await inbox.run_once("worker") is None


async def test_business_duplicate_changed_content_conflicts(env):
    await install(env)
    await env["service"].inbox.receive_verified(incoming())
    with pytest.raises(ServiceError, match="key_conflict"):
        await env["service"].inbox.receive_verified(
            incoming(
                event_id="different-event",
                content=(TextBlock(text="changed body"),),
            )
        )


async def test_installations_namespace_events_users_and_rooms(env):
    await install(env, "first")
    await install(env, "second")
    inbox = env["service"].inbox
    one = await inbox.receive_verified(incoming("first"))
    two = await inbox.receive_verified(incoming("second"))
    assert one.id != two.id
    await inbox.run_once("worker")
    await inbox.run_once("worker")
    senders = [entry[0] for entry in env["host"].seen]
    assert {sender.installation_id for sender in senders} == {"first", "second"}


async def test_native_bot_identity_is_echo_before_any_send_ref(env):
    await install(env)
    inbox = env["service"].inbox
    receipt = await inbox.receive_verified(incoming(author="bot-first", author_kind="bot"))
    assert receipt.status == "ignored" and receipt.code == "self_echo"
    assert await inbox.run_once("worker") is None
    assert env["acceptor"].calls == 0


async def test_admission_recheck_blocks_revoked_installation_before_commit(env):
    await install(env)
    inbox = env["service"].inbox
    env["acceptor"].admission = inbox
    await inbox.receive_verified(incoming())
    await env["service"].installations.configure(
        LOCAL,
        "first",
        request_key="disable",
        expected_revision=1,
        active=False,
    )
    result = await inbox.run_once("worker")
    assert result.status == "failed" and env["acceptor"].calls == 0


async def test_edit_delete_and_unknown_bot_are_recorded_without_execution(env):
    await install(env)
    inbox = env["service"].inbox
    for key, kind in [("edit", "edit"), ("delete", "delete")]:
        assert (await inbox.receive_verified(incoming(key=key, kind=kind))).status == "ignored"
    assert (
        await inbox.receive_verified(incoming(key="bot", author_kind="bot"))
    ).status == "ignored"
    assert await inbox.run_once("worker") is None
    assert len(await rows(env, channel_inbox)) == 3


async def test_inbox_claim_epoch_recovery_and_idempotent_accept(env):
    await install(env)
    inbox = env["service"].inbox
    await inbox.receive_verified(incoming())
    first = await inbox.claim("first-worker", lease_seconds=1)
    env["clock"].now += 2
    second = await inbox.claim("second-worker", lease_seconds=30)
    assert second.epoch == first.epoch + 1
    with pytest.raises(ServiceError, match="revision_conflict"):
        await inbox.process(first)
    assert (await inbox.process(second)).status == "accepted"


async def test_installation_revoke_blocks_pending_inbound_and_outbound(env):
    await install(env)
    await public(env)
    inbox = env["service"].inbox
    await inbox.receive_verified(incoming())
    await env["service"].installations.configure(
        LOCAL,
        "first",
        request_key="disable",
        expected_revision=1,
        active=False,
    )
    assert (await inbox.run_once("worker")).status == "failed"
    assert await env["service"].outbox.run_once("worker") is None
    assert (await rows(env, channel_outbox))[0]["status"] == "cancelled"
    assert env["adapter"].count() == 0


async def test_identity_challenge_is_scoped_single_use_and_checks_generation(env):
    await install(env, "first")
    await install(env, "second")
    service = env["service"].identities
    challenge = await service.challenge(LOCAL, "first", "person")
    with pytest.raises(ServiceError, match="permission_denied"):
        await service.confirm_verified(incoming("second"), challenge.token)
    identity = await service.confirm_verified(incoming("first"), challenge.token)
    assert identity.principal_id == "local" and identity.sender.installation_id == "first"
    with pytest.raises(ServiceError, match="permission_denied"):
        await service.confirm_verified(incoming("first"), challenge.token)
    stale = await service.challenge(LOCAL, "first", "another")
    env["host"].generations["local"] = 2
    with pytest.raises(ServiceError, match="permission_denied"):
        await service.confirm_verified(incoming(author="another"), stale.token)
    assert challenge.token not in str(await rows(env, channel_inbox))


async def test_outbox_is_atomic_with_message_transaction_and_replay(env):
    await install(env)
    env["host"].publish_enabled = False
    with pytest.raises(ServiceError, match="permission_denied"):
        await public(env)
    assert await rows(env, env["table"]) == []
    assert await rows(env, channel_outbox) == []
    env["host"].publish_enabled = True
    one = await public(env)
    two = await public(env)
    assert two.replayed and one.message == two.message
    assert len(await rows(env, channel_outbox)) == 1


async def test_send_with_echo_before_receipt_does_not_reenter_collaboration(env):
    await install(env)
    env["adapter"].on_echo = env["service"].inbox.receive_verified
    await public(env)
    state = await env["service"].outbox.run_once("worker")
    assert state.state == "sent" and len(state.external_message_ids) == 1
    assert env["adapter"].count() == 1
    inbox = await rows(env, channel_inbox)
    assert len(inbox) == 1 and inbox[0]["code"] == "self_echo"
    assert await env["service"].inbox.run_once("worker") is None


async def test_lost_receipt_becomes_unknown_and_reconcile_never_resends(env):
    await install(env)
    env["adapter"].queue("lost_receipt")
    await public(env)
    outbox = env["service"].outbox
    result = await outbox.run_once("worker")
    assert result.state == "unknown" and env["adapter"].count() == 1
    assert await outbox.run_once("worker") is None
    assert len(env["adapter"].calls) == 1
    restored_adapter = FakeChannelAdapter(env["tmp"] / "remote.sqlite")
    outbox.adapters = {"fake": restored_adapter}
    resolved = await outbox.reconcile(result.id, "lookup")
    assert resolved.state == "sent" and restored_adapter.count() == 1
    assert restored_adapter.calls == [] and len(restored_adapter.lookups) == 1


async def test_rate_limit_is_persistent_and_uses_same_remote_idempotency_key(env):
    await install(env)
    env["adapter"].queue("rate_limit", "sent")
    await public(env)
    outbox = env["service"].outbox
    first = await outbox.run_once("worker")
    assert first.state == "retry_wait" and first.next_attempt_at == env["clock"].now + 5
    assert await outbox.run_once("worker") is None
    env["clock"].now += 5
    second = await outbox.run_once("worker")
    assert second.state == "sent" and second.attempt_number == 2
    assert env["adapter"].calls[0].idempotency_key == env["adapter"].calls[1].idempotency_key


async def test_pre_io_expiry_can_retry_but_started_expiry_is_unknown(env):
    await install(env)
    await public(env)
    outbox = env["service"].outbox
    first = await outbox.claim("one", lease_seconds=1)
    env["clock"].now += 2
    second = await outbox.claim("two", lease_seconds=1)
    assert second.epoch > first.epoch
    with pytest.raises(ServiceError, match="revision_conflict"):
        await outbox.send(first)
    await outbox._start_io(second)
    # Simulate process disappearing after the remote side effect but before settle.
    await env["adapter"].send(second.attempt)
    env["clock"].now += 2
    await outbox.recover()
    assert (await outbox.view(first.attempt.outbox_id)).state == "unknown"
    assert await outbox.claim("third") is None
    assert env["adapter"].count() == 1


async def test_multifile_projection_is_ordered_and_platform_all_is_not_generated(env):
    await install(env)
    await public(env, text="a" * 150)
    outbox = env["service"].outbox
    states = [await outbox.run_once("worker") for _ in range(3)]
    assert [state.part_index for state in states] == [0, 1, 2]
    assert [state.state for state in states] == ["sent", "sent", "sent"]
    assert env["adapter"].count() == 3
    assert [len(call.text) for call in env["adapter"].calls] == [64, 64, 22]


async def test_reply_window_comes_from_inbound_ref_and_expiry_prevents_send(env):
    await install(env, proactive=False)
    receipt = await env["service"].inbox.receive_verified(
        incoming(
            reply_expires_at=env["clock"].now + 10,
        )
    )
    accepted = await env["service"].inbox.run_once("worker")
    assert accepted.id == receipt.id
    await public(env, reply_to=accepted.message_id)
    env["clock"].now += 11
    result = await env["service"].outbox.run_once("worker")
    assert result.state == "failed" and env["adapter"].count() == 0


async def test_publication_rechecked_after_claim_before_io(env):
    await install(env)
    await public(env)
    outbox = env["service"].outbox
    claim = await outbox.claim("worker")
    env["host"].publish_enabled = False
    result = await outbox.send(claim)
    assert result.state == "failed" and env["adapter"].calls == []


async def test_cancelled_inflight_send_is_unknown_not_silently_retryable(env):
    await install(env)
    await public(env)
    env["adapter"].release = asyncio.Event()
    task = asyncio.create_task(env["service"].outbox.run_once("worker"))
    await env["adapter"].entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await rows(env, channel_outbox))[0]["status"] == "unknown"
    assert len(await rows(env, channel_attempts)) == 1
    assert await env["service"].outbox.run_once("next-worker") is None


async def test_origin_hook_rechecks_revocation_inside_acceptance_transaction(env):
    await install(env)
    inbox, acceptor = env["service"].inbox, env["acceptor"]
    acceptor.admission = inbox
    acceptor.entered, acceptor.release = asyncio.Event(), asyncio.Event()
    await inbox.receive_verified(incoming())
    task = asyncio.create_task(inbox.run_once("worker"))
    await acceptor.entered.wait()
    await env["service"].installations.configure(
        LOCAL,
        "first",
        request_key="revoke-between-checks",
        expected_revision=1,
        active=False,
    )
    acceptor.release.set()
    assert (await task).status == "failed"
    assert await rows(env, env["table"]) == []
    assert await rows(env, channel_outbox) == []


async def test_origin_hook_rejects_changed_grant_after_prepare(env):
    await install(env)
    inbox, acceptor = env["service"].inbox, env["acceptor"]
    acceptor.admission = inbox
    acceptor.entered, acceptor.release = asyncio.Event(), asyncio.Event()
    await inbox.receive_verified(incoming())
    task = asyncio.create_task(inbox.run_once("worker"))
    await acceptor.entered.wait()
    env["host"].grant_revision += 1
    acceptor.release.set()
    assert (await task).status == "failed"
    assert await rows(env, env["table"]) == []


async def test_same_outbound_claim_cannot_start_two_network_sends(env):
    await install(env)
    await public(env)
    outbox, adapter = env["service"].outbox, env["adapter"]
    adapter.release = asyncio.Event()
    claim = await outbox.claim("worker")
    first = asyncio.create_task(outbox.send(claim))
    await adapter.entered.wait()
    with pytest.raises(ServiceError, match="revision_conflict"):
        await outbox.send(claim)
    adapter.release.set()
    assert (await first).state == "sent"
    assert len(adapter.calls) == adapter.count() == 1


async def test_endpoint_publication_requires_explicit_consent_not_installer_ownership(env):
    _, binding = await install(env)
    request = EndpointCreate(
        request_key="unconfirmed",
        id="binding-extra",
        endpoint=binding.endpoint.model_copy(update={"room_id": "another-room"}),
        conversation_id="room-one",
        visibility_revision=2,
    )
    with pytest.raises(ServiceError, match="permission_denied"):
        await env["service"].installations.bind(LOCAL, request)
    assert len(await rows(env, channel_endpoint_bindings)) == 1


async def test_endpoint_rotation_and_binding_rollback_together_and_replay_rotates_once(env):
    _, binding = await install(env)
    # A durable visibility record models the exact transaction contract of
    # S1.rotate_visibility_in_transaction. C0/S6 combines the real repository.
    visibility = Table(
        "test_channel_visibility",
        metadata,
        Column("id", String, primary_key=True),
        Column("revision", Integer, nullable=False),
    )
    host = env["host"]
    failure = {"after_rotate": True}
    try:

        async def setup(conn):
            await conn.run_sync(lambda sync: visibility.create(sync))
            await conn.execute(insert(visibility).values(id="room-one", revision=1))
            return True

        async def uncertain():
            return None

        await env["store"].work_write(setup, uncertain)

        async def manage(actor, installation, request, *, connection, replay=False):
            await host.principal(actor, connection=connection)
            current = await connection.scalar(
                select(visibility.c.revision).where(
                    visibility.c.id == request.conversation_id,
                )
            )
            if actor.principal_id != "local" or not request.confirm_external_publication:
                raise ServiceError("permission_denied", 403)
            if replay:
                if current != request.visibility_revision:
                    raise ServiceError("revision_conflict", 409)
                return
            if current + 1 != request.visibility_revision:
                raise ServiceError("revision_conflict", 409)
            await connection.execute(
                update(visibility)
                .where(
                    visibility.c.id == request.conversation_id,
                )
                .values(revision=request.visibility_revision)
            )
            if failure["after_rotate"]:
                raise ServiceError("permission_denied", 403)

        host.manage_endpoint = manage
        request = EndpointCreate(
            request_key="atomic-bind",
            id="binding-atomic",
            endpoint=binding.endpoint.model_copy(update={"room_id": "atomic-room"}),
            conversation_id="room-one",
            visibility_revision=2,
            confirm_external_publication=True,
        )
        with pytest.raises(ServiceError, match="permission_denied"):
            await env["service"].installations.bind(LOCAL, request)
        assert (await rows(env, visibility))[0]["revision"] == 1
        assert len(await rows(env, channel_endpoint_bindings)) == 1
        failure["after_rotate"] = False
        first = await env["service"].installations.bind(LOCAL, request)
        again = await env["service"].installations.bind(LOCAL, request)
        assert first == again and first.visibility_revision == 2
        assert (await rows(env, visibility))[0]["revision"] == 2
        assert len(await rows(env, channel_endpoint_bindings)) == 2
    finally:

        async def cleanup(conn):
            await conn.run_sync(lambda sync: visibility.drop(sync))
            return True

        await env["store"].work_write(cleanup, uncertain)
        metadata.remove(visibility)


async def test_unbind_rotates_current_visibility_and_rolls_back_with_binding(env):
    _, binding = await install(env)
    visibility = Table(
        "test_channel_unbind_visibility",
        metadata,
        Column("id", String, primary_key=True),
        Column("revision", Integer, nullable=False),
    )
    host = env["host"]
    state = {"fail_after_rotate": True, "calls": 0}

    async def uncertain():
        return None

    try:

        async def setup(conn):
            await conn.run_sync(lambda sync: visibility.create(sync))
            # Current group visibility may advance after the binding was added.
            await conn.execute(insert(visibility).values(id="room-one", revision=7))
            return True

        await env["store"].work_write(setup, uncertain)

        async def unmanage(actor, installation, target, *, connection):
            await host.principal(actor, connection=connection)
            assert target.id == binding.id and target.visibility_revision == 1
            state["calls"] += 1
            current = await connection.scalar(
                select(visibility.c.revision).where(
                    visibility.c.id == target.conversation_id,
                )
            )
            await connection.execute(
                update(visibility)
                .where(
                    visibility.c.id == target.conversation_id,
                )
                .values(revision=current + 1)
            )
            if state["fail_after_rotate"]:
                raise ServiceError("permission_denied", 403)

        host.unmanage_endpoint = unmanage
        with pytest.raises(ServiceError, match="permission_denied"):
            await env["service"].installations.unbind(LOCAL, binding.id, expected_revision=1)
        assert (await rows(env, visibility))[0]["revision"] == 7
        assert (await rows(env, channel_endpoint_bindings))[0]["active"] == 1
        state["fail_after_rotate"] = False
        await env["service"].installations.unbind(LOCAL, binding.id, expected_revision=1)
        assert (await rows(env, visibility))[0]["revision"] == 8
        after = (await rows(env, channel_endpoint_bindings))[0]
        assert after["active"] == 0 and after["revision"] == 2
        assert state["calls"] == 2
        with pytest.raises(ServiceError, match="not_found"):
            await env["service"].installations.unbind(LOCAL, binding.id, expected_revision=1)
        assert state["calls"] == 2
    finally:

        async def cleanup(conn):
            await conn.run_sync(lambda sync: visibility.drop(sync))
            return True

        await env["store"].work_write(cleanup, uncertain)
        metadata.remove(visibility)


async def test_installation_pause_does_not_pretend_to_revoke_reader_boundary(env):
    _, binding = await install(env)
    calls = []

    async def unmanage(actor, installation, target, *, connection):
        calls.append(target.id)
        await env["host"].principal(actor, connection=connection)

    env["host"].unmanage_endpoint = unmanage
    await env["service"].installations.configure(
        LOCAL,
        "first",
        request_key="pause-transport",
        expected_revision=1,
        active=False,
    )
    assert calls == []
    assert (await rows(env, channel_endpoint_bindings))[0]["active"] == 1
    # Unbinding a paused installation still uses the reader revocation hook.
    await env["service"].installations.unbind(LOCAL, binding.id, expected_revision=1)
    assert calls == [binding.id]


async def refresh_binding(
    env, *, expected_binding=1, expected_visibility=1, new_visibility=2, fail=False
):
    async def operation(conn):
        result = await env["service"].installations.refresh_visibility_in_transaction(
            conn,
            "binding-first",
            expected_binding_revision=expected_binding,
            expected_visibility_revision=expected_visibility,
            new_visibility_revision=new_visibility,
        )
        if fail:
            raise ServiceError("permission_denied", 403)
        return result

    async def uncertain():
        return None

    return await env["store"].work_write(operation, uncertain)


async def test_visibility_refresh_cas_and_caller_failure_rolls_back_fencing(env):
    await install(env)
    await public(env)
    receipt = await env["service"].inbox.receive_verified(incoming())
    before = (await rows(env, channel_endpoint_bindings))[0]
    with pytest.raises(ServiceError, match="permission_denied"):
        await refresh_binding(env, new_visibility=5, fail=True)
    assert (await rows(env, channel_endpoint_bindings))[0] == before
    assert (await rows(env, channel_outbox))[0]["status"] == "pending"
    assert (await rows(env, channel_inbox))[0]["status"] == "pending"
    result = await refresh_binding(env, new_visibility=5)
    assert result.revision == 2 and result.visibility_revision == 5
    assert (await rows(env, channel_outbox))[0]["status"] == "cancelled"
    inbox = (await rows(env, channel_inbox))[0]
    assert inbox["id"] == receipt.id and inbox["status"] == "failed"
    assert inbox["code"] == "context_binding_changed"
    with pytest.raises(ServiceError, match="revision_conflict"):
        await refresh_binding(env, new_visibility=5)
    with pytest.raises(ServiceError, match="invalid_input"):
        await refresh_binding(env, expected_binding=2, expected_visibility=5, new_visibility=5)


async def test_visibility_refresh_fences_old_inbox_claim_and_accepts_new_events(env):
    await install(env, "first")
    await install(env, "second")
    inbox = env["service"].inbox
    await inbox.receive_verified(incoming("first", key="old"))
    claim = await inbox.claim("worker")
    assert claim.event.installation_id == "first"
    await inbox.receive_verified(incoming("second", key="other"))
    await refresh_binding(env)
    with pytest.raises(ServiceError, match="revision_conflict"):
        await inbox.process(claim)
    other = await inbox.run_once("worker")
    assert other.status == "accepted"
    await inbox.receive_verified(incoming("first", key="fresh"))
    fresh = await inbox.run_once("worker")
    assert fresh.status == "accepted"
    messages = await rows(env, env["table"])
    scopes = {item["message"]["output_audience"]["visibility_revision"] for item in messages}
    assert scopes == {1, 2}


async def test_visibility_refresh_fences_started_and_unstarted_output_without_resend(env):
    await install(env)
    await public(env, key="started")
    outbox = env["service"].outbox
    started = await outbox.claim("old-worker")
    await outbox._start_io(started)
    receipt = await env["adapter"].send(started.attempt)
    await public(env, key="not-started")
    await refresh_binding(env)
    states = {row["message_id"]: row["status"] for row in await rows(env, channel_outbox)}
    assert states[started.attempt.message_id] == "unknown"
    assert set(states.values()) == {"unknown", "cancelled"}
    with pytest.raises(ServiceError, match="revision_conflict"):
        await outbox.settle(started, receipt)
    assert await outbox.run_once("new-worker") is None
    assert env["adapter"].count() == 1


async def test_visibility_refresh_cancels_claim_before_network_io(env):
    await install(env)
    await public(env)
    outbox = env["service"].outbox
    claim = await outbox.claim("old-worker")
    await refresh_binding(env)
    with pytest.raises(ServiceError, match="revision_conflict"):
        await outbox.send(claim)
    assert (await outbox.view(claim.attempt.outbox_id)).state == "cancelled"
    assert env["adapter"].calls == []
