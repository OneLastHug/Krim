from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from krim_agent.agent_sdk.host import CURRENT_OPERATION
from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.development.contracts import OperationIdentity
from krim_agent.runtime.sdk_execution import Parked
from krim_agent.tools.core import Invocation


def invocation_identity(run_id: str, parameters: dict[str, Any], tool_hash: str,
                        environment: Any, ownership: Any) -> tuple[Invocation, OperationIdentity]:
    invocation = Invocation(
        run_id=run_id, call_id="dependency-" + run_id, span_id="span-dependency-" + run_id,
        step_index=0, name="prepare_dependencies", arguments_json=encoded(parameters),
        tool_hash=tool_hash,
    )
    identity = OperationIdentity(
        operation_id="op-dependency-" + run_id, call_id=invocation.call_id,
        environment=environment, ownership=ownership,
        request_digest=fingerprint({"name": invocation.name, "args": parameters,
                                    "tool_hash": tool_hash}),
    )
    return invocation, identity


async def execute(service: Any, *, run_id: str, executor: Any, context: Any,
                  environment: Any, ownership: Any, emit: Any, approval_request: Any,
                  resume: Any, budget: Any, check: Any, operations: Any) -> bool:
    entry = await service.dependencies.entrypoint(ownership.session_id)
    if entry is None:
        return False
    actor = service.identities.resolve(entry["actor_id"])
    if (actor.generation != entry["actor_generation"]
            or entry["project_id"] != environment.project_id):
        raise ServiceError("permission_denied", 403)
    await service.sandbox.project(actor, entry["project_id"], write=True)
    spec = executor.registry.get("prepare_dependencies")
    invocation, identity = invocation_identity(
        run_id, entry["parameters"], spec.fingerprint, environment, ownership,
    )
    if resume is not None and resume.identity != identity.model_dump(mode="json"):
        raise ServiceError("facts_corrupt")
    existing = await operations.lookup(identity)
    if existing is None:
        admission = await executor.admit(invocation, context, timeout_seconds=None)
        replies = resume.replies if resume is not None else {}
        if admission.decision == "deny" or replies.get(invocation.call_id) is False:
            raise ServiceError("approval_denied", 403)
        if admission.decision == "ask" and not admission.approved:
            if replies.get(invocation.call_id) is not True:
                data = await approval_request(invocation, budget.remaining)
                await service.store.append(run_id, "approval_request", data)
                checkpoint = {"format": "isolated-bootstrap/1", "run_id": run_id,
                              "ownership": ownership.model_dump(mode="json"),
                              "identity": identity.model_dump(mode="json"),
                              "budget": {"remaining": budget.remaining},
                              "pending_invocations": [data]}
                await service.store.write_checkpoint(run_id, checkpoint, fingerprint(checkpoint))
                raise Parked()
            admission = replace(admission, approved=True)
        accepted = await operations.admit(identity)
        if not accepted.execute:
            raise ServiceError("execution_unknown")
        token = CURRENT_OPERATION.set(identity)
        try:
            observation = await executor.execute(invocation, context, admission)
        finally:
            CURRENT_OPERATION.reset(token)
        if observation.status != "ok":
            await operations.save_receipt(accepted.receipt.model_copy(update={
                "state": "failed" if observation.executor_started is False else "unknown",
            }))
            raise ServiceError(observation.code or "dependency_install_failed")
        value = observation.value
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            raise ServiceError("execution_unknown")
        task_id = value["id"]
        await emit("dependency_preparation", {"preparation_id": task_id,
                                              "operation_id": identity.operation_id})
    else:
        snapshot = await service.store.snapshot(run_id)
        evidence = [event.data for event in snapshot.events
                    if event.kind == "dependency_preparation"
                    and event.data.get("operation_id") == identity.operation_id]
        if not evidence:
            raise ServiceError("execution_unknown")
        task_id = evidence[-1]["preparation_id"]
    while True:
        check()
        service.identities.validate(actor)
        task = await service.dependencies.get(actor, environment.project_id, task_id)
        if task["state"] not in {"installing", "verifying", "preparing", "queued"}:
            break
        remaining = budget.remaining
        if remaining is not None and remaining <= 0:
            raise ServiceError("run_timeout")
        await asyncio.sleep(min(1, remaining) if remaining is not None else 1)
    receipt = await operations.lookup(identity)
    if receipt is not None and receipt.state not in {"completed", "failed", "cancelled"}:
        await operations.save_receipt(receipt.model_copy(update={
            "state": "completed" if task["state"] == "ready" else "unknown"
            if task["state"] == "unknown" else "failed", "result_ref": invocation.call_id,
        }))
    result_evidence = {"format": "dependency-preparation-result/1",
                       "identity": identity.model_dump(mode="json"), "preparation": task}
    await emit("dependency_preparation_result", {
        **result_evidence, "result_fingerprint": fingerprint(result_evidence),
    })
    if task["state"] != "ready":
        raise ServiceError(task.get("code") or "dependency_install_failed")
    await emit("text", {"step_index": 0,
                        "text": "项目依赖已安装并核验；项目构建与测试尚未执行。"})
    return True
