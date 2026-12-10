"""Fixed action-run adapter: approval parking, replay and terminal persistence."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any

import pytest

from krim_agent.collaboration.workspaces.action_port import DevelopmentActionPort
from krim_agent.collaboration.workspaces.action_runner import (
    RESULT_FORMAT,
    RESULT_KIND,
    PeerActionContext,
    PeerWorkspaceActionRunner,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.development import file_worker
from krim_agent.development.contracts import (
    EnvironmentHandle,
    OperationAdmission,
    OperationIdentity,
    OperationReceipt,
    RunOwnership,
)
from krim_agent.development.file_tools import (
    RemoveInput,
    WriteInput,
    mutation_chunks,
    mutation_command,
    read_text_page,
    worker_source,
)
from krim_agent.development.service import ReadInput
from krim_agent.runtime.contracts import ExecutionBudget
from krim_agent.runtime.recovery import BOOTSTRAP_CHECKPOINT_FORMAT, BootstrapResume
from krim_agent.runtime.sdk_execution import Parked
from krim_agent.subagents.workspace import IntegrationOutcome, WorkspaceIsolation
from krim_agent.tools.core import Invocation
from krim_agent.tools.executor import Admission

PROJECT = "proj-1"
COPY_AGENT = "peer-a1"
ENVIRONMENT = EnvironmentHandle(
    owner_id="owner", project_id=PROJECT, environment_id="dev-1", generation=1, state="ready",
)
OWNERSHIP = RunOwnership(owner_id="owner", session_id="session:1", run_id="action-run")


class FakePort:
    """In-memory project mount with the CAS semantics the isolation domain expects."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.writes: list[str] = []
        self.removes: list[str] = []
        self.unknown_next = False
        self.fail_remove_on: frozenset[str] = frozenset()

    def put(self, path: str, content: str) -> None:
        self.files[path] = content.encode("utf-8")

    @staticmethod
    def _digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        data = self.files.get(f"{project_id}/{path}")
        if data is None:
            raise ServiceError("not_found", 404)
        page = data[offset:offset + limit]
        return {
            "data": base64.b64encode(page).decode("ascii"),
            "sha256": self._digest(data), "size": len(data),
            "eof": offset + len(page) >= len(data),
        }

    async def entries(
        self, project_id: str, path: str, *, offset: int = 0,
    ) -> dict[str, Any]:
        prefix = project_id + "/" + (path.strip("/") + "/" if path not in {".", ""} else "")
        children = {}
        for name in self.files:
            if not name.startswith(prefix):
                continue
            remainder = name[len(prefix):]
            if not remainder:
                continue
            child, separator, _ = remainder.partition("/")
            children[child] = "directory" if separator else "file"
        return {"entries": [{"name": name, "type": children[name]}
                            for name in sorted(children)[offset:offset + 100]]}

    async def git_head(self, project_id: str) -> str | None:
        return None

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if self.unknown_next:
            raise ServiceError("execution_unknown")
        name = f"{project_id}/{path}"
        if expected_sha256 is not None:
            current = self.files.get(name)
            if current is None or self._digest(current) != expected_sha256:
                raise ServiceError("input_revision_conflict")
        self.files[name] = content.encode("utf-8")
        self.writes.append(name)
        return {"status": "ok", "generation": 2}

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str,
    ) -> dict[str, Any]:
        name = f"{project_id}/{path}"
        if path in self.fail_remove_on:
            raise ServiceError("execution_error")
        current = self.files.get(name)
        if current is None or self._digest(current) != expected_sha256:
            raise ServiceError("input_revision_conflict")
        del self.files[name]
        self.removes.append(name)
        return {"status": "ok", "generation": 2}


class FakeStore:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.checkpoints: list[tuple[dict[str, Any], str]] = []

    async def snapshot(self, run_id: str) -> Any:
        return type("Snap", (), {"events": list(self.events)})()

    async def append(self, run_id: str, kind: str, data: dict) -> Any:
        event = type("Event", (), {"kind": kind, "data": data})()
        self.events.append(event)
        return event

    async def write_checkpoint(self, run_id: str, checkpoint: dict, stored: str) -> None:
        self.checkpoints.append((checkpoint, stored))


