"""Cross-project, child ownership and durable stop-proof host boundaries."""

import asyncio

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from test_collaboration_resource_host import (
    Parameters,
    context,
    dev_process,
    invocation,
    producing,
    rows,
    setup,
    spec,
    terminal,
)

from krim_agent.collaboration.contracts import ResourceClaim
from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.development.ports import RuntimeStatus
from krim_agent.storage.collaboration_resource_host_models import (
    collaboration_resource_stop_proofs,
    migrate_resource_host,
)
from krim_agent.storage.models import run_events, sessions, turns
from krim_agent.storage.project_membership_models import project_memberships
from krim_agent.storage.sandbox_models import sandbox_projects, sandbox_session_bindings
from krim_agent.subagents.storage import SubagentStore
from krim_agent.subagents.types import AcceptSpawn, ReserveAgent, StartTask, TreeScope
from krim_agent.tools.pipeline import _calling


async def test_project_service_conflict_is_explicit_even_without_tool_deadline(tmp_path):
    async with setup(tmp_path) as state:
        command = spec()
        first = invocation(state.ids[0], command)
        async with producing(state.runtime, state.ids[0]):
            with _calling(first):
                async with state.host.effect_scope(first, command, Parameters(), context()):
                    await dev_process(state, state.ids[0], lifecycle="project_service")
                    job = await state.host.bind_job(kind="development", operation_id="operation")
        read = spec("read", risk="read", capability="read")
        other = invocation(state.ids[1], read, "review")
        async with producing(state.runtime, state.ids[1]):
            with _calling(other):
                async with asyncio.timeout(2):
                    with pytest.raises(ServiceError, match="project_service_running"):
                        async with state.host.effect_scope(
                            other, read, Parameters(), context(None),
                        ):
                            pytest.fail("persistent service conflict cannot wait without an end")
            control = spec("process_status", risk="read", capability="read")
            query = invocation(state.ids[1], control, "status")
            with _calling(query):
                async with state.host.effect_scope(query, control, Parameters(), context(None)):
                    pass
        assert (await state.host.coordinator.inspect(job.id))["status"] == "job"


async def test_new_producer_detaches_inherited_effect_but_still_waits_for_parent_lock(
    tmp_path, monkeypatch,
):
    from krim_agent.runtime.collaboration_resource_host import producer_effect_context

    async with setup(tmp_path) as state:
        definition = spec()
        entered, waiting = asyncio.Event(), asyncio.Event()
        original_grant = state.host.coordinator._try_grant

        async def observe_grant(identity):
            result = await original_grant(identity)
            if result is None:
                waiting.set()
            return result

        monkeypatch.setattr(state.host.coordinator, "_try_grant", observe_grant)

        async def child():
            call = invocation(state.ids[1], definition)
            async with producing(state.runtime, state.ids[1]):
                with producer_effect_context(), _calling(call):
                    async with state.host.effect_scope(
                        call, definition, Parameters(), context(None),
                    ):
                        entered.set()

        call = invocation(state.ids[0], definition)
        async with producing(state.runtime, state.ids[0]):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    with pytest.raises(ServiceError, match="self_wait"):
                        async with state.host.effect_scope(
                            call, definition, Parameters(), context(),
                        ):
                            raise AssertionError("same-producer nested effect was admitted")
                    task = asyncio.create_task(child())
                    await asyncio.wait_for(waiting.wait(), 5)
                    assert any(row["status"] == "waiting" for row in await rows(state))
                    assert not entered.is_set(), "new producer bypassed the parent's real lock"
        await asyncio.wait_for(task, 5)
        assert entered.is_set()


async def test_different_project_runs_do_not_block_each_other(tmp_path):
    async with setup(tmp_path) as state:
        import uuid

        project, session = str(uuid.uuid4()), str(uuid.uuid4())
        async with state.store.engine.begin() as conn:
            original = (await conn.execute(select(sessions).where(
                sessions.c.id == state.session,
            ))).mappings().one()
            await conn.execute(insert(sessions).values({
                **dict(original), "id": session, "create_key": "other-session",
            }))
            await conn.execute(insert(sandbox_projects).values(
                project_id=project, environment_id=state.environment, principal_id="owner",
                workspace_id="workspace", title="Other", generation=1, status="ready",
                created_at=1.0, updated_at=1.0,
            ))
            await conn.execute(insert(project_memberships).values(
                project_id=project, principal_id="owner", access="write",
                revision=1, updated_at=1.0,
            ))
            await conn.execute(insert(sandbox_session_bindings).values(
                session_id=session, principal_id="owner", project_id=project, revision=1,
                created_at=1.0, updated_at=1.0,
            ))
            await conn.execute(update(turns).where(turns.c.run_id == state.ids[1]).values(
                session_id=session,
            ))
        entered, release = asyncio.Event(), asyncio.Event()
        definition = spec()

        async def first():
            call = invocation(state.ids[0], definition)
            async with producing(state.runtime, state.ids[0]):
                with _calling(call):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        entered.set()
                        await release.wait()

        task = asyncio.create_task(first())
        await asyncio.wait_for(entered.wait(), 3)
        try:
            call = invocation(state.ids[1], definition)
            async with producing(state.runtime, state.ids[1]):
                with _calling(call):
                    async with state.host.effect_scope(call, definition, Parameters(), context(0)):
                        held = [row for row in await rows(state) if row["status"] == "held"]
                        assert len(held) == 2
        finally:
            release.set()
            await task


