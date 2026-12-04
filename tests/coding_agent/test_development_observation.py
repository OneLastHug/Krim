"""C2 observation contract on real storage: the exact admitted operation.

``ProcessRecords.by_operation`` is exercised against real SQLite rows created
through the public admit/bind/reserve path. ``DevelopmentService.observe`` runs
on a real store, identities, sandbox and repositories; the ONLY replaced piece
is ``service.terminal``, an observation boundary that exposes exactly
``inspect``/``read_output`` (I/O fault injection) and cannot submit, write
stdin or cancel — its call log proves observe never dispatches anything.
Observation absence stays unknown: no process row is never reported as
"not executed", log EOF is never reported as result completeness, and a
revocation discovered mid-I/O propagates without leaking evidence.
"""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from krim_agent.accounts.service import IdentityService
from krim_agent.agent_sdk.host import CURRENT_OPERATION
from krim_agent.config import Settings
from krim_agent.context.types import ContextPolicy
from krim_agent.contracts import RunRequest, ServiceError, fingerprint, parse_json
from krim_agent.development.contracts import (
    AuthorizationRef,
    CommandRequest,
    EnvironmentHandle,
    OperationIdentity,
    OutputPage,
    RunOwnership,
)
from krim_agent.development.ports import EnvironmentRecord, command_digest
from krim_agent.development.service import (
    DevelopmentConfiguration,
    DevelopmentScope,
    DevelopmentService,
)
from krim_agent.project_access.policy import resolve_project_access, set_project_access
from krim_agent.runtime.contracts import ExecutionBudget
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.service import SandboxService
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import Invocation
from krim_agent.tools.outcomes import HostToolError
from krim_agent.tools.pipeline import CURRENT
from tests.coding_agent.test_development_storage import prepare


async def test_by_operation_joins_the_exact_admitted_process(tmp_path: Path) -> None:
    store, repositories, _record, request = await prepare(tmp_path / "dev.sqlite")
    try:
        identity = OperationIdentity(
            operation_id=request.operation_id, call_id="call-1",
            environment=request.environment, ownership=request.ownership,
            request_digest=fingerprint({"request": request.operation_id}),
        )
        await repositories.operations.admit(identity)
        await repositories.operations.bind_command(identity, request)
        reserved = await repositories.processes.reserve(request, command_digest(request))
        found = await repositories.processes.by_operation(identity)
        assert found is not None
        assert found.handle.process_id == reserved.record.handle.process_id
        assert found.handle.operation_id == identity.operation_id
        assert found.handle.ownership == identity.ownership
        assert found.request_digest == command_digest(request)
        assert await repositories.processes.by_operation(identity) == found
    finally:
        await store.close()


async def test_by_operation_without_a_process_row_is_none_not_not_executed(tmp_path: Path) -> None:
    store, repositories, _record, request = await prepare(tmp_path / "dev.sqlite")
    try:
        admitted = OperationIdentity(
            operation_id=request.operation_id, call_id="call-1",
            environment=request.environment, ownership=request.ownership,
            request_digest=fingerprint({"request": request.operation_id}),
        )
        never = OperationIdentity(
            operation_id="command-2", call_id="call-2",
            environment=request.environment, ownership=request.ownership,
            request_digest=fingerprint({"request": "command-2"}),
        )
        await repositories.operations.admit(admitted)
        # Admitted without a process AND never admitted at all: both reads
        # answer None. Neither may be read as "the command did not run".
        assert await repositories.processes.by_operation(admitted) is None
        assert await repositories.processes.by_operation(never) is None
    finally:
        await store.close()


async def test_by_operation_rejects_command_digest_drift(tmp_path: Path) -> None:
    store, repositories, _record, request = await prepare(tmp_path / "dev.sqlite")
    try:
        identity = OperationIdentity(
            operation_id=request.operation_id, call_id="call-1",
            environment=request.environment, ownership=request.ownership,
            request_digest=fingerprint({"request": request.operation_id}),
        )
        await repositories.operations.admit(identity)
        await repositories.operations.bind_command(identity, request)
        await repositories.processes.reserve(request, command_digest(request))
        drifted = request.model_copy(update={"command": "printf changed"})
        with pytest.raises(ServiceError, match="key_conflict"):
            await repositories.operations.bind_command(identity, drifted)
        # The public mutation already rejects drift. Observation still returns
        # the one original command and cannot inherit the rejected replacement.
        original = await repositories.processes.by_operation(identity)
        assert original is not None and original.request == request
    finally:
        await store.close()