class FakeOperations:
    def __init__(self) -> None:
        self.receipts: dict[str, OperationReceipt] = {}
        self.saved: list[OperationReceipt] = []

    async def lookup(self, identity: OperationIdentity) -> OperationReceipt | None:
        return self.receipts.get(identity.operation_id)

    async def admit(self, identity: OperationIdentity) -> OperationAdmission:
        assert identity.operation_id not in self.receipts
        receipt = OperationReceipt(identity=identity, state="accepted")
        self.receipts[identity.operation_id] = receipt
        return OperationAdmission(receipt=receipt, execute=True)

    async def save_receipt(self, receipt: OperationReceipt) -> None:
        self.saved.append(receipt)
        self.receipts[receipt.identity.operation_id] = receipt


class Recorder:
    def __init__(self, port: FakePort) -> None:
        self.port = port
        self.finishes: list[dict[str, Any]] = []
        self.emitted: list[tuple[str, dict[str, Any]]] = []
        self.approvals: list[Invocation] = []
        self.authorizations = 0
        self.fail_authorize_after_writes: int | None = None
        self.fail_authorize_after_removes: int | None = None

    async def authorize(self, action: PeerActionContext) -> None:
        self.authorizations += 1
        if self.fail_authorize_after_writes is not None \
                and len(self.port.writes) >= self.fail_authorize_after_writes:
            raise ServiceError("permission_denied", 403)
        if self.fail_authorize_after_removes is not None \
                and len(self.port.removes) >= self.fail_authorize_after_removes:
            raise ServiceError("permission_denied", 403)

    async def finish(
        self, *, action_id: str, state: str,
        outcome: IntegrationOutcome | None = None, removed_files: int | None = None,
    ) -> Any:
        self.finishes.append({
            "action_id": action_id, "state": state,
            "outcome": outcome, "removed_files": removed_files,
        })
        return object()

    async def emit(self, kind: str, data: dict) -> Any:
        self.emitted.append((kind, data))
        return object()

    async def approve(self, invocation: Invocation, remaining: float | None) -> dict:
        self.approvals.append(invocation)
        return {
            "request_id": "req-1", "call_id": invocation.call_id,
            "name": invocation.name, "arguments": {},
        }


def _context(
    patch: Any, assignment: Any, baseline: Any, *, kind: str = "integrate",
) -> PeerActionContext:
    return PeerActionContext(
        action_id="action-" + "a" * 48, kind=kind,  # type: ignore[arg-type]
        preparation_id="prep-1", segment_id="seg-1", agent_id="agent-1",
        workspace_agent_id=COPY_AGENT, project_id=PROJECT,
        grant_context_key="b" * 64, environment_revision="env-1",
        assignment=assignment, baseline=baseline, patch=patch,
        patch_fingerprint=patch.fingerprint, expected_write_revision=1,
    )


async def _prepared(port: FakePort) -> tuple[Any, Any, Any]:
    port.put(f"{PROJECT}/app.py", "source one\n")
    isolation = WorkspaceIsolation(port)
    assignment, baseline = await isolation.assign(
        "isolated_write", source_project_id=PROJECT, agent_id=COPY_AGENT, input_version=1,
    )
    prefix = assignment.directory + "/"
    port.put(f"{PROJECT}/{prefix}app.py", "copy change\n")
    port.put(f"{PROJECT}/{prefix}new.txt", "added file\n")
    patch = await isolation.collect(assignment, baseline)
    return assignment, baseline, patch


async def _run(recorder: Recorder, context: PeerActionContext, **overrides: Any) -> FakeStore:
    store = FakeStore()
    arguments: dict[str, Any] = {
        "action_context": context, "run_id": "action-run", "store": store,
        "operations": FakeOperations(), "executor": object(), "context": object(),
        "environment": ENVIRONMENT, "ownership": OWNERSHIP, "emit": recorder.emit,
        "approval_request": recorder.approve, "resume": None,
        "budget": ExecutionBudget(None), "check": lambda: None,
    }
    arguments.update(overrides)
    runner = PeerWorkspaceActionRunner(recorder)  # type: ignore[arg-type]
    await runner.execute_workspace_action(**arguments)
    return store


async def _run_parked(recorder: Recorder, context: PeerActionContext) -> FakeStore:
    store = FakeStore()
    arguments = {
        "action_context": context, "run_id": "action-run", "store": store,
        "operations": FakeOperations(), "executor": object(), "context": object(),
        "environment": ENVIRONMENT, "ownership": OWNERSHIP, "emit": recorder.emit,
        "approval_request": recorder.approve, "resume": None,
        "budget": ExecutionBudget(None), "check": lambda: None,
    }
    runner = PeerWorkspaceActionRunner(recorder)  # type: ignore[arg-type]
    with pytest.raises(Parked):
        await runner.execute_workspace_action(**arguments)
    return store


