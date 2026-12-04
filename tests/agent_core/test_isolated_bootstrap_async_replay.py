"""Durable async bootstrap result: record once, recover without re-dispatch."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import pytest

from krim_agent.contracts import ServiceError, ToolObservation, fingerprint, parse_json
from krim_agent.development.contracts import (
    EnvironmentHandle,
    OperationAdmission,
    OperationIdentity,
    OperationReceipt,
    RunOwnership,
)
from krim_agent.development.service import OutputInput, ProcessInput, ShellInput
from krim_agent.subagents.isolated_bootstrap import prepare_isolated_workspace
from krim_agent.subagents.workspace import WorkspaceAssignment, workspace_directory
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.executor import Admission

DIRECTORY = workspace_directory("a1")
ENVIRONMENT = EnvironmentHandle(
    owner_id="owner", project_id="proj-1", environment_id="dev-1",
    generation=1, state="ready",
)
OWNERSHIP = RunOwnership(owner_id="owner", session_id="session:1", run_id="run-1")
MANIFEST = (
    '{"mode": "worktree", "head": "' + "0" * 40
    + '", "copied": 3, "skipped": 0, "truncated": false}'
)
GOOD_OUTPUT = "prep\n" + MANIFEST + "\n"
RESULT_FORMAT = "isolated-bootstrap-result/1"
CALL_ID = "bootstrap-run-1"
OPERATION_ID = "op-bootstrap-run-1"


def _assignment() -> dict[str, Any]:
    return {
        "mode": "isolated_write", "agent_id": "a1",
        "source_project_id": "proj-1", "workspace_project_id": "proj-1",
        "directory": DIRECTORY, "baseline_fingerprint": "0" * 64,
        "input_version": 1,
    }


def _identity() -> OperationIdentity:
    return OperationIdentity(
        operation_id=OPERATION_ID, call_id=CALL_ID,
        environment=ENVIRONMENT, ownership=OWNERSHIP,
        request_digest="1" * 64,
    )


def _receipt(state: str) -> OperationReceipt:
    return OperationReceipt(
        identity=_identity(), state=state,  # type: ignore[arg-type]
        result_ref=CALL_ID if state == "completed" else None,
    )


def _result_value(output: dict[str, Any]) -> dict[str, Any]:
    return {"state": "exited", "exit_code": 0, "output": output}


def _evidence(
    *, process_id: str = "proc-async", output: dict[str, Any] | None = None,
    **changes: Any,
) -> dict[str, Any]:
    if output is None:
        output = {"text": GOOD_OUTPUT, "eof": True, "truncated": False}
    data: dict[str, Any] = {
        "format": RESULT_FORMAT,
        "operation_id": OPERATION_ID,
        "call_id": CALL_ID,
        "request_digest": "1" * 64,
        "environment": ENVIRONMENT.model_dump(mode="json"),
        "ownership": OWNERSHIP.model_dump(mode="json"),
        "process_id": process_id,
        "state": "exited",
        "exit_code": 0,
        "output": output,
        "complete": True,
        "result_fingerprint": fingerprint(_result_value(output)),
    }
    data.update(changes)
    return data


def _running_end(*, process_id: str = "proc-async", **value_changes: Any) -> dict[str, Any]:
    value = {
        "state": "running", "exit_code": None,
        "process_id": process_id, "output": None,
    }
    value.update(value_changes)
    return ToolObservation(
        call_id=CALL_ID, name="shell", step_index=0, span_id="span-1",
        arguments={}, status="ok", decision="allow", executor_started=True,
        result_available=True, value=value,
    ).model_dump(mode="json")


def _observation(name: str, value: dict[str, Any]) -> Any:
    return ToolObservation(
        call_id=f"obs-{name}", name=name, step_index=0, span_id="span-1",
        arguments={}, status="ok", decision="allow", executor_started=True,
        result_available=True, value=value,
    )


class _Store:
    def __init__(self, events: list[Any] | None = None) -> None:
        self.events = list(events or ())
        self.appended: list[tuple[str, dict[str, Any]]] = []
        self.checkpoints: list[tuple[dict[str, Any], str]] = []

    async def snapshot(self, run_id: str) -> Any:
        return SimpleNamespace(events=self.events)

    async def append(self, run_id: str, kind: str, data: dict[str, Any]) -> None:
        self.appended.append((kind, data))
        self.events.append(SimpleNamespace(kind=kind, data=data))

    async def write_checkpoint(self, run_id: str, checkpoint: dict, stored: str) -> None:
        self.checkpoints.append((checkpoint, stored))


class _Operations:
    def __init__(self, receipt: OperationReceipt | None = None) -> None:
        self.receipt = receipt
        self.looked: list[OperationIdentity] = []
        self.admitted: list[OperationIdentity] = []
        self.saved: list[OperationReceipt] = []

    async def lookup(self, identity: OperationIdentity) -> OperationReceipt | None:
        self.looked.append(identity)
        return self.receipt

    async def admit(self, identity: OperationIdentity) -> OperationAdmission:
        self.admitted.append(identity)
        return OperationAdmission(
            receipt=OperationReceipt(identity=identity, state="accepted"),
            execute=True,
        )

    async def save_receipt(self, receipt: OperationReceipt) -> None:
        self.saved.append(receipt)
        self.receipt = receipt


class _Executor:
    def __init__(self, observations: dict[str, list[Any]] | None = None) -> None:
        self._observations = observations or {}
        self.registry = SimpleNamespace(get=self._get)
        self.admitted: list[Invocation] = []
        self.executed: list[Invocation] = []

    def _get(self, name: str) -> ToolSpec:
        return _specs()[name]

    async def admit(
        self, invocation: Invocation, context: Any, *, timeout_seconds: Any,
    ) -> Admission:
        self.admitted.append(invocation)
        spec = self._get(invocation.name)
        return Admission(
            spec=spec,
            parsed=spec.parameters.model_validate(parse_json(invocation.arguments_json)),
            decision="allow",
        )

    async def execute(
        self, invocation: Invocation, context: Any, admission: Admission,
    ) -> Any:
        self.executed.append(invocation)
        return self._observations[invocation.name].pop(0)


async def _unavailable(*args: Any) -> Any:
    raise ServiceError("workspace_contract_required")


def _specs() -> dict[str, ToolSpec]:
    defs = (
        ("shell", ShellInput, "exec", "command"),
        ("process_status", ProcessInput, "read", "read"),
        ("read_output", OutputInput, "read", "read"),
    )
    return {
        name: ToolSpec(
            name=name, parameters=parameters, executor=_unavailable,
            output_schema={"type": "object"}, version="development/1",
            implementation_digest=hashlib.sha256(name.encode()).hexdigest(),
            risk=risk, scoped_executor=_unavailable, capability=capability,
            description=name,
        )
        for name, parameters, risk, capability in defs
    }


class _Budget:
    remaining: float | None = 30.0
    deadline: float | None = None


async def _run(
    executor: Any, store: Any, operations: Any, *, emitted: list | None = None,
) -> list:
    emitted = emitted if emitted is not None else []

    async def emit(kind: str, data: dict[str, Any]) -> None:
        emitted.append((kind, data))

    await prepare_isolated_workspace(
        run_id="run-1", store=store, operations=operations,
        executor=executor, context=object(), environment=ENVIRONMENT,
        ownership=OWNERSHIP, emit=emit,
        approval_request=lambda invocation, remaining: {
            "request_id": "req-1", "call_id": invocation.call_id,
        },
        resume=None, budget=_Budget(),
        assignment=WorkspaceAssignment.model_validate(_assignment()),
        task_id="task-1",
    )
    return emitted


def _async_success_executor() -> _Executor:
    return _Executor({
        "shell": [_observation("shell", {
            "state": "running", "exit_code": None,
            "process_id": "proc-async", "output": None,
        })],
        "process_status": [_observation("process_status", {
            "process_id": "proc-async", "state": "exited", "exit_code": 0,
        })],
        "read_output": [_observation("read_output", {
            "process_id": "proc-async", "cursor": 0, "next_cursor": 0,
            "text": GOOD_OUTPUT, "eof": True, "truncated": False,
        })],
    })


async def test_async_success_persists_full_result_before_completing() -> None:
    executor = _async_success_executor()
    store, operations = _Store(), _Operations()
    emitted = await _run(executor, store, operations)

    assert operations.saved[-1].state == "completed"
    assert operations.saved[-1].result_ref == CALL_ID
    assert [kind for kind, _ in store.appended] == ["bootstrap_result"]
    evidence = store.appended[0][1]
    assert evidence["format"] == RESULT_FORMAT
    assert evidence["process_id"] == "proc-async"
    assert evidence["complete"] is True
    assert evidence["output"]["text"] == GOOD_OUTPUT
    assert evidence["result_fingerprint"] == fingerprint(_result_value(evidence["output"]))
    assert emitted[-1][0] == "workspace_prepared"
    assert emitted[-1][1]["replayed"] is False


async def test_completed_async_recovery_uses_evidence_without_rerun() -> None:
    store = _Store([
        SimpleNamespace(kind="tool_end", data=_running_end()),
        SimpleNamespace(kind="bootstrap_result", data=_evidence()),
    ])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    emitted = await _run(executor, store, operations)

    assert executor.executed == [] and executor.admitted == []
    assert operations.saved == []
    assert emitted[-1][0] == "workspace_prepared"
    assert emitted[-1][1]["replayed"] is True
    assert emitted[-1][1]["directory"] == DIRECTORY
    assert emitted[-1][1]["mode"] == "worktree"


async def test_accepted_async_evidence_is_completed_without_rerun() -> None:
    store = _Store([
        SimpleNamespace(kind="tool_end", data=_running_end()),
        SimpleNamespace(kind="bootstrap_result", data=_evidence()),
    ])
    operations = _Operations(_receipt("accepted"))
    executor = _Executor()

    emitted = await _run(executor, store, operations)

    assert executor.executed == [] and executor.admitted == []
    assert operations.saved[-1].state == "completed"
    assert operations.saved[-1].result_ref == CALL_ID
    assert emitted[-1][0] == "workspace_prepared"
    assert emitted[-1][1]["replayed"] is True


async def test_completed_async_without_evidence_is_not_reexecuted() -> None:
    store = _Store([SimpleNamespace(kind="tool_end", data=_running_end())])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    with pytest.raises(ServiceError):
        await _run(executor, store, operations)

    assert executor.executed == [] and executor.admitted == []


async def test_accepted_async_without_evidence_stays_unknown() -> None:
    store = _Store([SimpleNamespace(kind="tool_end", data=_running_end())])
    operations = _Operations(_receipt("accepted"))
    executor = _Executor()

    with pytest.raises(ServiceError) as unknown:
        await _run(executor, store, operations)

    assert unknown.value.code == "execution_unknown"
    assert executor.executed == []
    assert operations.saved == []


def _read_page(**changes: Any) -> dict[str, Any]:
    data = {
        "process_id": "proc-async", "cursor": 0, "next_cursor": 0,
        "text": GOOD_OUTPUT, "eof": True, "truncated": False,
    }
    data.update(changes)
    return data


@pytest.mark.parametrize(
    "page",
    [
        _read_page(process_id="proc-other"),
        _read_page(truncated=True),
        _read_page(text=None),
    ],
)
async def test_async_read_output_page_mismatch_is_rejected_without_evidence(
    page: dict[str, Any],
) -> None:
    executor = _Executor({
        "shell": [_observation("shell", {
            "state": "running", "exit_code": None,
            "process_id": "proc-async", "output": None,
        })],
        "process_status": [_observation("process_status", {
            "process_id": "proc-async", "state": "exited", "exit_code": 0,
        })],
        "read_output": [_observation("read_output", page)],
    })
    store, operations = _Store(), _Operations()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code == "subagent_capability"
    assert store.appended == []
    assert operations.saved == []


async def test_async_process_status_wrong_process_is_rejected() -> None:
    executor = _Executor({
        "shell": [_observation("shell", {
            "state": "running", "exit_code": None,
            "process_id": "proc-async", "output": None,
        })],
        "process_status": [_observation("process_status", {
            "process_id": "proc-other", "state": "exited", "exit_code": 0,
        })],
        "read_output": [],
    })
    store, operations = _Store(), _Operations()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code == "subagent_capability"
    assert store.appended == []
    assert operations.saved == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("environment", {"project_id": "other"}),
        ("ownership", {"owner_id": "other"}),
    ],
)
async def test_completed_async_rejects_initial_handle_identity_mismatch(
    field: str, value: Any,
) -> None:
    store = _Store([
        SimpleNamespace(kind="tool_end", data=_running_end(**{field: value})),
        SimpleNamespace(kind="bootstrap_result", data=_evidence()),
    ])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code == "facts_corrupt"
    assert executor.executed == [] and executor.admitted == []


async def test_completed_async_without_initial_handle_is_rejected() -> None:
    store = _Store([SimpleNamespace(kind="bootstrap_result", data=_evidence())])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code == "facts_corrupt"
    assert executor.executed == [] and executor.admitted == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("process_id", "proc-other"),
        ("result_fingerprint", "0" * 64),
        ("complete", False),
        ("exit_code", 1),
        ("call_id", "bootstrap-other"),
        ("ownership", {"owner_id": "other"}),
        ("environment", {"project_id": "other"}),
        ("request_digest", "2" * 64),
    ],
)
async def test_completed_async_rejects_mismatched_evidence(field: str, value: Any) -> None:
    evidence = _evidence(**{field: value})
    store = _Store([
        SimpleNamespace(kind="tool_end", data=_running_end()),
        SimpleNamespace(kind="bootstrap_result", data=evidence),
    ])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code in {"facts_corrupt", "subagent_capability"}
    assert executor.executed == [] and executor.admitted == []


@pytest.mark.parametrize(
    "output",
    [
        {"text": GOOD_OUTPUT, "eof": True, "truncated": True},
        {"text": GOOD_OUTPUT, "eof": False, "truncated": False},
        {"text": "", "eof": True, "truncated": False},
        {"text": "no manifest here\n", "eof": True, "truncated": False},
    ],
)
async def test_completed_async_rejects_incomplete_or_invalid_output(output: dict[str, Any]) -> None:
    store = _Store([
        SimpleNamespace(kind="tool_end", data=_running_end()),
        SimpleNamespace(kind="bootstrap_result", data=_evidence(output=output)),
    ])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code in {"facts_corrupt", "subagent_capability"}
    assert executor.executed == [] and executor.admitted == []


async def test_duplicate_conflicting_evidence_is_rejected() -> None:
    store = _Store([
        SimpleNamespace(kind="tool_end", data=_running_end()),
        SimpleNamespace(kind="bootstrap_result", data=_evidence()),
        SimpleNamespace(kind="bootstrap_result", data=_evidence(process_id="proc-other")),
    ])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    with pytest.raises(ServiceError) as rejected:
        await _run(executor, store, operations)

    assert rejected.value.code == "facts_corrupt"
    assert executor.executed == []


async def test_sync_completed_path_still_uses_the_original_tool_end() -> None:
    end = ToolObservation(
        call_id=CALL_ID, name="shell", step_index=0, span_id="span-1",
        arguments={}, status="ok", decision="allow", executor_started=True,
        result_available=True,
        value={
            "state": "exited", "exit_code": 0,
            "output": {"text": GOOD_OUTPUT, "eof": True, "truncated": False},
        },
    ).model_dump(mode="json")
    store = _Store([SimpleNamespace(kind="tool_end", data=end)])
    operations = _Operations(_receipt("completed"))
    executor = _Executor()

    emitted = await _run(executor, store, operations)

    assert executor.executed == [] and executor.admitted == []
    assert emitted[-1][0] == "workspace_prepared"
    assert emitted[-1][1]["replayed"] is True
    assert parsed_manifest(emitted[-1][1]) == {
        "mode": "worktree", "head": "0" * 40, "copied": 3,
        "skipped": 0, "truncated": False,
    }


def parsed_manifest(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "mode": payload["mode"], "head": payload["head"],
        "copied": payload["copied"], "skipped": payload["skipped"],
        "truncated": payload["truncated"],
    }
