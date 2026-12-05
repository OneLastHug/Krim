"""Approved development action port: real file-worker CAS and native removal.

This is the host's concrete ``WorkspacePort`` for one action Run on the
development surface. Every mutation is one admission + execution of the run's
own registered development tool — the same path a model-issued call takes,
minus the model: arguments are built only from host-verified facts (the
action's patch/baseline identity), never from caller or model input.

- ``write`` uses the development file worker with its native
  ``expected_sha256`` precondition (open + lock + hash + staged replace under
  the project mutation lock) and durable operation receipts. The worker's
  real result fields (``ok``/``path``/``size``/``sha256``/``process_id``/
  ``exit_code``) are validated, including a content-hash cross-check.
- ``read``/``list`` are the run's own read tools. ``read`` honors byte
  offsets and limits (``ReadInput`` offsets are bytes) and returns the
  ``WorkspacePort`` page shape (whole-file ``sha256``/``size``, base64 page
  ``data``, ``eof``) that ``WorkspaceIsolation._read_bytes`` pages with.
  ``list`` entries paging passes straight through. ``git_head`` stays
  best-effort ``None`` because the project file surface blocks ``.git``.
- ``remove`` is the registered native development ``remove`` tool (hidden
  from ordinary model calls): the file worker deletes inside the same flock
  as write CAS (open fd, hash via the fd, path/fd identity rechecks,
  unlink) and reports ``{"ok": true, "path", "size", "sha256": <expected>,
  "removed": true}``. The port validates ``ok``/``exit_code``/``removed``
  and the returned ``sha256`` against the action's expected hash before
  recording the completed durable receipt; worker refusals
  (``source_changed`` and friends) land as failed receipts. ``remove_via``
  exists only for explicit test injection of an equivalent native
  implementation.

Approval scope: the action-level gate approves the whole action once. A
diverging per-call ``ask`` is not silently denied when the host confirms the
exact invocation belongs to the approved action plan: ``approval_scope``
receives the full ``OperationIdentity`` and must rebuild the digest with
``operation_request_digest(name, arguments, tool_hash)`` — never treat
``identity.request_digest`` as opaque — then verify the action-id prefix on
``identity.operation_id``, the environment/ownership binding, the durable
accepted action row and its affirmative gate reply. ``True`` marks that one
admission approved; anything else fails closed with ``approval_denied`` (no
mid-mutation park). No sandbox tools are used to impersonate development
operations, and no host filesystem path is written directly.
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import replace as dc_replace
from typing import Any, Protocol

from krim_agent.agent_sdk.host import CURRENT_OPERATION
from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.development.contracts import (
    EnvironmentHandle,
    OperationIdentity,
    OperationReceipt,
    RunOwnership,
)
from krim_agent.development.file_tools import RemoveInput, WriteInput
from krim_agent.development.service import (
    ListInput,
    ReadInput,
)
from krim_agent.tools.core import Invocation
from krim_agent.tools.executor import Admission
from krim_agent.tools.outcomes import VERSION, is_fatal
from krim_agent.tools.registry import ToolRegistry


def operation_request_digest(name: str, arguments: dict[str, Any], tool_hash: str) -> str:
    """The canonical digest behind every port invocation identity.

    The host ``ApprovalScope`` rebuilds this from the planned ``(name,
    typed arguments, registered tool fingerprint)`` and compares it to
    ``identity.request_digest``; it must never accept the stored digest as
    proof by itself.
    """
    return fingerprint({"name": name, "args": arguments, "tool_hash": tool_hash})


class ApprovalScope(Protocol):
    """Host-side one-shot approval bound to the exact tool invocation."""

    async def __call__(self, identity: OperationIdentity, invocation: Invocation) -> bool: ...


class NativeRemove(Protocol):
    """Test-injection equivalent of the native development remove tool."""

    async def __call__(
        self, project_id: str, path: str, expected_sha256: str,
    ) -> dict[str, Any]: ...


class DevelopmentActionPort:
    """One port instance per action execution; counters survive for evidence."""

    def __init__(
        self,
        *,
        executor: Any,
        context: Any,
        operations: Any,
        environment: EnvironmentHandle,
        ownership: RunOwnership,
        run_id: str,
        operation_prefix: str,
        approval_scope: ApprovalScope | None = None,
        remove_via: NativeRemove | None = None,
        report_conflicts: bool = False,
    ) -> None:
        if not operation_prefix or len(operation_prefix) > 80:
            raise ServiceError("invalid_input", 422)
        self._executor = executor
        self._context = context
        self._operations = operations
        self._environment = environment
        self._ownership = ownership
        self._run_id = run_id
        self._prefix = operation_prefix
        self._registry: ToolRegistry = executor.registry
        self._approval_scope = approval_scope
        self._remove_via = remove_via
        self._report_conflicts = report_conflicts
        self._seq = 0
        self.confirmed_writes = 0
        self.confirmed_removes = 0

    async def _invoke(
        self, name: str, parameters: Any, *, mutation: bool, seed: object,
    ) -> tuple[dict[str, Any], OperationReceipt | None]:
        spec = self._registry.get(name)
        self._seq += 1
        suffix = fingerprint({"prefix": self._prefix, "seed": seed, "seq": self._seq})[:24]
        identity = OperationIdentity(
            operation_id=f"{self._prefix}-{suffix}",
            call_id=f"{self._prefix}-{suffix}",
            environment=self._environment, ownership=self._ownership,
            request_digest=operation_request_digest(
                name, parameters.model_dump(mode="json"), spec.fingerprint,
            ),
        )
        invocation = Invocation(
            run_id=self._run_id, call_id=identity.call_id,
            span_id="span-" + identity.call_id, step_index=0, name=name,
            arguments_json=encoded(parameters.model_dump(mode="json")),
            tool_hash=spec.fingerprint,
        )
        admission: Admission = await self._executor.admit(
            invocation, self._context, timeout_seconds=None,
        )
        if admission.decision == "ask" and not admission.approved:
            if (mutation and self._approval_scope is not None
                    and await self._approval_scope(identity, invocation)):
                admission = dc_replace(admission, approved=True)
            else:
                # Outside the approved action plan there is no parking and no
                # retry: the action fails closed instead of half-applying.
                raise ServiceError("approval_denied")
        receipt: OperationReceipt | None = None
        if mutation:
            admitted = await self._operations.admit(identity)
            receipt = admitted.receipt
            if not admitted.execute:
                raise ServiceError("execution_unknown")
        token = CURRENT_OPERATION.set(identity) if mutation else None
        try:
            observation = await self._executor.execute(invocation, self._context, admission)
        finally:
            if token is not None:
                CURRENT_OPERATION.reset(token)
        if observation.status != "ok":
            if receipt is not None:
                state = ("failed" if observation.executor_started is False
                         or observation.result_available is True else "unknown")
                await self._save(receipt, state, observation.call_id)
            if observation.outcome_version == VERSION and is_fatal(observation):
                from krim_agent.tools.outcomes import HostToolError

                raise HostToolError(observation.code or "execution_error")
            raise ServiceError(observation.code or "execution_error")
        if not isinstance(observation.value, dict):
            if receipt is not None:
                await self._save(receipt, "unknown", None)
            raise ServiceError("invalid_output")
        return observation.value, receipt

    async def _save(
        self, receipt: OperationReceipt, state: str, result_ref: str | None,
    ) -> None:
        await self._operations.save_receipt(receipt.model_copy(
            update={"state": state, "result_ref": result_ref},
        ))

    async def read(
        self, project_id: str, path: str, *, offset: int = 0, limit: int = 65536,
    ) -> dict[str, Any]:
        if project_id != self._environment.project_id:
            raise ServiceError("invalid_input", 422)
        page, _ = await self._invoke(
            "read",
            ReadInput(path=path, offset=offset, limit=min(max(1, limit), 65536)),
            mutation=False, seed=["read", path, offset, limit],
        )
        if page.get("ok") is False:
            raise ServiceError(str(page.get("code") or "invalid_input"))
        text, sha, size = page.get("text"), page.get("sha256"), page.get("size")
        if (not isinstance(text, str) or not isinstance(sha, str)
                or type(size) is not int or size < 0 or not isinstance(page.get("eof"), bool)):
            raise ServiceError("invalid_output")
        data = text.encode("utf-8")
        return {
            "data": base64.b64encode(data).decode("ascii"),
            "sha256": sha, "size": size, "eof": page["eof"],
        }

    async def entries(
        self, project_id: str, path: str, *, offset: int = 0,
    ) -> dict[str, Any]:
        if project_id != self._environment.project_id:
            raise ServiceError("invalid_input", 422)
        page, _ = await self._invoke(
            "list", ListInput(path=path or ".", offset=offset, limit=100),
            mutation=False, seed=["list", path, offset],
        )
        if not isinstance(page.get("entries"), list):
            raise ServiceError("invalid_output")
        return page

    async def git_head(self, project_id: str) -> str | None:
        if project_id != self._environment.project_id:
            raise ServiceError("permission_denied", 403)
        # The native project surface intentionally blocks .git. The baseline
        # already records that absence; do not submit and suppress a forbidden
        # tool call, which correctly quarantines an unproven resource lease.
        return None

    async def make_directory(self, project_id: str, path: str) -> dict[str, Any]:
        raise ServiceError("workspace_contract_required")

    async def write(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if project_id != self._environment.project_id:
            raise ServiceError("permission_denied", 403)
        value, receipt = await self._invoke(
            "write", WriteInput(path=path, content=content, expected_sha256=expected_sha256),
            mutation=True, seed=["write", path, expected_sha256],
        )
        if value.get("state") in {"pending", "unknown"}:
            if receipt is not None:
                await self._save(receipt, "unknown", None)
            raise ServiceError("execution_unknown")
        if value.get("ok") is not True or value.get("exit_code") != 0:
            if receipt is not None:
                await self._save(receipt, "failed", None)
            code = value.get("code")
            raise ServiceError(code if self._report_conflicts and code in {
                "source_changed", "artifact_conflict", "input_revision_conflict",
            } else "execution_error")
        worker_sha = value.get("sha256")
        if worker_sha is not None \
                and worker_sha != hashlib.sha256(content.encode("utf-8")).hexdigest():
            # The worker reported a hash that contradicts the approved content:
            # treat the receipt as unknown rather than trusting the mutation.
            if receipt is not None:
                await self._save(receipt, "unknown", None)
            raise ServiceError("facts_corrupt")
        if receipt is not None:
            await self._save(receipt, "completed", receipt.identity.call_id)
        self.confirmed_writes += 1
        return value

    async def remove(
        self, project_id: str, path: str, *, expected_sha256: str,
    ) -> dict[str, Any]:
        if project_id != self._environment.project_id:
            raise ServiceError("permission_denied", 403)
        if self._remove_via is not None:
            # Explicit test-injection compatibility only; production uses the
            # registered native development ``remove`` tool below.
            result = await self._remove_via(project_id, path, expected_sha256)
            if result.get("ok") is not True or result.get("removed") is not True:
                raise ServiceError(str(result.get("code") or "execution_error"))
            self.confirmed_removes += 1
            return result
        value, receipt = await self._invoke(
            "remove", RemoveInput(path=path, expected_sha256=expected_sha256),
            mutation=True, seed=["remove", path, expected_sha256],
        )
        if value.get("state") in {"pending", "unknown"}:
            if receipt is not None:
                await self._save(receipt, "unknown", None)
            raise ServiceError("execution_unknown")
        if value.get("ok") is not True or value.get("exit_code") != 0:
            if receipt is not None:
                await self._save(receipt, "failed", None)
            code = value.get("code")
            raise ServiceError(code if self._report_conflicts and code in {
                "source_changed", "artifact_conflict", "input_revision_conflict",
            } else "execution_error")
        if (value.get("removed") is not True
                or value.get("sha256") != expected_sha256
                or value.get("path") != path):
            # The worker reported a result that contradicts the planned
            # removal: keep the durable receipt unknown instead of trusting it.
            if receipt is not None:
                await self._save(receipt, "unknown", None)
            raise ServiceError("facts_corrupt")
        if receipt is not None:
            await self._save(receipt, "completed", receipt.identity.call_id)
        self.confirmed_removes += 1
        return value
