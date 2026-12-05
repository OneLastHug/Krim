"""File-only child projection preserves the native tool pipeline."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from test_subagent_isolated_tools import _base_registry, _invocation

from krim_agent.contracts import ServiceError, parse_json
from krim_agent.subagents.child_tools import _path, child_view_executor
from krim_agent.tools.executor import ToolContext, ToolExecutor
from krim_agent.tools.pipeline import _CALL, CURRENT, Scope, _producing


@pytest.mark.asyncio
@pytest.mark.parametrize("writable", [False, True])
async def test_child_registry_projects_only_allowed_file_tools(writable):
    captured = []
    base = ToolExecutor(_base_registry(captured), None)
    checks = []

    async def recheck():
        checks.append("live")

    directory = ".krim/subagent-workspaces/child"
    facts = SimpleNamespace(
        target_view=SimpleNamespace(directory=directory, access="write" if writable else "read"),
        assignment=SimpleNamespace(mode="isolated_write" if writable else "shared_read_only"),
        identity="a" * 64,
    )
    child = child_view_executor(base, facts, recheck)
    names = {spec.name for spec, _ in child.registry._frozen}
    assert names == ({"read", "list", "find", "search", "write", "edit"}
                     if writable else {"read", "list", "find", "search"})
    assert "shell" not in names and "browser_action" not in names
    spec = child.registry.get("read")
    invocation = _invocation("read", {"path": "sentinel.txt"}, spec.fingerprint)
    assert spec.scoped_executor is not None
    result = await spec.scoped_executor(
        invocation, spec.parameters.model_validate({"path": "sentinel.txt"}), object(),
    )
    assert result["path"] == directory + "/sentinel.txt"
    assert captured[0][2].path == directory + "/sentinel.txt"
    assert checks == ["live", "live"]
    other = child_view_executor(base, replace_facts(facts, "b" * 64), recheck)
    assert other.registry.get("read").fingerprint != spec.fingerprint


def replace_facts(facts, identity):
    return SimpleNamespace(**{**vars(facts), "identity": identity})


@pytest.mark.parametrize("path", ["../x", "/x", "a/../x", ".krim/x", ".git/config", "a\\x"])
def test_child_projection_rejects_escape_and_managed_path(path):
    with pytest.raises(ServiceError):
        _path(path, ".krim/subagent-workspaces/child")


@pytest.mark.asyncio
async def test_child_executor_stops_after_revoke_before_native_file_read():
    captured = []
    base = ToolExecutor(_base_registry(captured), None)

    async def revoked():
        raise ServiceError("permission_denied", 403)

    facts = SimpleNamespace(
        target_view=SimpleNamespace(directory=".krim/subagent-workspaces/parent", access="read"),
        assignment=SimpleNamespace(mode="shared_read_only"), identity="a" * 64,
    )
    child = child_view_executor(base, facts, revoked)
    spec = child.registry.get("read")
    invocation = _invocation("read", {"path": "sentinel.txt"}, spec.fingerprint)
    with pytest.raises(ServiceError, match="permission_denied"):
        await spec.scoped_executor(
            invocation, spec.parameters.model_validate({"path": "sentinel.txt"}), object(),
        )
    assert not captured


@pytest.mark.asyncio
async def test_real_admission_projects_policy_and_resource_effect_scope():
    captured = []
    seen = []

    async def policy(invocation):
        assert CURRENT.get().invocation == invocation
        seen.append(("policy", invocation))
        return "allow"

    @asynccontextmanager
    async def effects(invocation, spec, parsed, context):
        assert _CALL.get().invocation == invocation
        assert CURRENT.get().invocation == invocation
        assert spec.fingerprint == invocation.tool_hash
        assert parsed.path == ".krim/subagent-workspaces/child/sentinel.txt"
        seen.append(("lease", invocation))
        yield

    async def recheck():
        return None

    async def emit(*args, **kwargs):
        return SimpleNamespace()

    async def approve(*args):
        pytest.fail("read needs no approval")

    base = ToolExecutor(_base_registry(captured), policy, effect_scope=effects)
    facts = SimpleNamespace(
        target_view=SimpleNamespace(directory=".krim/subagent-workspaces/child", access="read"),
        assignment=SimpleNamespace(mode="shared_read_only"), identity="a" * 64,
    )
    child = child_view_executor(base, facts, recheck)
    spec = child.registry.get("read")
    invocation = _invocation("read", {"path": "sentinel.txt"}, spec.fingerprint)
    frame = object()
    scope = Scope(frame=frame, access=frame, operations=frame, check=lambda: None,
                  initial_deadline=0.0, invocation=invocation)
    context = ToolContext(emit, approve, 5.0, lambda: None, scope, 5.0)
    admission = await child.admit(invocation, context, timeout_seconds=None)
    assert admission.decision == "allow"
    assert admission.parsed.path == "sentinel.txt"
    token = CURRENT.set(scope)
    try:
        with _producing(object(), invocation.run_id, asyncio.current_task()):
            result = await child.execute(invocation, context, admission)
    finally:
        CURRENT.reset(token)
    assert result.status == "ok", result
    assert any(kind == "lease" for kind, _ in seen)
    assert parse_json(seen[0][1].arguments_json)["path"] == (
        ".krim/subagent-workspaces/child/sentinel.txt"
    )


@pytest.mark.asyncio
async def test_confirmed_write_keeps_result_then_fences_after_revoke():
    captured = []
    checks = 0

    async def recheck():
        nonlocal checks
        checks += 1
        if checks >= 2:
            raise ServiceError("permission_denied", 403)

    base = ToolExecutor(_base_registry(captured), None)
    facts = SimpleNamespace(
        target_view=SimpleNamespace(directory=".krim/subagent-workspaces/child", access="write"),
        assignment=SimpleNamespace(mode="isolated_write"), identity="a" * 64,
    )
    child = child_view_executor(base, facts, recheck)
    spec = child.registry.get("write")
    invocation = _invocation("write", {"path": "value.txt", "content": "done"}, spec.fingerprint)
    parsed = spec.parameters.model_validate({"path": "value.txt", "content": "done"})
    result = await spec.scoped_executor(invocation, parsed, object())
    assert result["ok"] is True
    assert len(captured) == 1
    with pytest.raises(ServiceError, match="permission_denied"):
        await spec.scoped_executor(invocation, parsed, object())
    assert len(captured) == 1