def _resume(identity: OperationIdentity, approved: bool) -> BootstrapResume:
    checkpoint = {
        "format": BOOTSTRAP_CHECKPOINT_FORMAT, "run_id": "action-run",
        "ownership": OWNERSHIP.model_dump(mode="json"),
        "identity": identity.model_dump(mode="json"), "budget": {"remaining": 5.0},
        "pending_invocations": [{"request_id": "req-1", "call_id": identity.call_id}],
    }
    return BootstrapResume(
        checkpoint=checkpoint, fingerprint=fingerprint(checkpoint),
        replies={identity.call_id: approved}, ownership=checkpoint["ownership"],
        identity=checkpoint["identity"], budget_remaining=5.0,
        pending=tuple(checkpoint["pending_invocations"]),
    )


def _identity_of(context: PeerActionContext) -> OperationIdentity:
    runner = PeerWorkspaceActionRunner(Recorder(FakePort()))  # type: ignore[arg-type]
    return runner._identity(context, ENVIRONMENT, OWNERSHIP)


async def test_integrate_parks_once_then_completes_with_cas_writes() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    with pytest.raises(Parked):
        await _run(recorder, context)
    assert [call.name for call in recorder.approvals] == ["workspace_action"]
    assert port.writes == [] and port.removes == []
    identity = _identity_of(context)
    await _run(recorder, context, resume=_resume(identity, approved=True))
    integrated = recorder.finishes[-1]
    assert integrated["state"] == "completed"
    outcome = integrated["outcome"]
    assert isinstance(outcome, IntegrationOutcome) and outcome.state == "integrated"
    assert set(outcome.applied) == {"app.py", "new.txt"}
    assert port.files[f"{PROJECT}/app.py"] == b"copy change\n"
    assert port.files[f"{PROJECT}/new.txt"] == b"added file\n"
    assert [kind for kind, _ in recorder.emitted] == [
        "workspace_action_started", "workspace_action_summary",
    ]


async def test_approval_display_carries_change_inventory() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    await _run_parked(recorder, context)
    import json

    arguments = json.loads(recorder.approvals[0].arguments_json)
    assert arguments["change_count"] == len(patch.changes)
    assert {change["path"] for change in arguments["changes"]} == {
        change.path for change in patch.changes
    }
    assert arguments["patch_fingerprint"] == patch.fingerprint
    assert arguments["directory"] == assignment.directory


async def test_entry_authorizes_even_before_the_action_gate() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    await _run_parked(recorder, context)
    assert recorder.authorizations == 1


async def test_resume_without_affirmative_reply_is_explicitly_denied() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    with pytest.raises(ServiceError) as denied:
        await _run(recorder, context, resume=_resume(identity, approved=False))
    assert denied.value.code == "approval_denied"
    assert port.writes == []
    assert recorder.finishes == [{"action_id": context.action_id, "state": "failed",
                                  "outcome": None, "removed_files": None}]


async def test_resume_identity_drift_is_rejected() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    drifted = _resume(identity, approved=True)
    object.__setattr__(drifted, "identity", {"operation_id": "other"})
    with pytest.raises(ServiceError) as corrupt:
        await _run(recorder, context, resume=drifted)
    assert corrupt.value.code == "facts_corrupt"


async def test_accepted_with_evidence_recovers_without_redispatch() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    operations = FakeOperations()
    store = FakeStore()
    outcome = IntegrationOutcome(
        state="integrated", patch_fingerprint=patch.fingerprint, applied=("app.py",),
    )
    evidence = PeerWorkspaceActionRunner(recorder)._evidence(  # type: ignore[arg-type]
        identity, context, "completed", outcome, None,
    )
    store.events.append(type("Event", (), {"kind": RESULT_KIND, "data": evidence})())
    operations.receipts[identity.operation_id] = OperationReceipt(
        identity=identity, state="accepted",
    )
    runner = PeerWorkspaceActionRunner(recorder)  # type: ignore[arg-type]
    await runner.execute_workspace_action(
        action_context=context, run_id="action-run", store=store, operations=operations,
        executor=object(), context=object(), environment=ENVIRONMENT, ownership=OWNERSHIP,
        emit=recorder.emit, approval_request=recorder.approve, resume=None,
        budget=ExecutionBudget(None), check=lambda: None,
    )
    assert port.writes == []
    assert operations.saved[-1].state == "completed"
    assert recorder.finishes[-1]["state"] == "completed"
    assert recorder.authorizations >= 1


