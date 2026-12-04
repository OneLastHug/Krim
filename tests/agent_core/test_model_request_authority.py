from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from krim_agent.config import Settings
from krim_agent.contracts import Message, RunEvent, ServiceError
from krim_agent.providers.types import ModelText
from krim_agent.runtime.contracts import ExecutionBudget
from krim_agent.runtime.model_step import ModelStep
from krim_agent.runtime.sdk_execution import (
    SDKExecutionPlan,
    SDKExecutionPolicy,
    SDKHistory,
    execute_sdk,
)
from tests.coding_agent.sdk_fixtures import setup


class Provider:
    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, messages: Any, tools: Any) -> AsyncIterator[ModelText]:
        self.calls += 1
        yield ModelText(text="done")


def model(provider: Provider, events: list[str], **kwargs: Any) -> ModelStep:
    async def emit(kind: str, data: Any) -> RunEvent:
        events.append(kind)
        return RunEvent(run_id="run", seq=len(events), event_id=kind, kind=kind, data=data)

    return ModelStep(
        provider, emit, lambda: None, max_steps=4, max_output=None,
        deadline=None, workspace=False, **kwargs,
    )


async def test_denial_precedes_model_queue_and_provider() -> None:
    entered = False

    @asynccontextmanager
    async def slot(index: int) -> AsyncIterator[None]:
        nonlocal entered
        entered = True
        yield

    async def deny() -> None:
        raise ServiceError("permission_denied", 403)

    provider, events = Provider(), []
    step = model(provider, events, request_slot=slot, authorize_request=deny)
    with pytest.raises(ServiceError) as error:
        await step.call([Message(role="user", content="task")], [])
    assert error.value.code == "permission_denied"
    assert not entered and provider.calls == 0 and events == []
    assert step.index == 0


async def test_revocation_while_waiting_releases_slot_without_sending() -> None:
    waiting, release = asyncio.Event(), asyncio.Event()
    revoked, held, checked = False, False, 0

    @asynccontextmanager
    async def slot(index: int) -> AsyncIterator[None]:
        nonlocal held
        waiting.set()
        await release.wait()
        held = True
        try:
            yield
        finally:
            held = False

    async def authorize() -> None:
        nonlocal checked
        checked += 1
        if revoked:
            raise ServiceError("permission_denied", 403)

    provider, events = Provider(), []
    step = model(provider, events, request_slot=slot, authorize_request=authorize)
    task = asyncio.create_task(step.call([Message(role="user", content="task")], []))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        revoked = True
        release.set()
        with pytest.raises(ServiceError) as error:
            await asyncio.wait_for(task, 2)
        assert error.value.code == "permission_denied"
        assert checked == 2 and not held
        assert provider.calls == 0 and events == []
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_each_task_and_summary_request_rechecks_authority() -> None:
    checked = 0

    async def authorize() -> None:
        nonlocal checked
        checked += 1

    provider, events = Provider(), []
    step = model(provider, events, authorize_request=authorize)
    for purpose in ("task", "summary", "task"):
        result = await step.call(
            [Message(role="user", content="task")], [], purpose=purpose,
        )
        assert result.text == "done"
    assert checked == 6 and provider.calls == 3
    assert events.count("model_start") == 3


@pytest.mark.parametrize("authorization", [1, 2])
async def test_full_model_fence_rejects_definition_drift_after_either_authorization(
    authorization: int,
) -> None:
    checked = 0
    drifted = False

    def full_check() -> None:
        if drifted:
            raise ServiceError("tool_binding_changed")

    async def authorize() -> None:
        nonlocal checked, drifted
        checked += 1
        # Scope authorization may yield and recheck only live runtime identities.
        # The complete model definition must still be checked on its return.
        drifted = checked == authorization

    provider, events = Provider(), []

    async def emit(kind: str, data: Any) -> RunEvent:
        events.append(kind)
        return RunEvent(run_id="run", seq=len(events), event_id=kind, kind=kind, data=data)

    step = ModelStep(
        provider, emit, full_check, max_steps=4, max_output=None,
        deadline=None, workspace=False, authorize_request=authorize,
    )
    with pytest.raises(ServiceError, match="tool_binding_changed"):
        await step.call([Message(role="user", content="task")], [])
    assert checked == authorization
    assert provider.calls == 0 and events == []


async def test_missing_hook_keeps_legacy_model_path() -> None:
    provider, events = Provider(), []
    result = await model(provider, events).call([Message(role="user", content="task")], [])
    assert result.text == "done" and provider.calls == 1
    assert events.count("model_start") == 1


@pytest.mark.parametrize("allowed", [True, False])
async def test_shared_sdk_plan_passes_authority_to_actual_model_step(allowed: bool) -> None:
    harness = setup(approval=False)
    provider = Provider()
    checked = 0

    async def authorize() -> None:
        nonlocal checked
        checked += 1
        if not allowed:
            raise ServiceError("permission_denied", 403)

    async def history(stepper: ModelStep, request_limit: int | None) -> SDKHistory:
        assert stepper.authorize_request is authorize
        return SDKHistory()

    async def unexpected_approval(invocation: Any, remaining: float | None) -> Any:
        raise AssertionError("no tool approval expected")

    settings = Settings(max_steps=2)
    context = harness.adapter().context()
    plan = SDKExecutionPlan(
        store=harness.store, provider=provider, executor=harness.adapter().executor,
        settings=settings, run_id="run", model_id="fixture",
        initial_history=[Message(role="user", content="task")],
        policy=SDKExecutionPolicy.from_settings(settings),
        execution_budget=ExecutionBudget(asyncio.get_running_loop().time() + 10),
        tool_context=context, emit=context.emit, check=lambda: None,
        approval_request=unexpected_approval, read_result=harness.store.read_result,
        read_receipt=lambda receipt: harness.store.read_result(receipt.result_ref),
        build_history=history, operations=harness.operations,
        environment=harness.environment, ownership=harness.ownership,
        authorize_request=authorize,
    )
    if allowed:
        result = await execute_sdk(plan)
        assert result.status == "completed" and checked == 2
        assert provider.calls == 1
    else:
        with pytest.raises(ServiceError, match="permission_denied"):
            await execute_sdk(plan)
        assert checked == 1 and provider.calls == 0
        assert not any(event.kind == "model_start" for event in harness.store.events)
