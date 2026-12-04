from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from test_dev_environment_execution import execution_env as execution_env
from test_dev_environment_execution import prepare_and_persist
from test_dev_terminal_backend import stdin_payloads
from test_dev_terminal_backend import stream_stack as stream_stack
from test_dev_terminal_client import command
from test_sandbox_command import approval, command_app, finished

from krim_agent.contracts import ServiceError
from krim_agent.development.ports import command_digest
from krim_agent.storage.sandbox_models import sandbox_operations
from tests.coding_agent.test_development_storage import prepare


async def test_fresh_process_transfers_before_launch_and_replay_does_not_transfer(stream_stack):
    backend, repository, runtime, worker, _ = stream_stack
    transfers = []

    async def transfer(record):
        assert runtime.prepared == 0 and worker.payloads == []
        assert record.handle.state == "accepted" and record.execution_id is None
        assert repository.records[record.handle.process_id] == record
        transfers.append(record.request.operation_id)

    backend.before_launch = transfer
    request = command(wait_seconds=0)
    first = await backend.submit(request)
    second = await backend.submit(request)
    assert first.process_id == second.process_id
    assert runtime.prepared == 1 and transfers == [request.operation_id]


async def test_failed_transfer_never_launches_and_reserved_operation_never_replays(stream_stack):
    backend, repository, runtime, worker, _ = stream_stack

    async def deny(record):
        raise ServiceError("permission_denied", 403)

    backend.before_launch = deny
    request = command(wait_seconds=0)
    with pytest.raises(ServiceError, match="permission_denied"):
        await backend.submit(request)
    assert runtime.prepared == 0 and worker.payloads == []
    assert len(repository.records) == 1
    replay = await backend.submit(request)
    assert replay.state == "unknown" and runtime.prepared == 0


async def test_stdin_checks_each_chunk_but_stop_uses_cleanup_channel(stream_stack):
    backend, _, runtime, worker, _ = stream_stack
    checks, proofs = [], []
    denied = False

    async def stopped(record, status):
        assert record.execution_id == status.execution_id and status.state == "exited"
        assert record.handle.state == "cancelled"
        proofs.append(record.request.operation_id)

    backend.on_stopped = stopped

    async def check(record):
        if denied:
            raise ServiceError("permission_denied", 403)
        assert record.handle.state == "running"
        checks.append(record.request.operation_id)

    backend.before_stdin = check
    handle = await backend.submit(command(wait_seconds=0), stdin_chunks=["initial"])
    assert len(checks) == len(stdin_payloads(worker)) == 1
    await backend.write_stdin(handle, "x" * 17000)
    assert len(checks) == len(stdin_payloads(worker)) == 4
    denied = True
    with pytest.raises(ServiceError, match="permission_denied"):
        await backend.write_stdin(handle, "forbidden")
    assert len(stdin_payloads(worker)) == 4
    assert (await backend.cancel(handle)).state == "cancelled"
    assert runtime.cancel_calls and proofs == [handle.operation_id]


async def test_process_saved_callback_reads_committed_record_without_store_reentry(tmp_path):
    store, repositories, _, request = await prepare(tmp_path / "saved.sqlite")
    try:
        original = (await repositories.processes.reserve(request, command_digest(request))).record
        observed = []

        async def saved(record):
            current = await asyncio.wait_for(
                repositories.processes.get(record.handle.process_id), 2,
            )
            assert current == record
            observed.append(current.handle.state)

        repositories.processes.on_saved = saved
        updated = replace(
            original, revision=original.revision + 1,
            handle=original.handle.model_copy(update={"state": "unknown"}),
        )
        assert await repositories.processes.save(original, updated) == updated
        assert observed == ["unknown"]

        async def failed_observer(record):
            raise ServiceError("execution_unknown")

        repositories.processes.on_saved = failed_observer
        terminal = replace(
            updated, revision=updated.revision + 1,
            handle=updated.handle.model_copy(update={"state": "cancelled"}),
        )
        with pytest.raises(ServiceError, match="execution_unknown"):
            await repositories.processes.save(updated, terminal)
        assert await repositories.processes.get(original.handle.process_id) == terminal
    finally:
        await store.close()


async def test_environment_stop_provides_verified_proof_before_unit_removal(execution_env):
    executions, backend, _, processes, runner, record, request, process = execution_env
    execution = await prepare_and_persist(
        executions, processes, request, process.handle.process_id,
    )
    spec, _, _ = runner.containers[execution.execution_id]
    runner.containers[execution.execution_id] = (spec, "running", None)
    proofs = []

    async def stopped(saved, status):
        assert saved == await processes.get(process.handle.process_id)
        assert saved.execution_id == status.execution_id == execution.execution_id
        assert saved.handle.state == "cancelled" and status.state == "exited"
        assert execution.execution_id in runner.containers
        assert execution.execution_id not in runner.removed
        proofs.append(status)

    backend.on_stopped = stopped
    await backend.stop(record.environment)
    assert len(proofs) == 1 and execution.execution_id in runner.removed


async def test_sandbox_transfer_precedes_rpc_and_settlement_reads_committed_ledger(
    tmp_path, wire, monkeypatch,
):
    from sqlalchemy import select

    async with command_app(tmp_path, wire, monkeypatch) as (app, broker, _, _, run, request):
        transfers, settled = [], []

        async def before(operation_id):
            assert broker.starts == []
            row = await app.store.work_read(lambda conn: conn.scalar(
                select(sandbox_operations.c.status).where(
                    sandbox_operations.c.operation_id == operation_id,
                ),
            ))
            assert row == "intent"
            transfers.append(operation_id)

        async def after(operation_id):
            row = await asyncio.wait_for(app.store.work_read(lambda conn: conn.execute(
                select(sandbox_operations).where(
                    sandbox_operations.c.operation_id == operation_id,
                ),
            )), 2)
            record = row.mappings().one()
            assert record["status"] == "completed"
            assert record["result"]["receipt"]["cleanup"] == "clean"
            settled.append(operation_id)

        app.sandbox.resource_before_launch = before
        app.sandbox.resource_after_settle = after
        await app.service.reply_approval(run, request["request_id"], approval(request))
        assert (await finished(app, run)).status == "completed"
        assert len(transfers) == len(broker.starts) == 1
        assert settled and set(settled) == set(transfers)
