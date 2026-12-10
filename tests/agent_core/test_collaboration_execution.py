"""S3 uses real domain/storage/Session/Run services with offline model fixtures."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, insert, select

from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
    TextBlock,
    TurnLaunch,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.collaboration.execution import ExecutionService
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import execution_segments, execution_threads
from krim_agent.storage.collaboration_models import collab_deliveries, collab_messages
from krim_agent.storage.models import turns
from tests.support.fake_provider import FakeProvider


async def install(app):
    """Use production assembly; pause only its empty dispatcher for determinism."""
    assert app.collaboration is not None
    service = app.collaboration.execution
    assert isinstance(service, ExecutionService)
    assert not service.closed and not service.tasks
    async with service._lifecycle:
        worker = service._worker
        assert worker is not None
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        service._worker = None
    assert app.collaboration.execution is service
    assert app.collaboration.messages.agent_origin_admission is not None
    host = app.service.session_tool_host
    assert host is not None and callable(host.authorize_scope)
    assert host._scope_authorizer_transaction is not None
    assert host._scope_authorizer_transaction[0] is host.authorize_scope
    assert callable(host.model_ready_in_transaction)
    assert app.store.turn_role_prompt == service.role_prompt_in_transaction
    return service


@pytest.mark.parametrize("route", ("peer", "action", "action-denied", "peer-denied"))
async def test_host_scope_authorizer_routes_and_preserves_denial(
    tmp_path: Path, monkeypatch, route,
):
    from krim_agent.tools.session import SessionToolScope

    app = await open_application(
        tmp_path / "authorizer.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        service = await install(app)
        checked = Mock()
        scope = SessionToolScope(
            actor=LOCAL, workspace_id="local", session_id="session", turn_id="turn",
            run_id="run", check=checked,
        )
        calls = []

        async def action(conn, current):
            calls.append(("action", conn, current))
            if route == "action-denied":
                raise ServiceError("permission_denied", 403)
            return route == "action"

        async def peer(conn, current):
            calls.append(("peer", conn, current))
            if route == "peer-denied":
                raise ServiceError("permission_denied", 403)
            return True

        monkeypatch.setattr(
            app.collaboration.workspace_actions, "authorize_scope_in_transaction", action,
        )
        monkeypatch.setattr(service, "authorize_scope_in_transaction", peer)
        host = app.service.session_tool_host
        if route.endswith("-denied"):
            with pytest.raises(ServiceError, match="permission_denied"):
                await host.authorize_scope(scope)
            checked.assert_not_called()
        else:
            await host.authorize_scope(scope)
            checked.assert_called_once_with()
        expected = ["action"] if route in {"action", "action-denied"} else ["action", "peer"]
        assert [item[0] for item in calls] == expected
        assert all(item[1] is calls[0][1] and item[2] is scope for item in calls)

        # The transaction hook must route identically without opening another transaction.
        calls.clear()
        checked.reset_mock()
        transactional = host._scope_authorizer_transaction[1]
        if route.endswith("-denied"):
            with pytest.raises(ServiceError, match="permission_denied"):
                await app.store.work_read(lambda conn: transactional(conn, scope))
        else:
            assert await app.store.work_read(lambda conn: transactional(conn, scope)) is True
        assert [item[0] for item in calls] == expected
        assert all(item[1] is calls[0][1] and item[2] is scope for item in calls)
    finally:
        await app.close()


@pytest.mark.parametrize("action_denied", (False, True))
async def test_host_model_ready_checks_action_before_peer(
    tmp_path: Path, monkeypatch, action_denied,
):
    from krim_agent.tools.session import SessionToolScope

    app = await open_application(
        tmp_path / "model-ready.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        service = await install(app)
        scope = SessionToolScope(
            actor=LOCAL, workspace_id="local", session_id="session", turn_id="turn", run_id="run",
        )
        action = AsyncMock(
            side_effect=ServiceError("permission_denied", 403) if action_denied else None,
        )
        peer = AsyncMock()
        monkeypatch.setattr(
            app.collaboration.workspace_actions, "authorize_model_ready_in_transaction", action,
        )
        monkeypatch.setattr(service, "authorize_model_ready_in_transaction", peer)
        ready = app.service.session_tool_host.model_ready_in_transaction
        if action_denied:
            with pytest.raises(ServiceError, match="permission_denied"):
                await app.store.work_read(lambda conn: ready(conn, scope))
            peer.assert_not_awaited()
        else:
            await app.store.work_read(lambda conn: ready(conn, scope))
            peer.assert_awaited_once_with(*action.await_args.args)
        action.assert_awaited_once()
        assert action.await_args.args[1] is scope
    finally:
        await app.close()


async def seed(app, *, names=("alpha", "beta"), tools=None, may_delegate=False):
    c = app.collaboration
    for name in names:
        await c.agents.create(
            LOCAL, "local", AgentConfiguration(
                name=name, role_prompt="Role " + name,
                tools=tools, may_delegate=may_delegate,
            ), agent_id=name,
        )
    await c.conversations.create(
        LOCAL, "local", ConversationCreate(
            title="Peers", participants=tuple(ParticipantRef(kind="agent", id=name)
                                               for name in names),
        ), conversation_id="room",
    )
    return await c.resolve_human_grant(LOCAL, "local", "room", "message")


async def send(app, grant, key="input", *, targets=("alpha", "beta"), text="Inspect this."):
    return await app.collaboration.messages.accept(
        MessageRequest(
            request_key=key, conversation_id="room", content=(TextBlock(text=text),),
            audience=AudienceRequest(kind="agents", agent_ids=targets),
        ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


async def deliveries(app):
    async def read(conn):
        return list((await conn.execute(select(collab_deliveries))).mappings())
    return await app.store.work_read(read)


async def wait_terminal(app, service, *, count=2):
    async with asyncio.timeout(20):
        while True:
            rows = await deliveries(app)
            if len(rows) == count and all(row["status"] in {"completed", "failed", "cancelled"}
                                          for row in rows):
                await asyncio.sleep(0.1)
                return rows
            await service.run_once()
            await asyncio.sleep(0.02)


async def test_two_peers_use_distinct_sessions_runs_and_ordinary_replies(tmp_path: Path):
    app = await open_application(
        tmp_path / "peers.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app)
        accepted = await send(app, grant)
        replay = await send(app, grant)
        assert replay.replayed and replay.message.id == accepted.message.id
        rows = await wait_terminal(app, service)
        assert [row["status"] for row in rows] == ["completed", "completed"], rows
        assert len({row["launch"]["session_id"] for row in rows}) == 2
        assert len({row["launch"]["turn_id"] for row in rows}) == 2
        runs = [await session_sql.get_turn(app.store, row["launch"]["turn_id"]) for row in rows]
        assert len({turn.run_id for turn in runs}) == 2
        assert all(turn.status == "completed" for turn in runs)
        history = await app.collaboration.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert len(history) == 3
        assert {msg.sender.id for msg in history[1:]} == {"alpha", "beta"}
        assert all(msg.audience.agent_ids == () for msg in history[1:])
        assert len(await deliveries(app)) == 2
        for row in rows:
            reply = next(msg for msg in history if msg.id == row["reply_message_id"])
            assert reply.origin.source_run_id in {turn.run_id for turn in runs}
        assert service.failure is None
    finally:
        await app.close()
        assert service.closed


async def test_bind_replay_and_expired_claim_reuse_original_turn(tmp_path: Path):
    app = await open_application(
        tmp_path / "replay.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        claim = await service.deliveries.claim("one", now=time.time(), lease_seconds=30)
        first = await service.bind(claim)
        again = await service.bind(claim)
        assert again.turn_id == first.turn_id
        renewed = await service.deliveries.claim("two", now=claim.expires_at + 1, lease_seconds=60)
        recovered = await service.bind(renewed)
        assert recovered.turn_id == first.turn_id and recovered.session_id == first.session_id
        async def count(conn):
            return await conn.scalar(select(func.count()).select_from(turns))
        assert await app.store.work_read(count) == 1
        with pytest.raises(ServiceError, match="revision_conflict"):
            await service.bind(claim)
    finally:
        await app.close()
        assert service.closed


async def test_slow_preparation_renews_delivery_and_thread_without_loosening_claims(
    tmp_path: Path, monkeypatch,
):
    app = await open_application(
        tmp_path / "preparation-lease.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(
            enabled=True, delivery_lease_seconds=1,
        ),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        claim = await service.deliveries.claim("worker", now=time.time(), lease_seconds=1)

        async def reserve(conn):
            await conn.execute(insert(execution_threads).values(
                id="lease-thread", conversation_id="room", agent_id="alpha", topic_key="",
                generation=1, preparing_delivery_id=claim.delivery.id,
                preparing_epoch=claim.epoch, preparing_until=claim.expires_at,
            ))

        await app.store.work_write(reserve, lambda: asyncio.sleep(0, result=None))

        async def slow(_claim, *, continuation=False):
            await asyncio.sleep(2.4)
            current = await app.store.work_read(lambda conn: service._binding_claim(conn, _claim))
            until = await app.store.work_read(lambda conn: conn.scalar(select(
                execution_threads.c.preparing_until,
            ).where(execution_threads.c.id == "lease-thread")))
            assert current.epoch == claim.epoch and current.expires_at > time.time()
            assert until == current.expires_at
            assert await service.deliveries.claim(
                "other", now=time.time(), lease_seconds=1,
            ) is None
            return TurnLaunch(delivery_id=claim.delivery.id, agent_thread_id="lease-thread",
                              context_segment_id="segment", session_id="session", turn_id="turn")

        monkeypatch.setattr(service, "_bind", slow)
        launch = await asyncio.wait_for(service.bind(claim), 6)
        assert launch.delivery_id == claim.delivery.id
        with pytest.raises(ServiceError, match="revision_conflict"):
            await service.deliveries.finish(claim, "completed")
        current = await app.store.work_read(lambda conn: service._binding_claim(conn, claim))
        await service.deliveries.finish(current, "completed")
    finally:
        await app.close()


async def test_preparation_lease_loss_cancels_and_joins_inflight_preparation(
    tmp_path: Path, monkeypatch,
):
    app = await open_application(
        tmp_path / "lost-preparation-lease.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(
            enabled=True, delivery_lease_seconds=1,
        ),
    )
    service = await install(app)
    started, cleaned = asyncio.Event(), asyncio.Event()
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        claim = await service.deliveries.claim("worker", now=time.time(), lease_seconds=1)

        async def blocked(_claim, *, continuation=False):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.05)
                cleaned.set()

        monkeypatch.setattr(service, "_bind", blocked)
        operation = asyncio.create_task(service.bind(claim))
        await started.wait()
        await service.deliveries.release(claim)
        with pytest.raises(ServiceError, match="revision_conflict"):
            await asyncio.wait_for(operation, 4)
        assert cleaned.is_set()
        row = (await deliveries(app))[0]
        assert row["status"] == "queued" and row["worker_id"] is None
    finally:
        await app.close()


async def test_forged_agent_origin_rejected_without_live_producer(tmp_path: Path):
    app = await open_application(
        tmp_path / "forgery.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        rows = await wait_terminal(app, service, count=1)
        turn = await session_sql.get_turn(app.store, rows[0]["launch"]["turn_id"])
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.collaboration.messages.accept(
                MessageRequest(request_key="forged", conversation_id="room",
                               content=(TextBlock(text="fake"),)),
                sender=ParticipantRef(kind="agent", id="alpha"),
                origin=MessageOrigin(source="agent", source_run_id=turn.run_id), grant=grant,
            )
        async def count(conn):
            return await conn.scalar(select(func.count()).select_from(collab_messages))
        assert await app.store.work_read(count) == 2
    finally:
        await app.close()
        assert service.closed


async def test_authority_change_creates_new_segment_and_session(tmp_path: Path):
    app = await open_application(
        tmp_path / "segments.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        first = (await wait_terminal(app, service, count=1))[0]
        narrowed = grant.model_copy(update={"revision": grant.revision + 1, "tools": ()})
        async def change(conn):
            await app.collaboration.repository.put_grant_in_transaction(conn, narrowed)
            return True
        await app.store.work_write(change, lambda: asyncio.sleep(0, result=True))
        await send(app, narrowed, key="second", targets=("alpha",))
        rows = await wait_terminal(app, service, count=2)
        second = next(row for row in rows if row["id"] != first["id"])
        assert second["status"] == "completed", rows
        assert second["launch"]["session_id"] != first["launch"]["session_id"]
        assert second["launch"]["context_segment_id"] != first["launch"]["context_segment_id"]
        async def count(conn):
            return await conn.scalar(select(func.count()).select_from(execution_segments))
        assert await app.store.work_read(count) == 2
    finally:
        await app.close()
        assert service.closed


async def test_stop_one_peer_cancels_its_real_descendants_only(tmp_path: Path):
    import json

    from krim_agent.providers.types import ModelText, ModelToolCall
    from krim_agent.storage.subagent_models import subagent_child_runs
    from krim_agent.subagents.configuration import (
        SubagentProfileConfiguration,
        SubagentsConfiguration,
    )
    from tests.agent_core.test_subagent_collaboration import Scripted, Step

    entered = {name: asyncio.Event() for name in ("alpha", "beta")}
    release = {name: asyncio.Event() for name in ("alpha", "beta")}
    spawned = set()

    def root_route(history, index):
        original = next(msg.content for msg in history if msg.role == "user"
                        and "addressed_message_id" in msg.content)
        envelope = json.loads(original.partition(chr(10))[2])
        addressed = next(msg for msg in envelope["messages"]
                         if msg["id"] == envelope["addressed_message_id"])
        name = "alpha" if addressed["content"][0]["text"] == "task-alpha" else "beta"
        if name not in spawned:
            spawned.add(name)
            return Step(deltas=(ModelToolCall(
                id="spawn-" + name, name="spawn_agent",
                arguments={"task": "child-" + name, "profile": "worker"},
            ),))
        return Step(deltas=(ModelText(text="peer " + name + " done"),))

    class Worker:
        async def stream(self, history, tools):
            name = "alpha" if "child-alpha" in str(history) else "beta"
            entered[name].set()
            async with asyncio.timeout(60):
                await release[name].wait()
            yield ModelText(text="result-" + name)

        async def close(self):
            pass

    app = await open_application(
        tmp_path / "stop.sqlite", provider=Scripted(route=root_route),
        subagent_configuration=SubagentsConfiguration(
            enabled=True, profiles={"worker": SubagentProfileConfiguration(model="worker")},
            default_profile="worker",
        ), model_routes={"worker": Worker()},
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, may_delegate=True)
        one = await send(app, grant, "alpha-task", targets=("alpha",), text="task-alpha")
        two = await send(app, grant, "beta-task", targets=("beta",), text="task-beta")
        await service.start()
        async with asyncio.timeout(45):
            await asyncio.gather(*(event.wait() for event in entered.values()))
        rows = {row["target_agent_id"]: row for row in await deliveries(app)}
        async def children(conn):
            return list((await conn.execute(select(subagent_child_runs))).mappings())
        mappings = await app.store.work_read(children)
        assert len(mappings) == 2
        assert len({row["tree_id"] for row in mappings}) == 2
        alpha_turn = rows["alpha"]["launch"]["turn_id"]
        beta_turn = rows["beta"]["launch"]["turn_id"]
        alpha_child = next(row["run_id"] for row in mappings
                           if row["owner_turn_id"] == alpha_turn)
        beta_child = next(row["run_id"] for row in mappings
                          if row["owner_turn_id"] == beta_turn)
        await service.stop_delivery(grant, one.deliveries[0].id)
        assert (await app.service.get(alpha_child)).status in {"aborted", "interrupted"}
        assert (await app.service.get(beta_child)).status == "running"
        beta_root = await session_sql.get_turn(app.store, beta_turn)
        assert (await app.service.get(beta_root.run_id)).status == "running"
        release["beta"].set()
        terminal = await wait_terminal(app, service)
        beta = next(row for row in terminal if row["id"] == two.deliveries[0].id)
        assert beta["status"] == "completed"
        alpha = next(row for row in terminal if row["id"] == one.deliveries[0].id)
        assert alpha["status"] == "cancelled" and alpha["reply_message_id"] is None
        assert (await app.service.get(beta_child)).status == "completed"
    finally:
        for event in release.values():
            event.set()
        await app.close()
        assert service.closed


async def test_turn_and_delivery_binding_rollback_together(tmp_path: Path, monkeypatch):
    app = await open_application(
        tmp_path / "atomic.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        claim = await service.deliveries.claim("atomic", now=time.time(), lease_seconds=60)
        original = service.deliveries.bind_launch_in_transaction
        async def fail(conn, owned, launch):
            await original(conn, owned, launch)
            raise ServiceError("revision_conflict")
        monkeypatch.setattr(service.deliveries, "bind_launch_in_transaction", fail)
        with pytest.raises(ServiceError, match="revision_conflict"):
            await service.bind(claim)
        from krim_agent.storage.collaboration_execution_models import execution_deliveries
        async def facts(conn):
            return (await conn.scalar(select(func.count()).select_from(turns)),
                    await conn.scalar(select(func.count()).select_from(execution_deliveries)))
        assert await app.store.work_read(facts) == (0, 0)
        assert await service.deliveries.launch(claim.delivery.id) is None
        monkeypatch.setattr(service.deliveries, "bind_launch_in_transaction", original)
        launch = await service.bind(claim)
        assert launch.delivery_id == claim.delivery.id
    finally:
        await app.close()
        assert service.closed


async def test_stale_supervisor_cannot_cancel_current_epoch(tmp_path: Path):
    app = await open_application(
        tmp_path / "epochs.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        old = await service.deliveries.claim("old", now=time.time(), lease_seconds=60)
        await service.bind(old)
        new = await service.deliveries.claim("new", now=old.expires_at + 1, lease_seconds=120)
        await service.bind(new)
        await service._supervise(old)
        row = (await deliveries(app))[0]
        assert row["status"] == "running" and row["epoch"] == new.epoch
        assert row["worker_id"] == "new"
        await service._check_owned(new)
    finally:
        await app.close()
        assert service.closed


async def test_recover_terminal_mapping_does_not_run_model_again(tmp_path: Path):
    from sqlalchemy import update

    from krim_agent.storage.collaboration_execution_models import execution_deliveries

    provider = FakeProvider()
    app = await open_application(
        tmp_path / "recover.sqlite", provider=provider,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        row = (await wait_terminal(app, service, count=1))[0]
        calls = provider.calls
        async def gap(conn):
            await conn.execute(update(execution_deliveries).values(status="active"))
            return True
        await app.store.work_write(gap, lambda: asyncio.sleep(0, result=None))
        await service.recover()
        async def status(conn):
            return await conn.scalar(select(execution_deliveries.c.status).where(
                execution_deliveries.c.delivery_id == row["id"],
            ))
        assert await app.store.work_read(status) == "completed"
        assert provider.calls == calls
    finally:
        await app.close()
        assert service.closed


async def test_cancelled_fact_stops_live_run_without_manual_stop_api(tmp_path: Path):
    from krim_agent.providers.types import ModelText

    entered, release = asyncio.Event(), asyncio.Event()
    class Gated:
        async def stream(self, history, tools):
            entered.set()
            await release.wait()
            yield ModelText(text="too late")
        async def close(self):
            pass
    app = await open_application(
        tmp_path / "cancel-fact.sqlite", provider=Gated(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        accepted = await send(app, grant, targets=("alpha",))
        await service.start()
        async with asyncio.timeout(30):
            await entered.wait()
        row = (await deliveries(app))[0]
        turn = await session_sql.get_turn(app.store, row["launch"]["turn_id"])
        await service.deliveries.cancel(grant, accepted.deliveries[0].id)
        async with asyncio.timeout(20):
            await app.service.wait(turn.run_id)
        assert (await app.service.get(turn.run_id)).status == "aborted"
        assert (await deliveries(app))[0]["reply_message_id"] is None
    finally:
        release.set()
        await app.close()
        assert service.closed


async def test_publication_proof_uses_exact_frozen_message_and_current_source_grant(tmp_path: Path):
    from krim_agent.collaboration.contracts import GrantContext, MessageRecord
    from krim_agent.storage.collaboration_execution_models import execution_deliveries
    from krim_agent.storage.collaboration_models import collab_grants

    app = await open_application(
        tmp_path / "publish-proof.sqlite", provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",))
        await send(app, grant, targets=("alpha",))
        row = (await wait_terminal(app, service, count=1))[0]
        async def check(conn):
            message = MessageRecord.model_validate(await conn.scalar(select(collab_messages.c.body)
                .where(collab_messages.c.id == row["reply_message_id"])))
            execution = (await conn.execute(select(execution_deliveries))).mappings().one()
            issued = execution["agent_grant"]["grant_id"]
            persisted = GrantContext.model_validate(await conn.scalar(
                select(collab_grants.c.context).where(collab_grants.c.id == issued),
            ))
            assert persisted.parent_run_id is None
            resolved = await service.publication_grant_in_transaction(conn, message)
            assert resolved == persisted
            await service.validate_publication_in_transaction(conn, message, persisted)
            with pytest.raises(ServiceError, match="permission_denied"):
                await service.validate_publication_in_transaction(
                    conn, message.model_copy(update={"content": (TextBlock(text="altered"),)}),
                    persisted,
                )
            return message, persisted
        message, persisted = await app.store.work_read(check)
        async def revoke(conn):
            await app.collaboration.repository.revoke_grant_in_transaction(
                conn, grant.grant_id, expected_revision=grant.revision,
            )
            return True
        await app.store.work_write(revoke, lambda: asyncio.sleep(0, result=None))
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.store.work_read(lambda conn: service.validate_publication_in_transaction(
                conn, message, persisted,
            ))
    finally:
        await app.close()
        assert service.closed


async def test_frozen_role_is_system_input_and_tool_ceiling_is_enforced(tmp_path: Path):
    from krim_agent.providers.types import ModelToolCall
    from tests.agent_core.test_subagent_collaboration import (
        Probe,
        allow_read_probe,
        probe_registry,
    )
    from tests.agent_core.test_subagent_service_integration import Scripted

    probe = Probe()
    provider = Scripted([ModelToolCall(
        id="forbidden", name="read_probe", arguments={"path": "fixture"},
    )])
    app = await open_application(
        tmp_path / "role-tools.sqlite", provider=provider,
        registry=probe_registry(probe, {}, asyncio.Event()), policy=allow_read_probe,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        grant = await seed(app, names=("alpha",), tools=())
        await send(app, grant, targets=("alpha",))
        row = (await wait_terminal(app, service, count=1))[0]
        turn = await session_sql.get_turn(app.store, row["launch"]["turn_id"])
        assert any(message.role == "system" and "Role alpha" in message.content
                   for message in provider.histories[0])
        events = await app.service.events(turn.run_id)
        assert not any(event.kind == "tool_start" for event in events)
        assert not probe.executed.is_set()
        assert row["status"] in {"failed", "cancelled"}
    finally:
        await app.close()
        assert service.closed


async def test_same_peer_backlog_does_not_consume_other_peer_slots(tmp_path: Path):
    import json

    from krim_agent.providers.types import ModelText
    from krim_agent.storage.collaboration_execution_models import execution_deliveries

    entered = {name: asyncio.Event() for name in ("alpha", "beta")}
    release = asyncio.Event()
    class Gated:
        async def stream(self, history, tools):
            original = next(msg.content for msg in history if msg.role == "user"
                            and "addressed_message_id" in msg.content)
            envelope = json.loads(original.partition(chr(10))[2])
            addressed = next(msg for msg in envelope["messages"]
                             if msg["id"] == envelope["addressed_message_id"])
            name = addressed["audience"]["agent_ids"][0]
            entered[name].set()
            await release.wait()
            yield ModelText(text="done " + name)
        async def close(self):
            pass
    app = await open_application(
        tmp_path / "fairness.sqlite", provider=Gated(),
        collaboration_configuration=CollaborationConfiguration(
            enabled=True, max_active_deliveries=2,
        ),
    )
    service = await install(app)
    try:
        grant = await seed(app)
        for index in range(3):
            await send(app, grant, key="alpha-" + str(index), targets=("alpha",))
        await send(app, grant, key="beta", targets=("beta",))
        await service.start()
        async with asyncio.timeout(45):
            await asyncio.gather(*(event.wait() for event in entered.values()))
        async def count(conn):
            return await conn.scalar(select(func.count()).select_from(execution_deliveries)
                                     .where(execution_deliveries.c.status == "active"))
        assert await app.store.work_read(count) == 2
        rows = await deliveries(app)
        assert sum(row["launch"] is not None for row in rows
                   if row["target_agent_id"] == "alpha") == 1
    finally:
        release.set()
        await app.close()
        assert service.closed


async def test_collab_send_bundle_uses_real_session_scope_and_no_implicit_wakeup(tmp_path: Path):
    from krim_agent.collaboration.tools import COLLABORATION_CAPABILITIES
    from krim_agent.providers.types import ModelToolCall
    from krim_agent.sessions.types import SessionCreate, TurnRequest
    from krim_agent.tools.session import SESSION_CAPABILITIES
    from tests.agent_core.test_subagent_service_integration import Scripted, settle

    provider = Scripted([ModelToolCall(
        id="send", name="collab_send", arguments={
            "request_key": "tool-send", "conversation_id": "room", "text": "@alpha only text",
        },
    )])
    app = await open_application(
        tmp_path / "bundle.sqlite", provider=provider,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        registry = app.service.bindings["target-http"].loop.executor.registry
        specs = [spec for spec, _ in registry._frozen]
        collab = [spec for spec in specs if spec.name in COLLABORATION_CAPABILITIES]
        assert len(collab) == len(COLLABORATION_CAPABILITIES)
        assert {spec.name for spec in collab} == set(COLLABORATION_CAPABILITIES)
        assert all(spec.name.startswith("collab_") for spec in collab)
        assert all(SESSION_CAPABILITIES[spec.name] == spec.capability for spec in collab)
        assert not {"spawn_agent", "send_message", "list_agents"} & {spec.name for spec in collab}
        await seed(app, names=("alpha",))
        session = await app.sessions.create(LOCAL, "local", SessionCreate(request_key="code"))
        turn = await app.sessions.submit(LOCAL, "local", session.id, TurnRequest(
            request_key="send", text="Send an ordinary group record.", expected_revision=0,
        ))
        current, run = await settle(app, session.id, turn.id)
        assert run.status == "completed"
        events = await app.service.events(current.run_id)
        ends = [event for event in events if event.kind == "tool_end"
                and event.data.get("name") == "collab_send"]
        assert ends and ends[0].data["status"] == "ok"
        assert await deliveries(app) == []
        grant = await app.collaboration.resolve_human_grant(LOCAL, "local", "room", "read")
        messages = await app.collaboration.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert len(messages) == 1 and messages[0].sender == grant.requester
    finally:
        await app.close()
        assert service.closed


async def test_peer_uses_real_s2_shared_project_binding_and_acl_revision(tmp_path: Path):
    from sqlalchemy import update

    from krim_agent.accounts.service import IdentityService
    from krim_agent.sandbox.configuration import SandboxConfiguration
    from krim_agent.storage.collaboration_execution_models import execution_deliveries
    from krim_agent.storage.project_membership_models import project_memberships
    from krim_agent.storage.sandbox_models import sandbox_projects
    from krim_agent.storage.sqlite import SQLiteStore
    from krim_agent.tools.session import SessionToolScope

    database = tmp_path / "project.sqlite"
    store = await SQLiteStore.open(database)
    identities = await IdentityService.open(store)
    bootstrap = await identities.bootstrap("Project fixture", request_key="boot")
    token = str(bootstrap.token)
    await identities.close()
    await store.close()
    app = await open_application(
        database, provider=FakeProvider(),
        sandbox_configuration=SandboxConfiguration(
            broker_socket=tmp_path / "fixture.sock", command_image="sha256:" + "a" * 64,
        ),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    service = await install(app)
    try:
        actor = app.identities.authenticate("Bearer " + token)
        workspace = actor.memberships[0].workspace_id
        project_view = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "Shared"}, request_key="project",
        )
        project = project_view["project_id"]
        async def provision(conn):
            # No container is started: mark the controlled test project ready.
            await conn.execute(update(sandbox_projects).where(
                sandbox_projects.c.project_id == project,
            ).values(status="ready"))
            return True
        await app.store.work_write(provision, lambda: asyncio.sleep(0, result=None))
        c = app.collaboration
        await c.agents.create(actor, workspace, AgentConfiguration(
            name="Alpha", role_prompt="Inspect project.",
        ), agent_id="alpha")
        await c.conversations.create(actor, workspace, ConversationCreate(
            title="Project", project_id=project,
            participants=(ParticipantRef(kind="agent", id="alpha"),),
        ), conversation_id="room")
        grant = await c.resolve_human_grant(actor, workspace, "room", "message")
        await send(app, grant, targets=("alpha",))
        claim = await service.deliveries.claim("project", now=time.time(), lease_seconds=60)
        launch = await service.bind(claim)
        async def workspace(conn):
            return await conn.scalar(select(execution_segments.c.workspace))
        binding = await app.store.work_read(workspace)
        assert binding["mode"] == "shared" and binding["project_workspace_id"] == project
        async with asyncio.timeout(30):
            while True:
                turn = await session_sql.get_turn(app.store, launch.turn_id)
                if turn.run_id is not None:
                    break
                await asyncio.sleep(0.05)
        async def demote(conn):
            await conn.execute(update(project_memberships).where(
                project_memberships.c.project_id == project,
            ).values(access="read", revision=2))
            return True
        await app.store.work_write(demote, lambda: asyncio.sleep(0, result=None))
        scope = SessionToolScope(
            actor=actor, workspace_id=workspace, session_id=launch.session_id,
            turn_id=launch.turn_id, run_id=turn.run_id, project_id=project,
        )
        with pytest.raises(
            ServiceError, match="target_binding_changed|environment_binding_changed",
        ):
            await service.authorize_scope(scope)
        async def count(conn):
            return await conn.scalar(select(func.count()).select_from(execution_deliveries))
        assert await app.store.work_read(count) == 1
    finally:
        await app.close()
        assert service.closed