async def test_accepted_without_evidence_is_unknown_even_with_resume() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    operations = FakeOperations()
    operations.receipts[identity.operation_id] = OperationReceipt(
        identity=identity, state="accepted",
    )
    runner = PeerWorkspaceActionRunner(recorder)  # type: ignore[arg-type]
    with pytest.raises(ServiceError) as unknown:
        await runner.execute_workspace_action(
            action_context=context, run_id="action-run", store=FakeStore(),
            operations=operations, executor=object(), context=object(),
            environment=ENVIRONMENT, ownership=OWNERSHIP, emit=recorder.emit,
            approval_request=recorder.approve,
            resume=_resume(identity, approved=True),
            budget=ExecutionBudget(None), check=lambda: None,
        )
    assert unknown.value.code == "execution_unknown"
    assert port.writes == [] and port.removes == []


async def test_failed_receipt_replays_only_the_lifecycle_record() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    operations = FakeOperations()
    store = FakeStore()
    outcome = IntegrationOutcome(
        state="artifact_changed", patch_fingerprint=patch.fingerprint,
        code="patch_artifact_changed",
    )
    evidence = PeerWorkspaceActionRunner(recorder)._evidence(  # type: ignore[arg-type]
        identity, context, "failed", outcome, None,
    )
    store.events.append(type("Event", (), {"kind": RESULT_KIND, "data": evidence})())
    operations.receipts[identity.operation_id] = OperationReceipt(
        identity=identity, state="failed", result_ref=identity.call_id,
    )
    runner = PeerWorkspaceActionRunner(recorder)  # type: ignore[arg-type]
    await runner.execute_workspace_action(
        action_context=context, run_id="action-run", store=store, operations=operations,
        executor=object(), context=object(), environment=ENVIRONMENT, ownership=OWNERSHIP,
        emit=recorder.emit, approval_request=recorder.approve, resume=None,
        budget=ExecutionBudget(None), check=lambda: None,
    )
    assert operations.saved == []
    assert recorder.finishes == [{
        "action_id": context.action_id, "state": "failed",
        "outcome": outcome, "removed_files": None,
    }]


async def test_completed_replay_tampered_evidence_is_rejected() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    operations = FakeOperations()
    store = FakeStore()
    outcome = IntegrationOutcome(
        state="integrated", patch_fingerprint=patch.fingerprint, applied=("app.py",),
    )
    evidence = PeerWorkspaceActionRunner(recorder)._evidence(  # type: ignore[arg-type]
        identity, context, "completed", outcome, None,
    )
    tampered = {
        key: value for key, value in evidence.items() if key != "result_fingerprint"
    } | {"patch_fingerprint": "0" * 64}
    tampered["result_fingerprint"] = fingerprint(tampered)
    store.events.append(type("Event", (), {"kind": RESULT_KIND, "data": tampered})())
    operations.receipts[identity.operation_id] = OperationReceipt(
        identity=identity, state="completed", result_ref=identity.call_id,
    )
    runner = PeerWorkspaceActionRunner(recorder)  # type: ignore[arg-type]
    with pytest.raises(ServiceError) as corrupt:
        await runner.execute_workspace_action(
            action_context=context, run_id="action-run", store=store, operations=operations,
            executor=object(), context=object(), environment=ENVIRONMENT,
            ownership=OWNERSHIP, emit=recorder.emit,
            approval_request=recorder.approve, resume=None,
            budget=ExecutionBudget(None), check=lambda: None,
        )
    assert corrupt.value.code == "facts_corrupt"
    assert recorder.finishes == []


async def test_integrate_artifact_drift_fails_without_touching_the_source() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    prefix = assignment.directory + "/"
    port.files[f"{PROJECT}/{prefix}new.txt"] = b"changed after delivery\n"
    await _run(recorder, context, resume=_resume(identity, approved=True))
    finished = recorder.finishes[-1]
    assert finished["state"] == "failed"
    assert finished["outcome"] is not None
    assert finished["outcome"].state == "artifact_changed"
    assert port.files[f"{PROJECT}/app.py"] == b"source one\n"