async def test_by_operation_rejects_identity_drift(tmp_path: Path) -> None:
    store, repositories, _record, request = await prepare(tmp_path / "dev.sqlite")
    try:
        identity = OperationIdentity(
            operation_id=request.operation_id, call_id="call-1",
            environment=request.environment, ownership=request.ownership,
            request_digest=fingerprint({"request": request.operation_id}),
        )
        await repositories.operations.admit(identity)
        await repositories.operations.bind_command(identity, request)
        await repositories.processes.reserve(request, command_digest(request))
        session_drift = identity.model_copy(update={
            "ownership": identity.ownership.model_copy(update={"session_id": "other"}),
        })
        with pytest.raises(ServiceError, match="key_conflict"):
            await repositories.processes.by_operation(session_drift)
        generation_drift = identity.model_copy(update={
            "environment": identity.environment.model_copy(update={"generation": 2}),
        })
        with pytest.raises(ServiceError, match="tool_binding_changed"):
            await repositories.processes.by_operation(generation_drift)
    finally:
        await store.close()


class ObservationTerminal:
    """The single replaced boundary: controlled process/log I/O for observe().

    Only ``inspect`` and ``read_output`` exist; every call is recorded and any
    other attribute (submit/write_stdin/cancel/…) raises, so a regression that
    dispatches from observation fails the test instead of passing silently.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.handles: dict[str, Any] = {}
        self.pages: dict[str, OutputPage] = {}
        self.on_inspect: Any = None

    async def inspect(self, handle: Any) -> Any:
        self.calls.append(("inspect", handle.process_id))
        if self.on_inspect is not None:
            await self.on_inspect()
        return self.handles.get(handle.process_id, handle)

    async def read_output(self, handle: Any, cursor: int) -> OutputPage:
        self.calls.append(("read_output", handle.process_id, cursor))
        page = self.pages.get(handle.process_id)
        if page is None:
            raise ServiceError("not_found", 404)
        return page

    def __getattr__(self, name: str) -> Any:
        raise AssertionError("observe must not touch terminal." + name)


async def observe_harness(tmp_path: Path) -> SimpleNamespace:
    store = await SQLiteStore.open(tmp_path / "observation.sqlite")
    identities = await IdentityService.open(store)
    boot = await identities.bootstrap("observation test", request_key="boot")
    actor = identities.authenticate("Bearer " + str(boot.token))
    sandbox = SandboxService(store, identities, SandboxConfiguration())
    try:
        project = await sandbox.create_project(actor, {
            "workspace_id": actor.memberships[0].workspace_id, "title": "observation",
        }, request_key="project")
        settings = Settings(history_compaction=False)
        target = {"fixture": True, "tools": []}
        session = await session_sql.create_session(
            store, actor.memberships[0].workspace_id, actor.principal_id,
            SessionCreate(request_key="session"), target, ContextPolicy(), settings,
        )
        turn = await session_sql.submit(
            store, session.id,
            TurnRequest(text="run", request_key="turn", expected_revision=0), settings,
        )
        run, _ = await store.begin_turn_run(
            turn.id, RunRequest(text="run", request_key="ac-turn." + turn.id), target, settings,
        )
        await store.set_running(run.id)
        environment = EnvironmentHandle(
            owner_id=actor.principal_id, project_id=project["project_id"],
            environment_id="dev-env", generation=1, state="ready",
        )
        ownership = RunOwnership(
            owner_id=actor.principal_id, session_id=session.id, run_id=run.id,
        )
        content = tmp_path / "project-content"
        content.mkdir(exist_ok=True)
        info = content.stat()
        private = tmp_path / "private"
        (private / "supervisor").mkdir(mode=0o700, parents=True, exist_ok=True)
        service = DevelopmentService(store, identities, sandbox, DevelopmentConfiguration(
            image_id="sha256:" + "b" * 64, broker_environments_root=tmp_path / "environments",
            private_state_root=private,
        ))
        record = EnvironmentRecord(
            environment, "sha256:" + "b" * 64, content, info.st_dev, info.st_ino,
            max_processes=4, resource_policy="limited",
        )
        await service.repositories.environments.register(record)
        terminal = ObservationTerminal()
        service.terminal = terminal
        request = CommandRequest(
            operation_id="command-1", environment=environment, ownership=ownership,
            authorization=AuthorizationRef(
                actor_id=actor.principal_id, actor_generation=actor.generation,
                project_id=project["project_id"], arguments_digest="a" * 64,
            ),
            command="printf ready",
        )
        return SimpleNamespace(
            store=store, identities=identities, sandbox=sandbox, service=service,
            terminal=terminal, actor=actor, workspace=actor.memberships[0].workspace_id,
            environment=environment, ownership=ownership, request=request,
        )
    except BaseException:
        await sandbox.close()
        await identities.close()
        await store.close()
        raise


async def close_harness(harness: SimpleNamespace) -> None:
    await harness.sandbox.close()
    await harness.identities.close()
    await harness.store.close()


def observation(harness: SimpleNamespace, identity: OperationIdentity | None, call: Invocation):
    scope = DevelopmentScope(
        harness.actor, harness.workspace, harness.environment, harness.ownership,
        harness.service, lambda: None, ExecutionBudget(None), invocation=call,
    )

    @asynccontextmanager
    async def bound():
        tokens = (CURRENT.set(scope), CURRENT_OPERATION.set(identity))
        try:
            yield
        finally:
            CURRENT_OPERATION.reset(tokens[1])
            CURRENT.reset(tokens[0])

    return bound()


def invocation(harness: SimpleNamespace) -> Invocation:
    return Invocation(
        run_id=harness.ownership.run_id, call_id="call-1", span_id="span-1", step_index=0,
        name="shell", arguments_json='{"command": "printf ready"}', tool_hash="t" * 64,
    )


def identity_for(harness: SimpleNamespace, call: Invocation) -> OperationIdentity:
    return OperationIdentity(
        operation_id="command-1", call_id=call.call_id, environment=harness.environment,
        ownership=harness.ownership,
        request_digest=fingerprint({
            "name": call.name, "args": parse_json(call.arguments_json),
            "tool_hash": call.tool_hash,
        }),
    )


async def test_observe_without_an_effect_identity_answers_none(tmp_path: Path) -> None:
    harness = await observe_harness(tmp_path)
    try:
        call = invocation(harness)
        async with observation(harness, None, call):
            assert await harness.service.observe(call) is None
        assert harness.terminal.calls == []
    finally:
        await close_harness(harness)


async def test_observe_unadmitted_operation_is_absence_not_not_executed(tmp_path: Path) -> None:
    harness = await observe_harness(tmp_path)
    try:
        call = invocation(harness)
        identity = identity_for(harness, call)
        async with observation(harness, identity, call):
            assert await harness.service.observe(call) is None
        assert await harness.service.repositories.operations.lookup(identity) is None
        assert harness.terminal.calls == []
    finally:
        await close_harness(harness)


async def test_observe_accepted_operation_without_a_process_stays_unknown(tmp_path: Path) -> None:
    harness = await observe_harness(tmp_path)
    try:
        call = invocation(harness)
        identity = identity_for(harness, call)
        await harness.service.repositories.operations.admit(identity)
        await harness.service.repositories.operations.bind_command(identity, harness.request)
        async with observation(harness, identity, call):
            result = await harness.service.observe(call)
        assert result["operation_id"] == "command-1"
        assert result["call_id"] == "call-1"
        assert result["operation_state"] == "accepted"
        assert result["executor_started"] is None
        assert result["result_available"] is None
        assert result["output_complete"] is False
        assert "process_id" not in result
        receipt = await harness.service.repositories.operations.lookup(identity)
        assert receipt is not None and receipt.state == "accepted"
        assert harness.terminal.calls == []
    finally:
        await close_harness(harness)


async def test_observe_log_eof_is_not_result_completeness(tmp_path: Path) -> None:
    harness = await observe_harness(tmp_path)
    try:
        call = invocation(harness)
        identity = identity_for(harness, call)
        await harness.service.repositories.operations.admit(identity)
        await harness.service.repositories.operations.bind_command(identity, harness.request)
        reserved = await harness.service.repositories.processes.reserve(
            harness.request, command_digest(harness.request),
        )
        process_id = reserved.record.handle.process_id
        harness.terminal.handles[process_id] = reserved.record.handle.model_copy(
            update={"state": "running"},
        )
        harness.terminal.pages[process_id] = OutputPage(
            process_id=process_id, cursor=0, next_cursor=6, text="ready\n", eof=False,
        )
        async with observation(harness, identity, call):
            running = await harness.service.observe(call)
        assert running["process_id"] == process_id
        assert running["process"]["state"] == "running"
        assert running["output_complete"] is False
        assert running["result_available"] is None
        harness.terminal.handles[process_id] = reserved.record.handle.model_copy(
            update={"state": "exited", "exit_code": 0},
        )
        harness.terminal.pages[process_id] = OutputPage(
            process_id=process_id, cursor=0, next_cursor=6, text="ready\n",
            truncated=True, eof=True,
        )
        async with observation(harness, identity, call):
            exited = await harness.service.observe(call)
        # Exit code and log EOF are process/output facts. The tool result stays
        # unverified and observation never repairs the operation receipt.
        assert exited["process"]["state"] == "exited"
        assert exited["output_complete"] is False
        assert exited["result_available"] is None
        assert exited["executor_started"] is None
        assert exited["verification"] == "not_evaluated"
        assert exited["output"]["truncated"] is True
        receipt = await harness.service.repositories.operations.lookup(identity)
        assert receipt is not None and receipt.state == "accepted"
        assert harness.terminal.calls == [
            ("inspect", process_id), ("read_output", process_id, 0),
        ] * 2
    finally:
        await close_harness(harness)


@pytest.mark.parametrize(
    "drift",
    [
        "call_id",
        "ownership",
        "environment",
        "request_digest",
    ],
)
async def test_observe_rejects_identity_drift_without_touching_io(
    tmp_path: Path, drift: str,
) -> None:
    harness = await observe_harness(tmp_path)
    try:
        call = invocation(harness)
        identity = identity_for(harness, call)
        if drift == "call_id":
            drifted = identity.model_copy(update={"call_id": "call-other"})
        elif drift == "ownership":
            drifted = identity.model_copy(update={
                "ownership": identity.ownership.model_copy(update={"session_id": "other"}),
            })
        elif drift == "environment":
            drifted = identity.model_copy(update={
                "environment": identity.environment.model_copy(update={"generation": 2}),
            })
        else:
            drifted = identity.model_copy(update={"request_digest": fingerprint({"x": 1})})
        async with observation(harness, drifted, call):
            with pytest.raises(HostToolError) as raised:
                await harness.service.observe(call)
        assert raised.value.code == "facts_corrupt"
        assert raised.value.origin == "authority"
        assert harness.terminal.calls == []
    finally:
        await close_harness(harness)


async def test_observe_mid_io_revocation_propagates_without_evidence(tmp_path: Path) -> None:
    harness = await observe_harness(tmp_path)
    try:
        call = invocation(harness)
        identity = identity_for(harness, call)
        await harness.service.repositories.operations.admit(identity)
        await harness.service.repositories.operations.bind_command(identity, harness.request)
        reserved = await harness.service.repositories.processes.reserve(
            harness.request, command_digest(harness.request),
        )
        snapshot = await harness.store.work_read(lambda conn: resolve_project_access(
            conn, harness.actor, harness.environment.project_id,
        ))
        revision = snapshot.revision

        async def revoke_owner() -> None:
            async def write(conn: Any) -> None:
                await set_project_access(
                    conn, harness.actor, harness.environment.project_id,
                    harness.actor.principal_id, "none", expected_revision=revision,
                )
            await harness.store._write(write)

        harness.terminal.on_inspect = revoke_owner
        async with observation(harness, identity, call):
            with pytest.raises(HostToolError) as raised:
                await harness.service.observe(call)
        # The failure comes from the post-I/O authority recheck, not from a
        # swallowed ordinary error, and no observation dict escapes.
        assert raised.value.origin == "observation"
        assert harness.terminal.calls == [("inspect", reserved.record.handle.process_id)]
    finally:
        await close_harness(harness)
