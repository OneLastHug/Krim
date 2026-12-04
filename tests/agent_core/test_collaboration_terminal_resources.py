"""Real terminal orchestration and SQLite job ledgers with synthetic runtime units."""
from __future__ import annotations

from dataclasses import replace

from test_collaboration_resource_host import (
    context,
    invocation,
    producing,
    rows,
    setup,
    spec,
)
from test_dev_terminal_backend import MockRuntime, RecordingWorker

from krim_agent.dev_terminal.backend import TerminalBackend
from krim_agent.dev_terminal.client import WorkerClient
from krim_agent.development.contracts import (
    AuthorizationRef,
    CommandRequest,
    OperationIdentity,
    RunOwnership,
)
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.pipeline import Scope
from krim_agent.tools.registry import ToolRegistry


async def test_terminal_background_job_stays_held_until_verified_cancel(tmp_path):
    async with setup(tmp_path) as state:
        backend_runtime, worker = MockRuntime(), RecordingWorker()

        async def authorize(request, action):
            assert request.environment.project_id == state.project

        terminal = TerminalBackend(
            state.development.processes, backend_runtime, WorkerClient(worker), authorize=authorize,
        )

        async def launch(record):
            # The process ledger exists, but no runtime unit has been prepared.
            assert backend_runtime.prepared == 0
            await state.host.bind_job(kind="development", operation_id=record.request.operation_id)

        async def saved(record):
            await state.host.reconcile_development(record, probe=False)

        async def stopped(record, status):
            assert status.state == "exited" and status.execution_id == record.execution_id
            await state.host.reconcile_development(record, stopped=status, probe=False)

        async def stdin(record):
            await state.host.check_job(
                kind="development", operation_id=record.request.operation_id, write=True,
            )

        terminal.before_launch, terminal.before_stdin = launch, stdin
        terminal.on_stopped = stopped
        state.development.processes.on_saved = saved
        run_id = state.ids[0]
        handles = []

        async def effect(call, parsed, tool_context):
            request = CommandRequest(
                operation_id="terminal-job", environment=state.dev_environment,
                ownership=RunOwnership(owner_id="owner", session_id=state.session, run_id=run_id),
                authorization=AuthorizationRef(
                    actor_id="owner", actor_generation=1, project_id=state.project,
                    arguments_digest="a" * 64,
                ), command="fixture", wait_seconds=0,
            )
            identity = OperationIdentity(
                operation_id=request.operation_id, call_id=call.call_id,
                environment=request.environment, ownership=request.ownership,
                request_digest="b" * 64,
            )
            await state.development.operations.admit(identity)
            await state.development.operations.bind_command(identity, request)
            handles.append(await terminal.submit(request))
            return {"process_id": handles[-1].process_id}

        async def policy(call):
            return "allow"

        definition = replace(spec(), scoped_executor=effect)
        executor = ToolExecutor(
            ToolRegistry((definition,)), policy, effect_scope=state.host.effect_scope,
        )
        workspace = Scope(
            frame=None, access=None, operations=None, check=lambda: None, initial_deadline=None,
        )
        async with producing(state.runtime, run_id):
            result = await executor.execute(
                invocation(run_id, definition), context(timeout=5, scope=workspace),
            )
            assert result.status == "ok", result
            persisted = await rows(state)
            job = next(row for row in persisted if row["job_id"] == "development:terminal-job")
            assert job["status"] == "job" and job["lease_epoch"] == 2
            assert backend_runtime.prepared == 1

            async def input_effect(call, parsed, tool_context):
                await terminal.write_stdin(handles[0], "input")
                return {"written": True}

            input_spec = replace(
                spec("write_stdin", risk="write", capability="write"),
                scoped_executor=input_effect,
            )
            input_executor = ToolExecutor(
                ToolRegistry((input_spec,)), policy, effect_scope=state.host.effect_scope,
            )
            input_call = replace(
                invocation(run_id, input_spec, "stdin"),
                arguments_json='{"process_id":"' + handles[0].process_id + '"}',
            )
            assert (await input_executor.execute(
                input_call, context(timeout=5, scope=workspace),
            )).status == "ok"
            assert len([p for p in worker.payloads if p["action"] == "stdin"]) == 1
            assert (await state.host.coordinator.inspect(job["id"]))["status"] == "job"

        # Host cleanup deliberately has no live producer. Its exact backend stop
        # receipt is sufficient to settle only this already-bound process job.
        assert (await terminal.cancel(handles[0])).state == "cancelled"
        assert (await state.host.coordinator.inspect(job["id"]))["status"] == "released"
        assert backend_runtime.prepared == 1 and backend_runtime.cancel_calls
