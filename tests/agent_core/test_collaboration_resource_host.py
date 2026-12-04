"""Real SQLite ledgers and producer scopes; no container, broker or model calls."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from sqlalchemy import insert, select, update

from krim_agent.contracts import RunRequest, ServiceError, fingerprint
from krim_agent.development.contracts import (
    AuthorizationRef,
    CommandRequest,
    EnvironmentHandle,
    OperationIdentity,
    RunOwnership,
)
from krim_agent.development.ports import EnvironmentRecord, RuntimeStatus, command_digest
from krim_agent.runtime.collaboration_resource_host import CollaborationResourceHost
from krim_agent.security import Membership, PrincipalContext
from krim_agent.storage.account_models import accounts
from krim_agent.storage.collaboration_resource_host_models import (
    collaboration_resource_stop_proofs,
    migrate_resource_host,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_owners as owners,
)
from krim_agent.storage.collaboration_resource_models import (
    collaboration_resource_requests as resources,
)
from krim_agent.storage.collaboration_resource_models import migrate_collaboration_resources
from krim_agent.storage.development import DevelopmentStore
from krim_agent.storage.development_models import development_processes
from krim_agent.storage.models import runs, sessions, turns
from krim_agent.storage.project_membership_models import project_memberships
from krim_agent.storage.sandbox_models import (
    sandbox_environments,
    sandbox_operations,
    sandbox_projects,
    sandbox_session_bindings,
)
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.executor import StartupHandoff, ToolContext
from krim_agent.tools.pipeline import _calling, _producing


class Parameters(BaseModel):
    process_id: str | None = None


async def unavailable(_parsed):
    return None


def spec(name="shell", *, risk="exec", capability="command"):
    return ToolSpec(
        name, Parameters, unavailable, True, "host-test/1", "a" * 64,
        risk=risk, capability=capability, scoped_executor=unavailable,
    )


def invocation(run_id, definition, call="call"):
    return Invocation(run_id, call, "span", 0, definition.name, "{}", definition.fingerprint)


async def emit(_kind, _data):
    return None


async def approve(_invocation, _timeout):
    return True


def context(timeout=0.1, **changes):
    return ToolContext(emit=emit, approve=approve, timeout=timeout, **changes)


@asynccontextmanager
async def producing(runtime, run_id):
    task = asyncio.current_task()
    runtime.tasks[run_id] = task
    try:
        with _producing(runtime, run_id, task):
            yield
    finally:
        if runtime.tasks.get(run_id) is task:
            del runtime.tasks[run_id]


@asynccontextmanager
async def setup(tmp_path, *, clock=None):
    store = await SQLiteStore.open(tmp_path / "resource-host.sqlite")
    async with store.engine.begin() as conn:
        await migrate_collaboration_resources(conn)
        await migrate_resource_host(conn)
    runtime = SimpleNamespace(tasks={}, closed=False, _cancelled=set())
    actor = PrincipalContext("owner", 1, (Membership(workspace_id="workspace", role="admin"),))
    actors = {"owner": actor}
    principal_calls = []
    authority_calls = []

    def resolve(owner):
        principal_calls.append(owner)
        return actors[owner]

    async def authority(conn, scope, definition):
        # Borrow the actual connection; no nested work_read/resolve.
        assert await conn.scalar(select(runs.c.status).where(
            runs.c.id == scope.run_id,
        )) == "running"
        authority_calls.append((scope.run_id, definition.name))

    host = CollaborationResourceHost(
        store, runtime, resolve_principal=resolve, authority=authority, poll_seconds=0.005,
        **({"clock": clock} if clock is not None else {}),
    )
    project, environment, session = (str(uuid.uuid4()) for _ in range(3))
    async with store.engine.begin() as conn:
        await conn.execute(insert(accounts).values(
            principal_id="owner", display_name="Owner", status="active", platform_role="member",
            authorization_generation=1, revision=1, legacy=False, created_at=1.0, updated_at=1.0,
        ))
        await conn.execute(insert(sandbox_environments).values(
            environment_id=environment, principal_id="owner", quota_override={}, revision=1,
            status="ready", created_at=1.0, updated_at=1.0,
        ))
        await conn.execute(insert(sandbox_projects).values(
            project_id=project, environment_id=environment, principal_id="owner",
            workspace_id="workspace", title="Shared", generation=1, status="ready",
            created_at=1.0, updated_at=1.0,
        ))
        await conn.execute(insert(project_memberships).values(
            project_id=project, principal_id="owner", access="write", revision=1, updated_at=1.0,
        ))
        await conn.execute(insert(sessions).values(
            id=session, workspace_id="workspace", owner_id="owner", create_key="session",
            request_hash="a" * 64, title="Test", target_key="target-development", target={},
            context_policy={}, revision=1, status="open", dispatch_paused=False, created_at=1.0,
        ))
        await conn.execute(insert(sandbox_session_bindings).values(
            session_id=session, principal_id="owner", project_id=project, revision=1,
            created_at=1.0, updated_at=1.0,
        ))
    ids = []
    for i in range(4):
        run, _ = await store.begin(RunRequest(text="host test", request_key=f"run-{i}"), {})
        await store.set_running(run.id)
        async with store.engine.begin() as conn:
            await conn.execute(insert(turns).values(
                id=str(uuid.uuid4()), session_id=session,
                workspace_id="workspace", owner_id="owner",
                request_key=f"turn-{i}", request_hash="b" * 64, text="test", status="running",
                ordinal=i + 1, accepted_revision=1, run_id=run.id, projection_version="1",
                created_at=1.0, started_at=1.0,
            ))
        ids.append(run.id)
    dev_environment = EnvironmentHandle(
        owner_id="owner", project_id=project, environment_id="dev-" + project,
        generation=1, state="ready",
    )
    content = tmp_path / "content"
    content.mkdir()
    stat = content.stat()
    development = DevelopmentStore(store)
    await development.environments.register(EnvironmentRecord(
        dev_environment, "sha256:" + "a" * 64, content, stat.st_dev, stat.st_ino,
    ))
    state = SimpleNamespace(
        store=store, runtime=runtime, host=host, project=project, environment=environment,
        session=session, ids=ids, actors=actors, principal_calls=principal_calls,
        authority_calls=authority_calls, development=development, dev_environment=dev_environment,
    )
    try:
        yield state
    finally:
        runtime.tasks.clear()
        await host.close()
        await store.close()


async def rows(state):
    async def read(conn):
        return [dict(row) for row in (await conn.execute(select(resources))).mappings().all()]
    return await state.store.work_read(read)


async def dev_process(state, run_id, *, call="call", operation="operation", lifecycle="run"):
    request = CommandRequest(
        operation_id=operation, environment=state.dev_environment,
        ownership=RunOwnership(owner_id="owner", session_id=state.session, run_id=run_id),
        authorization=AuthorizationRef(
            actor_id="owner", actor_generation=1, project_id=state.project,
            arguments_digest="a" * 64,
        ), command="printf test", lifecycle=lifecycle, wait_seconds=0,
    )
    identity = OperationIdentity(
        operation_id=operation, call_id=call, environment=request.environment,
        ownership=request.ownership, request_digest="b" * 64,
    )
    await state.development.operations.admit(identity)
    await state.development.operations.bind_command(identity, request)
    return (await state.development.processes.reserve(request, command_digest(request))).record


async def terminal(state, record, *, execution="execution", terminal_state="exited", code=0):
    handle = record.handle.model_copy(update={"state": terminal_state, "exit_code": code})
    return await state.development.processes.save(record, replace(
        record, handle=handle, execution_id=execution, revision=record.revision + 1,
    ))


async def sandbox_operation(state, run_id, *, call="call", operation=None):
    operation = operation or str(uuid.uuid4())
    intent = {
        "project_id": state.project, "environment_id": state.environment,
        "run_id": run_id, "session_id": state.session, "call_id": call,
        "tool_hash": "a" * 64,
        "command": {"project_id": state.project, "expected_generation": 1},
        "image": "image", "runtime_fingerprint": None, "program": "python",
        "authorization_generation": 1, "background": True,
    }
    async with state.store.engine.begin() as conn:
        await conn.execute(insert(sandbox_operations).values(
            operation_id=operation, principal_id="owner", request_key="command:" + fingerprint({
                "run": run_id, "call": call,
            }), request_hash=fingerprint({
                "run": run_id, "call": call, "tool_hash": intent["tool_hash"],
                "command": intent["command"], "runtime": {"image": "image", "fingerprint": None},
                "background": True,
            }), project_id=state.project, kind="command",
            status="intent", result=intent, created_at=1.0, updated_at=1.0,
        ))
    return operation, intent


async def settle_sandbox(state, operation, intent, *, clean=True):
    receipt = {
        "operation_id": operation, "project_id": state.project,
        "cleanup": "clean" if clean else "unknown", "executor_started": True,
        "exit_code": 2 if clean else None, "output_complete": clean, "generation": 2,
    }
    async with state.store.engine.begin() as conn:
        await conn.execute(update(sandbox_projects).where(
            sandbox_projects.c.project_id == state.project,
        ).values(generation=2, status="ready" if clean else "blocked"))
        await conn.execute(update(sandbox_operations).where(
            sandbox_operations.c.operation_id == operation,
        ).values(status="completed" if clean else "unknown", result={**intent, "receipt": receipt}))


async def test_requires_real_registered_producer_call_and_released_startup_gate(tmp_path):
    async with setup(tmp_path) as state:
        definition = spec()
        call = invocation(state.ids[0], definition)
        with pytest.raises(ServiceError):
            async with state.host.effect_scope(call, definition, Parameters(), context()):
                pytest.fail("forged producer entered")
        async with producing(state.runtime, state.ids[0]):
            with pytest.raises(ServiceError):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    pytest.fail("missing _calling entered")
            with _calling(call):
                lock = asyncio.Lock()
                await lock.acquire()
                with pytest.raises(ServiceError, match="self_wait"):
                    async with state.host.effect_scope(
                        call, definition, Parameters(), context(startup_gate=StartupHandoff(lock)),
                    ):
                        pytest.fail("resource wait with startup lock")
                lock.release()
        assert await rows(state) == []


async def test_shared_project_claim_has_real_generation_and_same_connection_authority(tmp_path):
    async with setup(tmp_path) as state:
        definition = spec()
        call = invocation(state.ids[0], definition)
        async with producing(state.runtime, state.ids[0]):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    row = (await rows(state))[0]
                    assert row["claim"]["producer_epoch"] == 1
                    assert row["claim"]["locks"][0]["resource"] == {
                        "namespace": "project", "resource_id": state.project, "path": "",
                    }
                    assert row["status"] == "held"
        assert (await rows(state))[0]["status"] == "released"
        assert len(state.authority_calls) >= 3


async def test_new_producer_generation_persists_and_old_job_remains_quarantined(tmp_path):
    async with setup(tmp_path) as state:
        run_id, definition = state.ids[0], spec()
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    await dev_process(state, run_id)
                    job = await state.host.bind_job(kind="development", operation_id="operation")
        async with producing(state.runtime, run_id):
            assert await state.host.register_producer(run_id) == 2
            assert await state.host.register_producer(run_id) == 2
        assert (await state.host.coordinator.inspect(job.id))["status"] == "quarantined"
        async with state.store.engine.connect() as conn:
            assert await conn.scalar(select(owners.c.producer_epoch)) == 2


async def test_same_project_fallback_serializes_other_run_and_allows_log_controls(tmp_path):
    async with setup(tmp_path) as state:
        definition = spec()
        call = invocation(state.ids[0], definition)
        async with producing(state.runtime, state.ids[0]):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    await dev_process(state, state.ids[0])
                    await state.host.bind_job(kind="development", operation_id="operation")
        async with producing(state.runtime, state.ids[1]):
            other = invocation(state.ids[1], definition, "other")
            with _calling(other):
                with pytest.raises(ServiceError, match="queue_timeout"):
                    async with state.host.effect_scope(other, definition, Parameters(), context(0)):
                        pytest.fail("background project lock vanished")
            read = spec("read_output", risk="read", capability="read")
            call = invocation(state.ids[1], read, "logs")
            with _calling(call):
                async with state.host.effect_scope(call, read, Parameters(), context(0)):
                    pass
        assert len(await rows(state)) == 2


async def test_terminal_string_is_not_stop_proof_and_mismatched_execution_rejected(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
        record = await terminal(state, record)
        assert not await state.host.reconcile_development(record)
        assert not await state.host.reconcile_development(
            record, stopped=RuntimeStatus("wrong", "exited", 0),
        )
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"
        assert await state.host.reconcile_development(
            record, stopped=RuntimeStatus("execution", "exited", 0),
        )
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "released"
        async with state.store.engine.connect() as conn:
            proofs = (await conn.execute(
                select(collaboration_resource_stop_proofs),
            )).mappings().all()
            assert len(proofs) == 1
        assert await state.host.reconcile_development(record)


async def test_forged_process_descriptor_and_command_ledger_drift_cannot_release(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
        record = await terminal(state, record)
        with pytest.raises(ServiceError):
            await state.host.reconcile_development(replace(record, execution_id="wrong"),
                                                  stopped=RuntimeStatus("wrong", "exited", 0))
        async with state.store.engine.begin() as conn:
            await conn.execute(update(development_processes).values(request_digest="0" * 64))
        with pytest.raises(ServiceError, match="facts_corrupt"):
            await state.host.reconcile_development(
            record, stopped=RuntimeStatus("execution", "exited", 0),
        )
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "job"


async def test_bind_job_rejects_other_call_and_transfer_happens_before_runtime_id(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        record = await dev_process(state, run_id, call="other")
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    with pytest.raises(ServiceError, match="permission_denied"):
                        await state.host.bind_job(kind="development", operation_id="operation")
                    assert record.execution_id is None
        assert (await rows(state))[0]["status"] == "released"


async def test_sandbox_unknown_and_nonzero_clean_exit_use_actual_ledger(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    operation, intent = await sandbox_operation(state, run_id)
                    lease = await state.host.bind_job(kind="sandbox", operation_id=operation)
        await settle_sandbox(state, operation, intent, clean=False)
        assert not await state.host.reconcile_sandbox(operation)
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"
        await settle_sandbox(state, operation, intent)
        assert await state.host.reconcile_sandbox(operation)
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "released"


async def test_launch_exception_keeps_transferred_job_quarantined(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                with pytest.raises(RuntimeError):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        await dev_process(state, run_id)
                        lease = await state.host.bind_job(
                            kind="development", operation_id="operation",
                        )
                        raise RuntimeError("launch result lost")
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"


async def test_stdin_checks_existing_job_without_fresh_acquire_and_expiry_quarantines(tmp_path):
    now = [100.0]
    async with setup(tmp_path, clock=lambda: now[0]) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
                    record = await terminal(
                        state, record, terminal_state="running", code=None,
                    )
            stdin = spec("write_stdin", risk="write", capability="write")
            call = invocation(run_id, stdin, "stdin")
            with _calling(call):
                async with state.host.effect_scope(
                    call, stdin, Parameters(process_id=record.handle.process_id), context(),
                ):
                    assert len(await rows(state)) == 1
            now[0] += 121
            with _calling(call):
                with pytest.raises(ServiceError, match="sandbox_cleanup_required"):
                    async with state.host.effect_scope(
                        call, stdin, Parameters(process_id=record.handle.process_id), context(),
                    ):
                        pytest.fail("expired stdin entered")
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"


async def test_live_acl_and_account_generation_are_rechecked(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    async with state.store.engine.begin() as conn:
                        await conn.execute(update(project_memberships).values(access="none"))
                    with pytest.raises(ServiceError):
                        await state.host.coordinator.check(state.host._effect().lease)
        # A second call is rejected before creating any new resource claim.
        async with state.store.engine.begin() as conn:
            await conn.execute(update(project_memberships).values(access="write"))
            await conn.execute(update(accounts).values(authorization_generation=2))
        async with producing(state.runtime, run_id):
            call = invocation(run_id, definition, "new")
            with _calling(call):
                with pytest.raises(ServiceError):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        pytest.fail("stale account generation")


async def test_recover_quarantines_unproven_launch_without_replaying(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
        restarted = CollaborationResourceHost(
            state.store, state.runtime, resolve_principal=lambda key: state.actors[key],
        )
        assert await restarted.recover() == {"quarantined": 1, "reconciled": 0}
        assert (await restarted.coordinator.inspect(lease.id))["status"] == "quarantined"
        await restarted.close()


async def test_stop_proof_survives_lost_completion_and_terminal_run(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    record = await dev_process(state, run_id)
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
        record = await terminal(state, record)
        async with state.store.engine.begin() as conn:
            await conn.execute(update(runs).where(runs.c.id == run_id).values(status="completed"))
        await state.host._save_proof(record)  # committed callback before crash completing resource
        restarted = CollaborationResourceHost(
            state.store, state.runtime, resolve_principal=lambda key: state.actors[key],
        )
        assert await restarted.recover() == {"quarantined": 1, "reconciled": 1}
        assert (await restarted.coordinator.inspect(lease.id))["status"] == "released"
        await restarted.close()


async def test_lifecycle_cancel_and_close_never_free_live_project_service(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    await dev_process(state, run_id, lifecycle="project_service")
                    lease = await state.host.bind_job(kind="development", operation_id="operation")
                with pytest.raises(ServiceError, match="self_wait"):
                    await state.host.close()
        await state.host.on_stopping(run_id)
        await state.host.on_settled(run_id, "completed", None)
        assert (await state.host.coordinator.inspect(lease.id))["status"] == "quarantined"
        await state.host.close()
        assert (await rows(state))[0]["status"] == "quarantined"


async def test_cancel_during_job_transfer_keeps_private_new_handle_and_quarantines(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        entered, proceed = asyncio.Event(), asyncio.Event()
        original = state.host.coordinator.transfer_to_job

        async def transfer(lease, *, job_id):
            result = await original(lease, job_id=job_id)
            entered.set()
            await proceed.wait()
            return result

        state.host.coordinator.transfer_to_job = transfer

        async def launch():
            call = invocation(run_id, definition)
            async with producing(state.runtime, run_id):
                with _calling(call):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        await dev_process(state, run_id)
                        await state.host.bind_job(kind="development", operation_id="operation")

        task = asyncio.create_task(launch())
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        row = (await rows(state))[0]
        assert row["status"] == "quarantined"
        assert row["lease_epoch"] == 2
        assert row["job_id"] == "development:operation"


async def test_control_scope_may_wrap_internal_effect_but_holder_cannot_reenter(tmp_path):
    async with setup(tmp_path) as state:
        outer = spec("workspace_integrate", risk="write", capability="session_write")
        inner = spec("sandbox_write", risk="write", capability="write")
        run_id = state.ids[0]
        call = invocation(run_id, outer, "outer")
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, outer, Parameters(), context()):
                    assert await rows(state) == []
                    child = invocation(run_id, inner, "inner")
                    with _calling(child):
                        async with state.host.effect_scope(child, inner, Parameters(), context()):
                            assert (await rows(state))[0]["status"] == "held"
                            with pytest.raises(ServiceError, match="self_wait"):
                                async with state.host.effect_scope(
                                    child, inner, Parameters(), context(),
                                ):
                                    pytest.fail("held resource reentered")
        assert (await rows(state))[0]["status"] == "released"


async def test_waiter_cancellation_never_releases_another_runs_job(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    await dev_process(state, run_id)
                    job = await state.host.bind_job(kind="development", operation_id="operation")

        async def wait():
            call = invocation(state.ids[1], definition, "wait")
            async with producing(state.runtime, state.ids[1]):
                with _calling(call):
                    async with state.host.effect_scope(
                        call, definition, Parameters(), context(None),
                    ):
                        pytest.fail("waiter entered held project")

        task = asyncio.create_task(wait())
        async with asyncio.timeout(3):
            while not any(row["status"] == "waiting" for row in await rows(state)):
                state.host.coordinator.changed.clear()
                if any(row["status"] == "waiting" for row in await rows(state)):
                    break
                await state.host.coordinator.changed.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await state.host.coordinator.inspect(job.id))["status"] == "job"
        assert len([row for row in await rows(state) if row["status"] == "cancelled"]) == 1


async def test_copied_context_cannot_keep_using_effect_after_exit(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        proceed = asyncio.Event()

        async def escaped():
            await proceed.wait()
            with pytest.raises(ServiceError):
                await state.host.bind_job(kind="development", operation_id="operation")

        async with producing(state.runtime, run_id):
            with _calling(call):
                async with state.host.effect_scope(call, definition, Parameters(), context()):
                    task = asyncio.create_task(escaped())
            proceed.set()
            await task