async def test_baseline_drift_reports_terminal_failure() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    port.files[f"{PROJECT}/app.py"] = b"user edited source\n"
    await _run(recorder, context, resume=_resume(identity, approved=True))
    finished = recorder.finishes[-1]
    assert finished["state"] == "failed"
    assert finished["outcome"] is not None
    assert finished["outcome"].state == "baseline_changed"
    assert port.files[f"{PROJECT}/app.py"] == b"user edited source\n"


async def test_discard_removes_only_the_copy_namespace() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline, kind="discard")
    identity = _identity_of(context)
    await _run(recorder, context, resume=_resume(identity, approved=True))
    finished = recorder.finishes[-1]
    assert finished["state"] == "completed" and finished["removed_files"] == 2
    assert finished["outcome"] is None
    copy_prefix = f"{PROJECT}/{assignment.directory}/"
    assert not any(name.startswith(copy_prefix) for name in port.files)
    assert port.files[f"{PROJECT}/app.py"] == b"source one\n"


async def test_discard_confirmed_removal_count_survives_a_late_revocation() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    recorder.fail_authorize_after_removes = 2
    context = _context(patch, assignment, baseline, kind="discard")
    identity = _identity_of(context)
    with pytest.raises(ServiceError) as failed:
        await _run(recorder, context, resume=_resume(identity, approved=True))
    assert failed.value.code == "permission_denied"
    finished = recorder.finishes[-1]
    assert finished["state"] == "failed"
    assert finished["removed_files"] == 2
    assert finished["outcome"] is None
    store = None
    del store


async def test_discard_partial_failure_keeps_confirmed_count() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    copy_prefix = assignment.directory + "/"
    port.fail_remove_on = frozenset({copy_prefix + "app.py"})
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline, kind="discard")
    identity = _identity_of(context)
    with pytest.raises(ServiceError) as failure:
        await _run(recorder, context, resume=_resume(identity, approved=True))
    assert failure.value.code == "execution_error"
    finished = recorder.finishes[-1]
    assert finished["state"] == "failed" and finished["removed_files"] == 1
    assert finished["outcome"] is None


async def test_unknown_port_outcome_parks_the_action() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    port.unknown_next = True
    with pytest.raises(ServiceError) as unknown:
        await _run(recorder, context, resume=_resume(identity, approved=True))
    assert unknown.value.code == "execution_unknown"
    finished = recorder.finishes[-1]
    assert finished["action_id"] == context.action_id and finished["state"] == "unknown"
    assert finished["removed_files"] is None
    assert finished["outcome"].code == "execution_unknown"
    assert finished["outcome"].applied == ()
    assert finished["outcome"].pending
    assert port.writes == []


async def test_post_mutation_authorization_failure_converts_outcome() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    recorder.fail_authorize_after_writes = 1
    context = _context(patch, assignment, baseline)
    identity = _identity_of(context)
    await _run(recorder, context, resume=_resume(identity, approved=True))
    finished = recorder.finishes[-1]
    assert finished["state"] == "failed"
    assert finished["outcome"] is not None
    assert finished["outcome"].state == "failed"
    assert finished["outcome"].code == "permission_denied"
    assert port.writes  # the confirmed mutation stays, the outcome is honest


async def test_run_identity_mismatch_is_rejected_before_any_effect() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    with pytest.raises(ServiceError) as denied:
        await _run(recorder, context, run_id="other-run")
    assert denied.value.code == "permission_denied"
    assert recorder.approvals == []


async def test_environment_mismatch_is_rejected_before_any_effect() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    recorder = Recorder(port)
    context = _context(patch, assignment, baseline)
    foreign = EnvironmentHandle(
        owner_id="owner", project_id="proj-2", environment_id="dev-2",
        generation=1, state="ready",
    )
    with pytest.raises(ServiceError) as denied:
        await _run(recorder, context, environment=foreign)
    assert denied.value.code == "permission_denied"
    assert recorder.approvals == []


async def test_tampered_context_hashes_and_paths_are_invalid() -> None:
    port = FakePort()
    assignment, baseline, patch = await _prepared(port)
    with pytest.raises(ValueError):
        PeerActionContext(**{
            **_context(patch, assignment, baseline).model_dump(),
            "patch_fingerprint": "0" * 64,
        })
    forged_baseline = baseline.model_copy(update={"fingerprint": "f" * 64})
    with pytest.raises(ValueError):
        _context(patch, assignment, forged_baseline)
    binary_change = patch.changes[0].model_copy(update={"path": ".git/config"})
    forged_patch = patch.model_copy(update={"changes": (binary_change,)})
    with pytest.raises(ValueError):
        _context(forged_patch, assignment, baseline)