async def test_same_connection_grant_veto_and_forged_generation_fail_closed(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        previous = state.host.authority
        revoked = False

        async def authority(conn, scope, definition):
            await previous(conn, scope, definition)
            if revoked:
                raise ServiceError("permission_denied", 403)

        state.host.authority = authority
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    lease = state.host._effect().lease
                    claim = ResourceClaim.model_validate({
                        **lease.claim.model_dump(mode="json"), "producer_epoch": 999,
                    })
                    async def forged(conn):
                        await state.host._authorize(claim, conn)
                    with pytest.raises(ServiceError):
                        await state.store.work_read(forged)
                    revoked = True
                    with pytest.raises(ServiceError):
                        await state.host.coordinator.check(lease)
        assert (await rows(state))[0]["status"] == "released"


async def test_child_run_uses_existing_owner_mapping_without_new_turn(tmp_path):
    async with setup(tmp_path) as state:
        root_run = state.ids[0]
        async with state.store.engine.connect() as conn:
            root_turn = await conn.scalar(select(turns.c.id).where(turns.c.run_id == root_run))
        repository = SubagentStore(state.store)
        tree = await repository.ensure_tree(TreeScope(
            session_id=state.session, turn_id=root_turn, run_id=root_run,
            workspace_id="workspace", owner_id="owner", project_id=state.project,
            request_key="resource-child-tree",
        ))
        lead = await repository.reserve_agent(ReserveAgent(
            tree_id=tree["tree_id"], path="lead", role="root", provider="sdk_session",
            profile="coordinator", provider_version="v1", profile_version="v1",
            request_key="resource-lead",
        ))
        worker = await repository.reserve_agent(ReserveAgent(
            tree_id=tree["tree_id"], parent_id=lead["agent"]["agent_id"], path="worker",
            provider="sdk_session", profile="isolated_write", provider_version="v1",
            profile_version="v1", request_key="resource-worker",
        ))
        accepted = await repository.accept_spawn(AcceptSpawn(
            agent_id=worker["agent"]["agent_id"],
            activation_id=worker["activation"]["activation_id"],
            parent_run_id=root_run, input={"text": "resource test"},
        ))
        child = await repository.start_task(StartTask(
            agent_id=worker["agent"]["agent_id"],
            activation_id=worker["activation"]["activation_id"],
            task_id=accepted["task_id"], owner_turn_id=root_turn,
            request=RunRequest(text="child", request_key="resource-child"), target={},
        ))
        run_id = child["run_id"]
        await state.store.set_running(run_id)
        async with state.store.engine.connect() as conn:
            assert await conn.scalar(select(turns.c.id).where(turns.c.run_id == run_id)) is None
        definition = spec()
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    job = await state.host.bind_job(kind="development", operation_id="operation")
                    assert record.handle.ownership.session_id == state.session
        assert (await state.host.coordinator.inspect(job.id))["status"] == "job"


async def test_host_migration_and_stop_proof_do_not_change_terminal_events(tmp_path):
    async with setup(tmp_path) as state:
        async with state.store.engine.begin() as conn:
            await migrate_resource_host(conn)
            await migrate_resource_host(conn)
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    await state.host.bind_job(kind="development", operation_id="operation")
        record = await terminal(state, record)
        async with state.store.engine.connect() as conn:
            before = (await conn.execute(select(run_events))).all()
        assert await state.host.reconcile_development(
            record, stopped=RuntimeStatus("execution", "exited", 0),
        )
        async with state.store.engine.connect() as conn:
            assert (await conn.execute(select(run_events))).all() == before
        reader = create_async_engine(
            "sqlite+aiosqlite:///" + str(tmp_path / "resource-host.sqlite"),
        )
        try:
            async with reader.connect() as conn:
                proof = await conn.scalar(select(collaboration_resource_stop_proofs.c.proof))
                assert proof["execution_id"] == "execution"
        finally:
            await reader.dispose()


async def test_stale_waiter_is_cancelled_before_recovery_opens_new_execution(tmp_path):
    from krim_agent.storage.collaboration_resource_models import (
        collaboration_resource_owners as owners,
    )
    from krim_agent.storage.collaboration_resource_models import (
        collaboration_resource_requests as resource_requests,
    )

    async with setup(tmp_path) as state:
        async with state.store.engine.begin() as conn:
            await conn.execute(insert(owners).values(
                run_id=state.ids[0], producer_epoch=4, cancelled=0, updated_at=1.0,
            ))
            await conn.execute(insert(resource_requests).values(
                id="old-waiter", owner_run_id=state.ids[0], request_key="old",
                request_hash="a" * 64, claim={}, checks=[], status="waiting",
                lease_epoch=1, created_at=1.0, updated_at=1.0,
            ))
        assert await state.host.recover() == {"quarantined": 0, "reconciled": 0}
        async with state.store.engine.connect() as conn:
            assert await conn.scalar(select(resource_requests.c.status)) == "cancelled"
            assert await conn.scalar(select(owners.c.cancelled)) == 1
        async with producing(state.runtime, state.ids[0]):
            assert await state.host.register_producer(state.ids[0]) == 5


async def test_sandbox_claim_cannot_use_tampered_original_intent(tmp_path):
    from test_collaboration_resource_host import sandbox_operation

    from krim_agent.storage.sandbox_models import sandbox_operations

    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    operation, intent = await sandbox_operation(state, run_id)
                    async with state.store.engine.begin() as conn:
                        await conn.execute(update(sandbox_operations).where(
                            sandbox_operations.c.operation_id == operation,
                        ).values(result={**intent, "tool_hash": "b" * 64}))
                    with pytest.raises(ServiceError, match="facts_corrupt"):
                        await state.host.bind_job(kind="sandbox", operation_id=operation)
        assert (await rows(state))[0]["status"] == "released"


async def test_saved_hook_under_project_lock_never_probes_backend(tmp_path):
    from krim_agent.dev_environment.locking import ProjectLocks

    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
        record = await terminal(state, record)
        root = tmp_path / "locks"
        root.mkdir(mode=0o700)
        locks = ProjectLocks(root, timeout_seconds=0.1)
        calls = []

        async def inspect(current):
            calls.append(current.execution_id)
            async with locks.hold("owner", state.project):
                return RuntimeStatus(current.execution_id, "exited", 0)

        state.host.development_stop = inspect
        async with locks.hold("owner", state.project):
            # A child callback cannot inherit ProjectLocks' same-task reentrancy.
            result = await asyncio.wait_for(asyncio.create_task(
                state.host.reconcile_development(record),
            ), 3)
            assert result is False
            assert calls == []
            assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"
            assert await asyncio.wait_for(asyncio.create_task(
                state.host.reconcile_development(
                    record, stopped=RuntimeStatus("execution", "exited", 0), probe=False,
                ),
            ), 3)
            # An already committed proof is also safe to consume under the lock.
            assert await asyncio.wait_for(asyncio.create_task(
                state.host.reconcile_development(record, probe=False),
            ), 3)
        assert calls == []
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "released"


async def test_probe_requires_explicit_opt_in_and_reuses_saved_proof(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    await state.host.bind_job(kind="development", operation_id="operation")
        record = await terminal(state, record)
        calls = []

        async def inspect(current):
            calls.append(current.execution_id)
            return RuntimeStatus(current.execution_id, "exited", 0)

        state.host.development_stop = inspect
        assert await state.host.reconcile_development(record, probe=False) is False
        assert calls == []
        assert await state.host.reconcile_development(record, probe=True)
        assert calls == ["execution"]
        assert await state.host.reconcile_development(record, probe=True)
        assert calls == ["execution"]


async def test_lifecycle_is_ledger_only_but_recovery_explicitly_probes(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
        await terminal(state, record)
        calls = []

        async def inspect(current):
            calls.append(current.execution_id)
            return RuntimeStatus(current.execution_id, "exited", 0)

        state.host.development_stop = inspect
        await state.host.on_settled(run_id, "completed", None)
        await state.host.on_cancelled(run_id)
        assert await state.host.reconcile_run(run_id) == 0
        assert calls == []
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"
        assert await state.host.recover() == {"quarantined": 0, "reconciled": 1}
        assert calls == ["execution"]
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "released"


async def test_close_probes_only_after_runtime_tasks_have_drained(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        calls = []

        async def inspect(current):
            calls.append(current.execution_id)
            return RuntimeStatus(current.execution_id, "exited", 0)

        state.host.development_stop = inspect
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
                    await terminal(state, record)
            with pytest.raises(ServiceError, match="self_wait"):
                await state.host.close()
            assert calls == []
        await state.host.close()
        assert calls == ["execution"]
        assert (await rows(state))[0]["status"] == "released"
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "released"
