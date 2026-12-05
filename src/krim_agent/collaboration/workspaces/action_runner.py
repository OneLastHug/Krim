"""Fixed host-run adapter for one accepted peer workspace artifact action.

The SDK loop calls ``execute_workspace_action`` on the action Run after the
real ``DevelopmentRunScope``/``ToolContext`` exist and before any model
sampling. The runner follows the existing RunService machinery: durable
``OperationStore`` admission, the ``isolated-bootstrap/1`` approval checkpoint
and ``BootstrapResume`` envelope, run-event evidence, and per-boundary host
authorization. It never samples a model, never talks to HTTP, and never
constructs its own loop.

Replay discipline (no window ever re-dispatches a started write):

- ``accepted`` receipt + durable ``workspace_action_result`` evidence:
  verify and only complete the receipt and lifecycle record.
- ``accepted`` without evidence (mutations may have started): the action is
  ``execution_unknown``; a ``BootstrapResume`` replay never re-runs writes.
- ``failed`` receipt + evidence: only the lifecycle record is completed.
- ``completed`` receipt: verified evidence is required and the lifecycle
  record is re-confirmed idempotently.

Terminal persistence order: evidence event → operation receipt → lifecycle
``finish``. The concrete approved development surface lives in
``action_port.DevelopmentActionPort``; the host supplies it (or an equivalent
native port) together with ``authorize``/``finish`` callbacks.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import Field, model_validator

from krim_agent.contracts import ServiceError, StrictModel, encoded, fingerprint, parse_json
from krim_agent.development.contracts import OperationIdentity, OperationReceipt
from krim_agent.runtime.contracts import ExecutionBudget
from krim_agent.runtime.recovery import BOOTSTRAP_CHECKPOINT_FORMAT, BootstrapResume
from krim_agent.runtime.sdk_execution import Parked
from krim_agent.subagents.workspace import (
    SKIP_DIRECTORIES,
    IntegrationOutcome,
    WorkspaceAssignment,
    WorkspaceBaseline,
    WorkspaceIsolation,
    WorkspacePatch,
    WorkspacePort,
    baseline_fingerprint,
    workspace_directory,
)
from krim_agent.tools.core import Invocation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from krim_agent.contracts import RunEvent

RESULT_KIND = "workspace_action_result"
RESULT_FORMAT = "peer-workspace-action-result/1"
SUMMARY_KIND = "workspace_action_summary"
_DISPLAY_TOOL = "workspace_action"


def _managed_path(path: str) -> None:
    if (not path or path.startswith("/") or "\\" in path or ":" in path
            or any(ord(char) < 32 for char in path)
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        raise ValueError("action paths must be canonical project-relative paths")
    if any(part in SKIP_DIRECTORIES for part in path.split("/")):
        raise ValueError("action paths must stay outside managed namespaces")


def _outcome_with_tuple_lists(value: object) -> object:
    if not isinstance(value, dict):
        raise ServiceError("facts_corrupt")
    result = dict(value)
    for key in ("applied", "skipped", "pending", "conflicts"):
        if isinstance(result.get(key), list):
            result[key] = tuple(result[key])
    return result


def _baseline_fingerprint(baseline: WorkspaceBaseline) -> str:
    return baseline_fingerprint(baseline)


def _patch_fingerprint(patch: WorkspacePatch) -> str:
    return fingerprint({
        "baseline": patch.baseline_fingerprint,
        "changes": [change.model_dump(mode="json") for change in patch.changes],
        "truncated": patch.truncated,
    })


class PeerActionContext(StrictModel):
    """Host-verified static facts for one accepted action; never caller input.

    Fingerprints are recomputed from the manifest and changes here: a context
    whose declared hashes do not match its own content is invalid, whatever
    the supplier claims.
    """

    action_id: str = Field(min_length=1, max_length=128)
    kind: Literal["integrate", "discard"]
    preparation_id: str = Field(min_length=1, max_length=128)
    segment_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    workspace_agent_id: str = Field(min_length=1, max_length=64)
    project_id: str = Field(min_length=1, max_length=36)
    grant_context_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    environment_revision: str = Field(min_length=1, max_length=128)
    assignment: WorkspaceAssignment
    baseline: WorkspaceBaseline
    patch: WorkspacePatch
    patch_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_write_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def coherent_action(self) -> PeerActionContext:
        patch, assignment, baseline = self.patch, self.assignment, self.baseline
        if (assignment.mode != "isolated_write" or baseline.mode != "isolated_write"
                or assignment.source_project_id != assignment.workspace_project_id):
            raise ValueError("action contexts require an in-project isolated copy")
        baseline_paths = [entry.path for entry in baseline.manifest]
        if baseline_paths != sorted(set(baseline_paths)) or baseline.truncated:
            raise ValueError("baseline manifests must be complete and canonical")
        for path in baseline_paths:
            _managed_path(path)
        if _baseline_fingerprint(baseline) != baseline.fingerprint:
            raise ValueError("baseline fingerprint does not match its manifest")
        change_paths = [change.path for change in patch.changes]
        if change_paths != sorted(set(change_paths)):
            raise ValueError("patch changes must be canonical and unique")
        for path in change_paths:
            _managed_path(path)
        if patch.truncated:
            raise ValueError("a truncated patch is not a valid action artifact")
        if _patch_fingerprint(patch) != patch.fingerprint:
            raise ValueError("patch fingerprint does not match its changes")
        if (self.patch_fingerprint != patch.fingerprint
                or patch.baseline_fingerprint != baseline.fingerprint
                or patch.directory != assignment.directory
                or patch.source_project_id != assignment.source_project_id
                or patch.workspace_project_id != assignment.workspace_project_id
                or patch.input_version != assignment.input_version
                or assignment.agent_id != self.workspace_agent_id
                or assignment.directory != workspace_directory(self.workspace_agent_id)
                or assignment.baseline_fingerprint != baseline.fingerprint
                or assignment.input_version != baseline.input_version
                or assignment.source_project_id != self.project_id
                or baseline.project_id != self.project_id):
            raise ValueError("action context does not match its patch and copy identity")
        return self


class ActionApprovalRequired(Exception):
    """A port hit a mutation its approval binding does not cover."""

    def __init__(self, invocation: Invocation, display: dict[str, Any]) -> None:
        self.invocation = invocation
        self.display = display
        super().__init__(invocation.call_id)


class WorkspaceActionHost(Protocol):
    """Host-implemented side of the runner; never supplied by HTTP or a model.

    ``port`` is the concrete approved surface (development: see
    ``action_port.DevelopmentActionPort``). ``authorize`` re-checks the
    current action mapping, grant chain and authority and is invoked at the
    runner entry and around every port boundary. ``finish`` persists the
    terminal outcome through the owner lifecycle.
    """

    port: WorkspacePort

    async def authorize(self, action: PeerActionContext) -> None: ...

    async def finish(
        self, *, action_id: str, state: str,
        outcome: IntegrationOutcome | None = None, removed_files: int | None = None,
    ) -> Any: ...  # pragma: no cover - protocol stub


class PeerWorkspaceActionRunner:
    """Drives one fixed integrate/discard step on the action Run."""

    def __init__(self, host: WorkspaceActionHost) -> None:
        self.host = host

    async def execute_workspace_action(
        self,
        *,
        action_context: PeerActionContext,
        run_id: str,
        store: Any,
        operations: Any,
        executor: Any,
        context: Any,
        environment: Any,
        ownership: Any,
        emit: Callable[[str, dict[str, Any]], Awaitable[RunEvent]],
        approval_request: Callable[[Invocation, float | None], Awaitable[dict[str, Any]]],
        resume: BootstrapResume | None,
        budget: ExecutionBudget,
        check: Callable[[], None],
    ) -> None:
        # ``executor``/``context`` belong to the host's approved port; the
        # runner only drives that port and never admits model tools itself.
        del executor, context
        if ownership.run_id != run_id:
            raise ServiceError("permission_denied", 403)
        await self.host.authorize(action_context)
        identity = self._identity(action_context, environment, ownership)
        existing = await operations.lookup(identity)
        if existing is None:
            replay = self._replay_approval(resume, identity, ownership)
            if replay is False:
                if resume is None or resume.replies.get(identity.call_id) is not False:
                    raise ServiceError("facts_corrupt")
                check()
                await self.host.authorize(action_context)
                # A verified negative reply proves no action was admitted.
                # Settle the original action so its waiting consumer can read
                # the refusal; never manufacture an operation or write receipt.
                await self._finish(action_context, "failed")
                check()
                raise ServiceError("approval_denied")
            if replay is None:
                await self._park_for_approval(
                    run_id, store, action_context, identity, approval_request, budget,
                )
                raise Parked()
            check()
            admission = await operations.admit(identity)
            if not admission.execute:
                raise ServiceError("execution_unknown")
            await self._run_mutations(
                run_id=run_id, store=store, operations=operations, action=action_context,
                identity=identity, receipt=admission.receipt,
                emit=emit, check=check,
            )
            return
        # Every replayed terminal path re-authorizes before reading evidence.
        await self.host.authorize(action_context)
        evidence = await self._persisted_result(store, run_id, identity, action_context)
        if existing.state == "completed":
            if existing.result_ref != identity.call_id or evidence is None:
                raise ServiceError("facts_corrupt")
            outcome, removed = self._verified_evidence(
                evidence, "completed", identity, action_context,
            )
            check()
            await self._finish(
                action_context, "completed", outcome=outcome, removed_files=removed,
            )
            return
        if existing.state == "accepted":
            if evidence is None:
                # Mutations may have started; a resume reply never re-runs them.
                raise ServiceError("execution_unknown")
            outcome, removed = self._verified_evidence(
                evidence, "completed", identity, action_context,
            )
            check()
            await operations.save_receipt(existing.model_copy(
                update={"state": "completed", "result_ref": identity.call_id},
            ))
            await self._finish(
                action_context, "completed", outcome=outcome, removed_files=removed,
            )
            return
        if existing.state == "failed":
            if evidence is None:
                raise ServiceError("facts_corrupt")
            outcome, removed = self._verified_evidence(
                evidence, "failed", identity, action_context,
            )
            check()
            await self._finish(
                action_context, "failed", outcome=outcome, removed_files=removed,
            )
            return
        raise ServiceError("execution_unknown")

    @staticmethod
    def _identity(
        action: PeerActionContext, environment: Any, ownership: Any,
    ) -> OperationIdentity:
        if environment.project_id != action.project_id:
            raise ServiceError("permission_denied", 403)
        if ownership.owner_id != environment.owner_id:
            raise ServiceError("permission_denied", 403)
        request_digest = fingerprint({
            "version": "peer-workspace-action/1",
            "action_id": action.action_id, "kind": action.kind,
            "patch_fingerprint": action.patch_fingerprint,
            "expected_write_revision": action.expected_write_revision,
            "assignment": action.assignment.model_dump(mode="json"),
            "baseline_fingerprint": action.baseline.fingerprint,
            "grant_context_key": action.grant_context_key,
            "environment_revision": action.environment_revision,
        })
        return OperationIdentity(
            operation_id="op-wsaction-" + action.action_id,
            call_id="wsaction-" + action.action_id,
            environment=environment, ownership=ownership, request_digest=request_digest,
        )

    @staticmethod
    def _display_invocation(
        action: PeerActionContext, identity: OperationIdentity, run_id: str,
    ) -> Invocation:
        arguments = {
            "action_id": action.action_id, "kind": action.kind,
            "patch_fingerprint": action.patch_fingerprint,
            "expected_write_revision": action.expected_write_revision,
            "directory": action.assignment.directory,
            "changes": [
                {"path": change.path, "kind": change.kind} for change in action.patch.changes
            ],
            "change_count": len(action.patch.changes),
        }
        return Invocation(
            run_id=run_id, call_id=identity.call_id,
            span_id="span-" + identity.call_id, step_index=0, name=_DISPLAY_TOOL,
            arguments_json=encoded(arguments), tool_hash=identity.request_digest,
        )

    def _replay_approval(
        self, resume: BootstrapResume | None, identity: OperationIdentity, ownership: Any,
    ) -> bool | None:
        if resume is None:
            return None
        if (not isinstance(resume, BootstrapResume)
                or resume.identity != identity.model_dump(mode="json")
                or resume.ownership != ownership.model_dump(mode="json")):
            raise ServiceError("facts_corrupt")
        reply = resume.replies.get(identity.call_id)
        if type(reply) is not bool:
            raise ServiceError("facts_corrupt")
        return reply

    async def _park_for_approval(
        self,
        run_id: str,
        store: Any,
        action: PeerActionContext,
        identity: OperationIdentity,
        approval_request: Callable[[Invocation, float | None], Awaitable[dict[str, Any]]],
        budget: ExecutionBudget,
    ) -> None:
        display = self._display_invocation(action, identity, run_id)
        data = await approval_request(display, budget.remaining)
        await store.append(run_id, "approval_request", data)
        remaining = budget.remaining
        checkpoint = {
            "format": BOOTSTRAP_CHECKPOINT_FORMAT,
            "run_id": run_id,
            "ownership": identity.ownership.model_dump(mode="json"),
            "identity": identity.model_dump(mode="json"),
            "budget": {
                "remaining": (
                    remaining if isinstance(remaining, (int, float))
                    and not isinstance(remaining, bool) and math.isfinite(remaining) else None
                ),
            },
            "pending_invocations": [data],
        }
        await store.write_checkpoint(run_id, checkpoint, fingerprint(checkpoint))

    async def _run_mutations(
        self,
        *,
        run_id: str,
        store: Any,
        operations: Any,
        action: PeerActionContext,
        identity: OperationIdentity,
        receipt: OperationReceipt,
        emit: Callable[[str, dict[str, Any]], Awaitable[RunEvent]],
        check: Callable[[], None],
    ) -> None:
        check()
        await self.host.authorize(action)
        port = _GatedPort(self.host.port, self.host.authorize, action, check)
        isolation = WorkspaceIsolation(port)
        check()
        await emit("workspace_action_started", {
            "action_id": action.action_id, "kind": action.kind,
            "patch_fingerprint": action.patch_fingerprint,
            "change_count": len(action.patch.changes),
            "operation_id": identity.operation_id,
        })
        outcome: IntegrationOutcome | None = None
        removed: int | None = None
        failure: ServiceError | None = None
        unknown = False
        try:
            if action.kind == "integrate":
                outcome = await isolation.integrate(
                    action.patch, action.baseline,
                    expected_baseline_fingerprint=action.baseline.fingerprint,
                )
                if outcome.code == "execution_unknown":
                    unknown = True
                if (outcome.state == "integrated" and port.after_effect_error is not None):
                    # A confirmed mutation must not be reported as cleanly
                    # integrated when the following authorization already failed.
                    outcome = outcome.model_copy(update={
                        "state": "failed", "code": port.after_effect_error.code,
                    })
            else:
                fresh = await isolation.collect(action.assignment, action.baseline)
                if fresh.fingerprint != action.patch_fingerprint:
                    raise ServiceError("artifact_conflict")
                removed = await isolation.discard(action.assignment, action.baseline)
                if port.after_effect_error is not None:
                    # Confirmed removals are preserved as a failed partial.
                    failure = port.after_effect_error
        except ActionApprovalRequired as pending:
            failure = ServiceError("approval_denied")
            del pending
        except ServiceError as error:
            if error.code == "execution_unknown":
                unknown = True
            else:
                failure = error
        if unknown:
            confirmed = port.confirmed_removes
            await operations.save_receipt(receipt.model_copy(
                update={"state": "unknown", "result_ref": None},
            ))
            await store.append(run_id, RESULT_KIND, self._evidence(
                identity, action, "unknown", outcome, confirmed,
            ))
            await self._finish(
                action, "unknown", outcome=outcome, removed_files=confirmed or None,
            )
            raise ServiceError("execution_unknown")
        if failure is not None:
            confirmed = port.confirmed_removes
            await store.append(run_id, RESULT_KIND, self._evidence(
                identity, action, "failed", outcome, confirmed, code=failure.code,
            ))
            await operations.save_receipt(receipt.model_copy(
                update={"state": "failed", "result_ref": identity.call_id},
            ))
            await self._finish(
                action, "failed", outcome=outcome,
                removed_files=confirmed or None,
            )
            raise failure
        if removed is None and (outcome is None or outcome.state != "integrated"):
            # Baseline/artifact drift and partial CAS outcomes are terminal
            # failures of this action request; the patch artifact stays intact.
            await store.append(run_id, RESULT_KIND, self._evidence(
                identity, action, "failed", outcome, None,
            ))
            await operations.save_receipt(receipt.model_copy(
                update={"state": "failed", "result_ref": identity.call_id},
            ))
            await self._finish(action, "failed", outcome=outcome)
            return
        check()
        evidence = self._evidence(identity, action, "completed", outcome, removed)
        await store.append(run_id, RESULT_KIND, evidence)
        await operations.save_receipt(receipt.model_copy(
            update={"state": "completed", "result_ref": identity.call_id},
        ))
        await self._finish(
            action, "completed", outcome=outcome, removed_files=removed,
        )
        await emit(SUMMARY_KIND, {
            "action_id": action.action_id, "kind": action.kind,
            "state": "completed",
            "patch_fingerprint": action.patch_fingerprint,
            "applied": list(outcome.applied) if outcome is not None else [],
            "removed_files": removed,
        })

    def _evidence(
        self,
        identity: OperationIdentity,
        action: PeerActionContext,
        state: str,
        outcome: IntegrationOutcome | None,
        removed: int | None,
        *,
        code: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "format": RESULT_FORMAT,
            "action_id": action.action_id,
            "kind": action.kind,
            "preparation_id": action.preparation_id,
            "operation_id": identity.operation_id,
            "call_id": identity.call_id,
            "request_digest": identity.request_digest,
            "environment": identity.environment.model_dump(mode="json"),
            "ownership": identity.ownership.model_dump(mode="json"),
            "patch_fingerprint": action.patch_fingerprint,
            "expected_write_revision": action.expected_write_revision,
            "assignment": action.assignment.model_dump(mode="json"),
            "state": state,
            "outcome": outcome.model_dump(mode="json") if outcome is not None else None,
            "removed_files": removed,
        }
        if code is not None:
            payload["code"] = code
        payload["result_fingerprint"] = fingerprint(
            {key: value for key, value in payload.items() if key != "result_fingerprint"}
        )
        return payload

    async def _persisted_result(
        self, store: Any, run_id: str, identity: OperationIdentity, action: PeerActionContext,
    ) -> dict[str, Any] | None:
        snapshot = await store.snapshot(run_id)
        found = []
        for event in snapshot.events:
            if event.kind != RESULT_KIND or not isinstance(event.data, dict):
                continue
            data = event.data
            if (data.get("operation_id") != identity.operation_id
                    or data.get("call_id") != identity.call_id
                    or data.get("action_id") != action.action_id):
                raise ServiceError("facts_corrupt")
            found.append(data)
        if not found:
            return None
        first = found[0]
        if any(item != first for item in found[1:]):
            raise ServiceError("facts_corrupt")
        return first

    def _verified_evidence(
        self, evidence: dict[str, Any], state: str,
        identity: OperationIdentity, action: PeerActionContext,
    ) -> tuple[IntegrationOutcome | None, int | None]:
        if (
            evidence.get("format") != RESULT_FORMAT
            or evidence.get("state") != state
            or evidence.get("kind") != action.kind
            or evidence.get("preparation_id") != action.preparation_id
            or evidence.get("action_id") != action.action_id
            or evidence.get("request_digest") != identity.request_digest
            or evidence.get("environment") != identity.environment.model_dump(mode="json")
            or evidence.get("ownership") != identity.ownership.model_dump(mode="json")
            or evidence.get("patch_fingerprint") != action.patch_fingerprint
            or evidence.get("expected_write_revision") != action.expected_write_revision
            or evidence.get("assignment") != action.assignment.model_dump(mode="json")
            or evidence.get("result_fingerprint") != fingerprint({
                key: value for key, value in evidence.items()
                if key != "result_fingerprint"
            })
        ):
            raise ServiceError("facts_corrupt")
        outcome_value = evidence.get("outcome")
        removed = evidence.get("removed_files")
        outcome = (
            IntegrationOutcome.model_validate(
                _outcome_with_tuple_lists(outcome_value)
            )
            if outcome_value is not None else None
        )
        if removed is not None and (type(removed) is not int or removed < 0):
            raise ServiceError("facts_corrupt")
        if action.kind == "integrate":
            if state == "completed":
                if outcome is None or outcome.state != "integrated":
                    raise ServiceError("facts_corrupt")
                removed = None
            elif outcome is not None and outcome.patch_fingerprint != action.patch_fingerprint:
                raise ServiceError("facts_corrupt")
        else:
            if outcome is not None:
                raise ServiceError("facts_corrupt")
            if type(removed) is not int or removed < 0:
                raise ServiceError("facts_corrupt")
        return outcome, removed

    async def _finish(
        self, action: PeerActionContext, state: str,
        *, outcome: IntegrationOutcome | None = None,
        removed_files: int | None = None,
    ) -> Any:
        return await self.host.finish(
            action_id=action.action_id, state=state,
            outcome=outcome, removed_files=removed_files,
        )


class _GatedPort:
    """Re-authorizes the action around every host port boundary."""

    def __init__(
        self, port: WorkspacePort, authorize: Any, action: PeerActionContext,
        check: Callable[[], None],
    ) -> None:
        self._port, self._authorize, self._action, self._check = port, authorize, action, check
        self.after_effect_error: ServiceError | None = None
        self.confirmed_writes = 0
        self.confirmed_removes = 0

    async def _before(self) -> None:
        if self.after_effect_error is not None:
            raise self.after_effect_error
        self._check()
        await self._authorize(self._action)

    async def _after_read(self) -> None:
        # A read confirmed no mutation; an authorization failure after it is a
        # live refusal and must stop the action immediately.
        self._check()
        await self._authorize(self._action)

    async def _after_effect(self) -> None:
        try:
            self._check()
            await self._authorize(self._action)
        except ServiceError as error:
            # A confirmed mutation must not be relabelled as pending; fence the
            # next boundary instead and let the caller convert the outcome.
            self.after_effect_error = error

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        await self._before()
        result = await self._port.read(project_id, path, offset=offset, limit=limit)
        await self._after_read()
        return result

    async def entries(
        self, project_id: str, path: str, *, offset: int = 0,
    ) -> dict[str, Any]:
        await self._before()
        result = await self._port.entries(project_id, path, offset=offset)
        await self._after_read()
        return result

    async def git_head(self, project_id: str) -> str | None:
        await self._before()
        result = await self._port.git_head(project_id)
        await self._after_read()
        return result

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]:
        await self._before()
        result = await self._port.make_directory(project_id, path)
        await self._after_effect()
        return result

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        await self._before()
        result = await self._port.write(
            project_id, path, content, expected_sha256=expected_sha256,
        )
        self.confirmed_writes += 1
        await self._after_effect()
        return result

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str,
    ) -> dict[str, Any]:
        await self._before()
        result = await self._port.remove(project_id, path, expected_sha256=expected_sha256)
        self.confirmed_removes += 1
        await self._after_effect()
        return result


def parse_action_display(arguments_json: str) -> dict[str, Any]:
    """Strict parse helper for approval display payloads (host projection use)."""
    parsed = parse_json(arguments_json)
    if not isinstance(parsed, dict):
        raise ServiceError("invalid_input", 422)
    return parsed