async def test_evidence_format_is_declared() -> None:
    assert RESULT_FORMAT == "peer-workspace-action-result/1"
    assert RESULT_KIND == "workspace_action_result"


class DevFaithfulExecutor:
    """Real development read/write/remove behavior over real temp files.

    ``read`` runs the production ``read_text_page`` byte paging against a
    real-file ``read_file``; ``write`` and ``remove`` run the production
    mutation pipeline (``mutation_command``/``mutation_chunks`` digest, then
    the real ``file_worker.mutate`` CAS — removal inside the same lock) and
    return the exact ``DevelopmentService.execute`` result shape. Only the
    container transport is absent.
    """

    def __init__(self, root: Any, files: dict[str, bytes], *, decision: str = "allow") -> None:
        self.root = str(root)
        self.files = dict(files)
        for name, body in files.items():
            target = Path(self.root) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        self._decision = decision
        self.registry = type("Registry", (), {
            "get": staticmethod(lambda name: type(
                "Spec", (), {"fingerprint": name + "-hash", "name": name},
            )()),
        })()

    async def admit(
        self, invocation: Invocation, context: Any, *, timeout_seconds: Any,
    ) -> Any:
        return Admission(spec=self.registry.get(invocation.name), parsed=None,
                         decision=self._decision)

    async def _read_file(self, *, path: str, offset: int, limit: int,
                         _include_stat_token: bool = False) -> dict[str, Any]:
        data = (Path(self.root) / path).read_bytes()
        window = data[offset:offset + limit]
        page = {
            "data": base64.b64encode(window).decode("ascii"),
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data), "offset": offset,
            "eof": offset + len(window) >= len(data),
        }
        if _include_stat_token:
            page["stat_token"] = [1, 2, 3]
        return page

    def _mutate(self, parsed: Any, operation: str) -> dict[str, Any]:
        chunks = "".join(mutation_chunks(parsed))
        digest = hashlib.sha256(chunks.encode("ascii")).hexdigest()
        command = mutation_command(parsed, worker_source())
        assert command.endswith(" " + digest)
        payload = {"operation": operation, **parsed.model_dump(mode="json")}
        try:
            result = file_worker.mutate(self.root, payload)
        except file_worker.FileRejected as rejected:
            return {"ok": False, "code": str(rejected), "exit_code": 1}
        return {"ok": True, **result, "process_id": "proc-1", "exit_code": 0}

    async def execute(self, invocation: Invocation, context: Any, admission: Any) -> Any:
        if invocation.name == "read":
            parsed = ReadInput.model_validate_json(invocation.arguments_json)
            page = await read_text_page(self._read_file, **parsed.model_dump())
            return type("Observation", (), {"status": "ok", "value": page})()
        if invocation.name == "write":
            parsed = WriteInput.model_validate_json(invocation.arguments_json)
            return type("Observation", (), {
                "status": "ok", "value": self._mutate(parsed, "write"),
            })()
        if invocation.name == "remove":
            parsed = RemoveInput.model_validate_json(invocation.arguments_json)
            return type("Observation", (), {
                "status": "ok", "value": self._mutate(parsed, "remove"),
            })()
        raise ServiceError("invalid_input")


class StubOperations:
    def __init__(self) -> None:
        self.receipts: dict[str, OperationReceipt] = {}
        self.saved: list[OperationReceipt] = []

    async def lookup(self, identity: OperationIdentity) -> OperationReceipt | None:
        return self.receipts.get(identity.operation_id)

    async def admit(self, identity: OperationIdentity) -> OperationAdmission:
        receipt = OperationReceipt(identity=identity, state="accepted")
        self.receipts[identity.operation_id] = receipt
        return OperationAdmission(receipt=receipt, execute=True)

    async def save_receipt(self, receipt: OperationReceipt) -> None:
        self.saved.append(receipt)
        self.receipts[receipt.identity.operation_id] = receipt


