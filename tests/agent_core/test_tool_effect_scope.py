from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from krim_agent.contracts import RunEvent, ServiceError, StrictModel
from krim_agent.runtime.run_tools import open_run_tools
from krim_agent.security import LOCAL
from krim_agent.subagents.isolated_tools import isolated_executor
from krim_agent.tools.bundles import compose_executor
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.executor import StartupHandoff, ToolContext, ToolExecutor
from krim_agent.tools.registry import ToolRegistry
from krim_agent.tools.session import SessionToolScope, ToolBundle


class Args(StrictModel):
    value: int


def setup(*, effect_scope=None, decision="allow", wrap=None):
    effects, events = [], []

    async def execute(args):
        effects.append(args.value)
        return {"value": args.value}

    async def policy(invocation):
        return decision

    async def emit(kind, data):
        events.append((kind, data))
        return RunEvent(run_id="run", seq=len(events), event_id=str(len(events)),
                        kind=kind, data=data)

    async def approve(invocation, remaining):
        return True

    spec = ToolSpec("effect", Args, execute, {"type": "object"}, "1", "a" * 64)
    executor = ToolExecutor(ToolRegistry((spec,)), policy, effect_scope=effect_scope, wrap=wrap)
    call = Invocation("run", "call", "span", 0, spec.name, '{"value":7}', spec.fingerprint)
    return executor, call, ToolContext(emit, approve, 5), effects, events


async def test_resource_wait_releases_startup_gate_before_dispatch_and_can_cancel():
    gate = asyncio.Lock()
    await gate.acquire()
    waiting = asyncio.Event()

    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        assert not gate.locked()
        waiting.set()
        await asyncio.Event().wait()
        yield

    executor, call, context, effects, events = setup(effect_scope=resources)
    admission = await executor.admit(call, context, timeout_seconds=5)
    context = replace(context, startup_gate=StartupHandoff(gate))
    task = asyncio.create_task(executor.execute(call, context, admission))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not gate.locked() and effects == []
        end = next(data for kind, data in events if kind == "tool_end")
        assert end["executor_started"] is False and end["result_available"] is False
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_effect_scope_runs_after_intent_once_and_exits_after_real_effect():
    order = []

    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        assert [kind for kind, _ in events] == ["tool_start", "tool_intent"]
        order.append("enter")
        assert parsed.value == 7 and effects == []
        try:
            yield
        finally:
            assert effects == [7]
            order.append("exit")

    async def wrap(invocation, next_once):
        return await next_once()

    executor, call, context, effects, events = setup(effect_scope=resources, wrap=wrap)
    result = await executor.execute(call, context)
    assert result.status == "ok" and result.executor_started is True
    assert result.result_available is True and result.value == {"value": 7}
    assert order == ["enter", "exit"] and effects == [7]


async def test_effect_scope_denial_does_not_claim_executor_started():
    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        raise ServiceError("permission_denied", 403)
        yield

    executor, call, context, effects, events = setup(effect_scope=resources)
    result = await executor.execute(call, context)
    assert result.status == "denied" and result.code == "permission_denied"
    assert result.executor_started is False and effects == []


async def test_scope_cleanup_failure_preserves_known_tool_result():
    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        yield
        raise ServiceError("execution_unknown")

    executor, call, context, effects, events = setup(effect_scope=resources)
    result = await executor.execute(call, context)
    assert result.code == "execution_unknown" and effects == [7]
    assert result.executor_started is True and result.result_available is True
    assert result.value == {"value": 7}


async def test_denied_admission_never_acquires_resources():
    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        raise AssertionError("denied tools must not acquire resources")
        yield

    executor, call, context, effects, events = setup(effect_scope=resources, decision="deny")
    result = await executor.execute(call, context)
    assert result.status == "denied" and effects == []
    assert not any(kind == "tool_intent" for kind, _ in events)


async def test_composed_and_isolated_executors_preserve_effect_scope():
    entered = []

    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        entered.append(spec.name)
        yield

    base, call, context, effects, events = setup(effect_scope=resources)
    composed = compose_executor(base, ())
    isolated = isolated_executor(composed, ".krim/subagent-workspaces/effect-test")
    assert isolated.effect_scope is composed.effect_scope is resources
    result = await isolated.execute(call, context)
    assert result.status == "ok" and entered == ["effect"] and effects == [7]


async def test_final_run_registry_applies_one_effect_scope_to_added_bundle():
    entered, effects = [], []

    @asynccontextmanager
    async def resources(invocation, spec, parsed, context) -> AsyncIterator[None]:
        entered.append(spec.name)
        yield

    async def execute(args):
        effects.append(args.value)
        return {"value": args.value}

    async def policy(invocation):
        return "allow"

    scope = SessionToolScope(LOCAL, "local", "session", "turn", "run")

    async def resolve(invocation):
        return scope

    base, _, context, _, events = setup()
    spec = ToolSpec("added", Args, execute, {"type": "object"}, "1", "b" * 64)
    runtime = await open_run_tools(
        base, scope=scope, resolve=resolve, bundles=(ToolBundle((spec,), policy),),
        effect_scope=resources,
    )
    try:
        selected = runtime.executor.registry.get("added")
        call = Invocation("run", "call", "span", 0, selected.name, '{"value":9}',
                          selected.fingerprint)
        result = await runtime.executor.execute(call, context)
        assert result.status == "ok" and entered == ["added"] and effects == [9]
    finally:
        await runtime.close()
