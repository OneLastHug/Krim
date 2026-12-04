"""Focused r8 dispatch rejection liveness; real SQLite/executor/sandbox reserve.

No full peer e2e, containers, installs or network. Local broker doubles only.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select, update
from test_collaboration_resource_host import (
    Parameters,
    context,
    dev_process,
    invocation,
    producing,
    rows,
    setup,
    spec,
)

from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.runtime.contracts import ExecutionBudget
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.operations import SandboxOperations, SessionCommandScope
from krim_agent.sandbox.service import SandboxService
from krim_agent.storage.account_models import access_keys
from krim_agent.storage.sandbox_models import sandbox_operations, sandbox_projects
from krim_agent.tools.core import Invocation
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.pipeline import CURRENT, _calling


class Identities:
    managed = True

    def __init__(self, state):
        self.state = state

    def resolve(self, key):
        return self.state.actors[key]

    def validate(self, actor):
        assert self.resolve(actor.principal_id) == actor
        return actor


class NoLaunchBroker:
    def __init__(self):
        self.calls = []

    async def call(self, action, **arguments):
        self.calls.append(action)
        raise AssertionError("stale admission must not call even broker health")


async def native(
    state, run_id, *, expected_generation=0, call_id="stale",
    tool_name="sandbox_command_run", tool_arguments=None,
):
    broker = NoLaunchBroker()
    async with state.store.engine.begin() as conn:
        await conn.execute(insert(access_keys).values(
            key_id="resource-liveness", principal_id="owner", token_digest="c" * 64,
            credential_version=1, masked="fixture", weak=False, status="active",
            issued_at=1.0, request_key="resource-liveness",
        ))
    service = SandboxService(
        state.store, Identities(state), SandboxConfiguration(
            broker_socket=Path("/unused-s2-liveness.sock"), command_image="sha256:" + "d" * 64,
        ),
    )
    service.broker = broker
    operations = SandboxOperations(service)
    registry = operations.registry()
    definition = registry.get(tool_name)
    values = definition.parameters(
        project_id=state.project, expected_generation=expected_generation,
        **({"argv": ["-c", "pass"]} if tool_arguments is None else tool_arguments),
    )
    call = Invocation(
        run_id, call_id, "span", 0, definition.name,
        encoded(values.model_dump(mode="json")), definition.fingerprint,
    )
    scope = SessionCommandScope(
        state.actors["owner"], "workspace", state.session, operations, lambda: None,
        None, ExecutionBudget(None), project_id=state.project, binding_revision=1,
    )
    executor = ToolExecutor(registry, allow, effect_scope=state.host.effect_scope)
    observed = []

    async def emit(kind, data):
        observed.append((kind, data))
        return SimpleNamespace(kind=kind, data=data)

    return (
        service, broker, operations, values, call,
        replace(context(10), scope=scope, emit=emit), executor,
    )


async def allow(_invocation):
    return "allow"


async def assert_read_can_enter(state, run_id):
    definition = spec("read", risk="read", capability="read")
    call = invocation(run_id, definition, "later-read")
    async with producing(state.runtime, run_id):
        with _calling(call):
            async with state.host.effect_scope(call, definition, Parameters(), context(0)):
                pass


async def test_stale_native_generation_is_rejected_without_orphaning_project_lock(tmp_path):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0],
        )
        try:
            async with producing(state.runtime, call.run_id):
                result = await executor.execute(call, tool_context)
            assert result.code == "input_revision_conflict"
            assert broker.calls == []
            async with state.store.engine.connect() as conn:
                assert (await conn.execute(select(sandbox_operations))).all() == []
            resource = (await rows(state))[0]
            print(
                "rejection-resource", resource["status"], resource["job_id"],
                result.executor_started,
            )
            assert resource["job_id"] is None
            assert resource["status"] == "released"
            assert result.executor_started is False
            await assert_read_can_enter(state, state.ids[1])
        finally:
            await service.close()


async def test_queued_native_generation_rechecks_after_other_writer_releases(tmp_path):
    async with setup(tmp_path) as state:
        holder_entered, release = asyncio.Event(), asyncio.Event()
        definition = spec()

        async def holder():
            call = invocation(state.ids[0], definition, "holder")
            async with producing(state.runtime, call.run_id):
                with _calling(call):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        holder_entered.set()
                        await release.wait()
                        async with state.store.engine.begin() as conn:
                            await conn.execute(update(sandbox_projects).where(
                                sandbox_projects.c.project_id == state.project,
                            ).values(generation=2))

        holder_task = asyncio.create_task(holder())
        await asyncio.wait_for(holder_entered.wait(), 3)
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[1], expected_generation=1,
        )
        tool_context = replace(tool_context, timeout=None)

        async def stale_writer():
            async with producing(state.runtime, call.run_id):
                return await executor.execute(call, tool_context)

        waiting = asyncio.create_task(stale_writer())
        try:
            async with asyncio.timeout(3):
                while not any(row["status"] == "waiting" for row in await rows(state)):
                    state.host.coordinator.changed.clear()
                    if any(row["status"] == "waiting" for row in await rows(state)):
                        break
                    await state.host.coordinator.changed.wait()
            release.set()
            await holder_task
            result = await asyncio.wait_for(waiting, 3)
            assert result.code == "input_revision_conflict"
            assert result.executor_started is False
            assert broker.calls == []
            assert all(row["status"] == "released" for row in await rows(state))
            await assert_read_can_enter(state, state.ids[2])
        finally:
            release.set()
            await asyncio.gather(holder_task, return_exceptions=True)
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await service.close()


@pytest.mark.parametrize("tool_name,arguments", [
    ("sandbox_command_run", None), ("sandbox_task_start", None),
    ("sandbox_write", {"path": "result.txt", "expected_sha256": None, "content": "text"}),
])
async def test_current_generation_still_dispatches_transfers_and_cleans(
    tmp_path, tool_name, arguments,
):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0], expected_generation=1,
            tool_name=tool_name, tool_arguments=arguments,
        )
        # The real reserve/launch/settle path uses a local protocol double.
        from test_sandbox_command import CommandBroker

        service.broker = CommandBroker()
        service.resource_before_launch = lambda operation_id: state.host.bind_job(
            kind="sandbox", operation_id=operation_id,
        )
        service.resource_after_settle = state.host.reconcile_sandbox
        try:
            async with producing(state.runtime, call.run_id):
                result = await executor.execute(call, tool_context)
            assert result.status == "ok", result
            assert len(service.broker.starts) == 1
            resource = (await rows(state))[0]
            assert resource["job_id"].startswith("sandbox:")
            if tool_name == "sandbox_task_start":
                assert resource["status"] == "job"
                from krim_agent.sandbox.tasks import _observe_accepted

                async with state.store.engine.connect() as conn:
                    operation = dict((await conn.execute(
                        select(sandbox_operations),
                    )).mappings().one())
                await _observe_accepted(service, operation, call.run_id, lambda: None)
            assert (await rows(state))[0]["status"] == "released"
            await assert_read_can_enter(state, state.ids[1])
        finally:
            await service.close()


async def test_custom_no_job_failure_stays_quarantined_even_with_conflict_code(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                with pytest.raises(ServiceError, match="input_revision_conflict"):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        raise ServiceError("input_revision_conflict")
        assert (await rows(state))[0]["status"] == "quarantined"
        with pytest.raises(ServiceError, match="queue_timeout"):
            await assert_read_can_enter(state, state.ids[1])


async def test_cancel_after_executor_entry_preserves_no_job_quarantine(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                with pytest.raises(asyncio.CancelledError):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        raise asyncio.CancelledError
        assert (await rows(state))[0]["status"] == "quarantined"


async def test_transferred_unknown_job_is_not_released_by_liveness_fix(tmp_path):
    async with setup(tmp_path) as state:
        definition, run_id = spec(), state.ids[0]
        call = invocation(run_id, definition)
        async with producing(state.runtime, run_id):
            with _calling(call):
                with pytest.raises(ServiceError, match="input_revision_conflict"):
                    async with state.host.effect_scope(call, definition, Parameters(), context()):
                        await dev_process(state, run_id)
                        await state.host.bind_job(kind="development", operation_id="operation")
                        raise ServiceError("input_revision_conflict")
        resource = (await rows(state))[0]
        assert resource["job_id"] == "development:operation"
        assert resource["status"] == "quarantined"


@pytest.mark.parametrize("tool_name,arguments", [
    ("sandbox_task_start", None),
    ("sandbox_write", {"path": "result.txt", "expected_sha256": None, "content": "text"}),
    ("sandbox_mkdir", {"path": "directory"}),
])
async def test_native_write_and_background_stale_inputs_release_before_dispatch(
    tmp_path, tool_name, arguments,
):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0], tool_name=tool_name, tool_arguments=arguments,
        )
        try:
            async with producing(state.runtime, call.run_id):
                result = await executor.execute(call, tool_context)
            assert result.code == "input_revision_conflict"
            assert result.executor_started is False
            assert broker.calls == []
            assert (await rows(state))[0]["status"] == "released"
            await assert_read_can_enter(state, state.ids[1])
        finally:
            await service.close()


async def test_native_error_after_predispatch_still_requires_positive_stop_evidence(tmp_path):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0], expected_generation=1,
        )
        try:
            # This test deliberately changes generation only after the host
            # yields. It must not infer safety from the same conflict code.
            definition = executor.registry.get(call.name)
            active_scope = replace(tool_context.scope, invocation=call)
            async with producing(state.runtime, call.run_id):
                with _calling(call):
                    with pytest.raises(ServiceError, match="input_revision_conflict"):
                        token = CURRENT.set(active_scope)
                        try:
                            async with state.host.effect_scope(
                                call, definition, values, tool_context,
                            ):
                                async with state.store.engine.begin() as conn:
                                    await conn.execute(
                                        update(sandbox_projects).values(generation=2),
                                    )
                                await operations.execute(call, values, tool_context)
                        finally:
                            CURRENT.reset(token)
            resource = (await rows(state))[0]
            assert resource["job_id"] is None and resource["status"] == "quarantined"
            assert broker.calls == []
        finally:
            await service.close()


async def seed_previous_native_operation(state, values, call, *, status, damage=None):
    """Seed the original sandbox ledger; never create a new resource request."""
    import uuid

    operation_id = str(uuid.uuid4())
    payload = values.model_dump(mode="json")
    intent = {
        "project_id": state.project, "environment_id": state.environment,
        "run_id": call.run_id, "call_id": call.call_id, "tool_hash": call.tool_hash,
        "command": payload, "authorization_generation": 1,
        "image": "sha256:" + "d" * 64, "runtime_fingerprint": None, "program": "python",
    }
    if call.name == "sandbox_task_start":
        intent.update(session_id=state.session, background=True)
    receipt = {
        "project_id": state.project, "operation_id": operation_id, "generation": 1,
        "executor_started": True, "exit_code": 0, "cleanup": "clean",
        "output_complete": True, "stdout": "", "stderr": "", "code": None,
    }
    if status == "completed":
        intent["receipt"] = receipt
    digest = {
        "run": call.run_id, "call": call.call_id, "tool_hash": call.tool_hash,
        "command": payload, "runtime": {"image": intent["image"], "fingerprint": None},
    }
    if call.name == "sandbox_task_start":
        digest["background"] = True
    if damage == "auth":
        intent["authorization_generation"] = 99
    async with state.store.engine.begin() as conn:
        await conn.execute(insert(sandbox_operations).values(
            operation_id=operation_id, principal_id="owner", request_key="command:" + fingerprint({
                "run": call.run_id, "call": call.call_id,
            }), request_hash="0" * 64 if damage == "hash" else fingerprint(digest),
            project_id=state.project, kind="command", status=status,
            result=intent, created_at=1.0, updated_at=1.0,
        ))
    return operation_id


@pytest.mark.parametrize("tool_name", ["sandbox_command_run", "sandbox_task_start"])
@pytest.mark.parametrize("status", ["completed", "intent"])
@pytest.mark.parametrize("damage", [None, "hash", "auth"])
async def test_existing_native_operation_keeps_replay_hash_auth_order(
    tmp_path, tool_name, status, damage,
):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0], expected_generation=0, tool_name=tool_name,
        )
        operation_id = await seed_previous_native_operation(
            state, values, call, status=status, damage=damage,
        )
        native_entries = []

        async def observe_native(conn, actor, **kwargs):
            native_entries.append("authorize")
            await SandboxService._authorize(service, conn, actor, **kwargs)

        service._authorize = observe_native
        try:
            if damage is None:
                from test_sandbox_command import CommandBroker

                service.broker = CommandBroker()
                service.resource_after_settle = state.host.reconcile_sandbox
                if status == "intent":
                    # An existing foreground op is inspected, never re-launched.
                    # Background replay goes through its pre-existing submit path;
                    # native broker idempotency remains its authority.
                    async with state.store.engine.begin() as conn:
                        await conn.execute(update(sandbox_projects).values(lease_id=operation_id))
                    # Keep the legacy lease intentionally outside resource admission
                    # in this direct original-reserve ordering check.
                    state.host.coordinator.legacy_busy = None
            async with producing(state.runtime, call.run_id):
                result = await executor.execute(call, tool_context)
            assert native_entries, "preflight replaced the original reserve"
            if damage is not None:
                assert result.code == ("key_conflict" if damage == "hash" else "permission_denied")
                assert result.executor_started is not False
                assert broker.calls == []
                assert (await rows(state))[0]["status"] == "quarantined"
            else:
                assert result.status == "ok", result
                if tool_name == "sandbox_command_run":
                    assert service.broker.starts == []
                if status == "completed":
                    assert service.broker.starts == []
                assert (await rows(state))[0]["status"] == "released"
            async with state.store.engine.connect() as conn:
                stored = (await conn.execute(select(sandbox_operations))).mappings().all()
                assert len(stored) == 1 and stored[0]["operation_id"] == operation_id
        finally:
            await service.close()


@pytest.mark.parametrize("mismatch", [
    "current", "context", "store", "service_type", "session", "project", "actor", "registry",
])
async def test_nonidentical_native_identity_keeps_original_isolation(tmp_path, mismatch):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0],
        )
        definition = executor.registry.get(call.name)
        active = replace(tool_context.scope, invocation=call)
        if mismatch == "current":
            active = None
        elif mismatch == "context":
            tool_context = replace(
                tool_context, scope=replace(tool_context.scope, binding_revision=99),
            )
        elif mismatch == "store":
            service.store = object()
        elif mismatch == "service_type":
            class OtherSandbox(SandboxService):
                pass
            service.__class__ = OtherSandbox
        elif mismatch == "session":
            active = replace(active, session_id="not-this-session")
            tool_context = replace(tool_context, scope=active)
        elif mismatch == "project":
            active = replace(active, project_id="not-this-project")
            tool_context = replace(tool_context, scope=active)
        elif mismatch == "actor":
            active = replace(active, actor=replace(active.actor, generation=99))
            tool_context = replace(tool_context, scope=active)
        else:
            definition = replace(definition, implementation_digest="0" * 64)
            call = replace(call, tool_hash=definition.fingerprint)
            active = replace(active, invocation=call)
        try:
            async with producing(state.runtime, call.run_id):
                with _calling(call):
                    token = CURRENT.set(active)
                    try:
                        with pytest.raises(ServiceError, match="input_revision_conflict"):
                            async with state.host.effect_scope(
                                call, definition, values, tool_context,
                            ):
                                # Only reaching the body proves no preflight exemption.
                                raise ServiceError("input_revision_conflict")
                    finally:
                        CURRENT.reset(token)
            assert (await rows(state))[0]["status"] == "quarantined"
            assert broker.calls == []
        finally:
            await service.close()


@pytest.mark.parametrize("rejection", ["owner", "cancel", "adapter_error"])
async def test_host_check_failure_before_yield_releases_unstarted_lease(tmp_path, rejection):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[0], expected_generation=1,
        )
        original = state.host.coordinator.check
        checks = 0

        async def check(lease):
            nonlocal checks
            checks += 1
            if checks == 2:  # acquire checked once; host still has not yielded
                if rejection == "owner":
                    state.actors["owner"] = replace(state.actors["owner"], generation=99)
                elif rejection == "cancel":
                    raise asyncio.CancelledError
                else:
                    raise RuntimeError("host validation failed before dispatch")
            return await original(lease)

        state.host.coordinator.check = check
        try:
            async with producing(state.runtime, call.run_id):
                if rejection == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await executor.execute(call, tool_context)
                else:
                    result = await executor.execute(call, tool_context)
                    assert result.executor_started is False
                    assert result.code is not None
            assert broker.calls == []
            assert (await rows(state))[0]["status"] == "released"
            state.actors["owner"] = replace(state.actors["owner"], generation=1)
            await assert_read_can_enter(state, state.ids[1])
        finally:
            await service.close()


async def test_cancel_waiting_native_request_does_not_isolate_holder(tmp_path):
    async with setup(tmp_path) as state:
        service, broker, operations, values, call, tool_context, executor = await native(
            state, state.ids[1], expected_generation=1,
        )
        entered, release = asyncio.Event(), asyncio.Event()
        definition = spec()

        async def holder():
            hold_call = invocation(state.ids[0], definition, "held-until-cancel")
            async with producing(state.runtime, hold_call.run_id):
                with _calling(hold_call):
                    async with state.host.effect_scope(
                        hold_call, definition, Parameters(), context(),
                    ):
                        entered.set()
                        await release.wait()

        async def waiter():
            async with producing(state.runtime, call.run_id):
                return await executor.execute(call, replace(tool_context, timeout=None))

        holder_task = asyncio.create_task(holder())
        await asyncio.wait_for(entered.wait(), 3)
        task = asyncio.create_task(waiter())
        try:
            async with asyncio.timeout(3):
                while not any(row["status"] == "waiting" for row in await rows(state)):
                    state.host.coordinator.changed.clear()
                    if any(row["status"] == "waiting" for row in await rows(state)):
                        break
                    await state.host.coordinator.changed.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            resources = await rows(state)
            assert sorted(row["status"] for row in resources) == ["cancelled", "held"]
            assert broker.calls == []
            release.set()
            await holder_task
            await assert_read_can_enter(state, state.ids[2])
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, holder_task, return_exceptions=True)
            await service.close()