async def test_port_read_pages_real_dev_text_by_bytes(tmp_path) -> None:
    body = ("a" * 40 + "中文" * 40 + "z" * 40).encode("utf-8")
    executor = DevFaithfulExecutor(tmp_path, {"docs/notes.txt": body})
    port = DevelopmentActionPort(
        executor=executor, context=object(), operations=StubOperations(),
        environment=ENVIRONMENT, ownership=OWNERSHIP, run_id="action-run",
        operation_prefix="op-wsfile",
    )
    # Page exactly like WorkspaceIsolation._read_bytes does.
    chunks: list[bytes] = []
    expected: str | None = None
    offset = 0
    while True:
        page = await port.read(PROJECT, "docs/notes.txt", offset=offset, limit=16)
        if expected is None:
            expected = str(page["sha256"])
        elif str(page["sha256"]) != expected:
            raise AssertionError
        data = base64.b64decode(page["data"])
        chunks.append(data)
        offset += len(data)
        if page["eof"]:
            break
    assert b"".join(chunks) == body
    assert hashlib.sha256(b"".join(chunks)).hexdigest() == expected


async def test_port_write_runs_the_real_file_worker_cas(tmp_path) -> None:
    executor = DevFaithfulExecutor(tmp_path, {})
    operations = StubOperations()
    port = DevelopmentActionPort(
        executor=executor, context=object(), operations=operations,
        environment=ENVIRONMENT, ownership=OWNERSHIP, run_id="action-run",
        operation_prefix="op-wsfile-action-" + "a" * 32,
    )
    body = "real worker content\n"
    (tmp_path / "src").mkdir()
    await port.write(PROJECT, "src/app.py", body)
    assert (tmp_path / "src/app.py").read_text(encoding="utf-8") == body
    assert port.confirmed_writes == 1
    assert operations.saved[-1].state == "completed"

    # CAS conflict keeps the previously committed file and a failed receipt.
    with pytest.raises(ServiceError) as conflict:
        await port.write(PROJECT, "src/app.py", "other\n", expected_sha256="0" * 64)
    assert conflict.value.code == "execution_error"
    assert operations.saved[-1].state == "failed"
    assert (tmp_path / "src/app.py").read_text(encoding="utf-8") == body
    assert port.confirmed_writes == 1 and port.confirmed_removes == 0


async def test_port_remove_via_stays_test_injection_only(tmp_path) -> None:
    executor = DevFaithfulExecutor(tmp_path, {})
    native_calls: list[tuple[str, str]] = []

    async def native(project_id: str, path: str, expected_sha256: str) -> dict[str, Any]:
        native_calls.append((path, expected_sha256))
        return {"ok": True, "removed": True, "path": path}

    port = DevelopmentActionPort(
        executor=executor, context=object(), operations=StubOperations(),
        environment=ENVIRONMENT, ownership=OWNERSHIP, run_id="action-run",
        operation_prefix="op-wsfile", remove_via=native,
    )
    await port.remove(PROJECT, "src/old.py", expected_sha256="d" * 64)
    assert native_calls == [("src/old.py", "d" * 64)]
    assert port.confirmed_removes == 1

    async def refusing(project_id: str, path: str, expected_sha256: str) -> dict[str, Any]:
        return {"ok": False, "code": "source_changed"}

    port = DevelopmentActionPort(
        executor=executor, context=object(), operations=StubOperations(),
        environment=ENVIRONMENT, ownership=OWNERSHIP, run_id="action-run",
        operation_prefix="op-wsfile", remove_via=refusing,
    )
    with pytest.raises(ServiceError) as conflict:
        await port.remove(PROJECT, "src/old.py", expected_sha256="d" * 64)
    assert conflict.value.code == "source_changed"


async def test_port_write_unknown_shape_keeps_unknown_receipt(tmp_path) -> None:
    executor = DevFaithfulExecutor(tmp_path, {})
    operations = StubOperations()

    async def execute(invocation: Invocation, context: Any, admission: Any) -> Any:
        return type("Observation", (), {"status": "ok", "value": {
            "state": "unknown", "code": "file_result_unavailable",
            "process": {}, "next_action": "inspect",
        }})()

    executor.execute = execute  # type: ignore[method-assign]
    port = DevelopmentActionPort(
        executor=executor, context=object(), operations=operations,
        environment=ENVIRONMENT, ownership=OWNERSHIP, run_id="action-run",
        operation_prefix="op-wsfile",
    )
    with pytest.raises(ServiceError) as unknown:
        await port.write(PROJECT, "app.py", "body")
    assert unknown.value.code == "execution_unknown"
    assert operations.saved[-1].state == "unknown"
