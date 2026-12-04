from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL
from krim_agent.subagents.workspace_tools import ApprovedIntegrationPort
from krim_agent.tools.core import Invocation
from krim_agent.tools.executor import ToolContext
from krim_agent.tools.pipeline import _CALL, CURRENT, _producing

PROJECT = "00000000-0000-0000-0000-000000000001"


def setup(monkeypatch, *, denied=False, with_context=True):
    from krim_agent.sandbox import bindings
    from krim_agent.sandbox.operations import SandboxOperations

    active, entries, effects = [], [], []
    generation = 0

    async def project(actor, project_id, *, write):
        assert actor == LOCAL and project_id == PROJECT and write
        return {"generation": generation}

    async def snapshot(run_id):
        assert run_id == "root"
        return SimpleNamespace(run=SimpleNamespace(stop_requested=False, status="running"))

    async def binding(service, actor, session_id):
        assert actor == LOCAL and session_id == "session"
        return {"project_id": PROJECT, "revision": 1}

    @asynccontextmanager
    async def resources(invocation, spec, parsed, context):
        assert context.startup_gate is None
        assert CURRENT.get().invocation == invocation == _CALL.get().invocation
        assert spec.name == invocation.name and spec.fingerprint == invocation.tool_hash
        assert parsed.expected_generation == generation
        assert not active
        entries.append(invocation)
        if denied:
            raise ServiceError("permission_denied", 403)
        active.append(invocation.call_id)
        try:
            yield
        finally:
            active.pop()

    async def execute(self, invocation, values, context):
        nonlocal generation
        assert active == [invocation.call_id]
        assert _CALL.get().invocation == invocation == CURRENT.get().invocation
        assert context.scope is CURRENT.get()
        effects.append(values.path)
        generation += 1
        return {"executor_started": True, "exit_code": 0, "code": None}

    monkeypatch.setattr(bindings, "read_binding", binding)
    monkeypatch.setattr(SandboxOperations, "execute", execute)
    service = SimpleNamespace(
        project=project, store=SimpleNamespace(snapshot=snapshot), resource_effect_scope=resources,
    )
    caller = SimpleNamespace(
        scope=SimpleNamespace(actor=LOCAL, session_id="session", workspace_id="local"),
        tree={"project_id": PROJECT},
    )
    outer = Invocation("root", "merge", "span", 0, "workspace_integrate", "{}", "a" * 64)
    context = ToolContext(None, None, None) if with_context else None
    port = ApprovedIntegrationPort(service, caller, outer, lambda: None, context=context)
    return port, outer, active, entries, effects


async def test_each_integrated_file_uses_its_own_bound_effect(monkeypatch):
    port, outer, active, entries, effects = setup(monkeypatch)
    task = asyncio.current_task()
    runtime = SimpleNamespace(tasks={"root": task}, closed=False, _cancelled=set())
    with _producing(runtime, "root", task):
        await port.write(PROJECT, "one.py", "one")
        await port.write(PROJECT, "two.py", "two")
    assert effects == ["one.py", "two.py"] and active == []
    assert len({entry.call_id for entry in entries}) == 2
    assert all(entry.call_id != outer.call_id for entry in entries)
    assert all(entry.tool_hash != outer.tool_hash for entry in entries)
    assert CURRENT.get() is None and _CALL.get() is None


async def test_resource_rejection_precedes_integration_mutation(monkeypatch):
    port, _, active, entries, effects = setup(monkeypatch, denied=True)
    with _producing(object(), "root", asyncio.current_task()):
        with pytest.raises(ServiceError, match="permission_denied"):
            await port.write(PROJECT, "one.py", "one")
    assert len(entries) == 1 and effects == active == []
    assert CURRENT.get() is None and _CALL.get() is None


async def test_configured_resource_hook_requires_original_tool_context(monkeypatch):
    port, _, active, entries, effects = setup(monkeypatch, with_context=False)
    with pytest.raises(ServiceError, match="workspace_contract_required"):
        await port.write(PROJECT, "one.py", "one")
    assert entries == effects == active == []
