"""Peer bootstrap completes registration before the existing SDK may sample."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from krim_agent.config import Settings
from krim_agent.context.types import ContextPolicy, ContextSnapshot, SessionContext
from krim_agent.contracts import Message, ServiceError, encoded, parse_json
from krim_agent.runtime.contracts import ExecutionBudget
from krim_agent.runtime.sdk_loop import DevelopmentRunScope, DevelopmentSDKLoop
from krim_agent.subagents.workspace import WorkspaceAssignment, workspace_directory
from krim_agent.tools.core import Invocation

DIRECTORY = workspace_directory("peer-sdk")
ASSIGNMENT = WorkspaceAssignment(
    mode="isolated_write", agent_id="peer-sdk", source_project_id="project",
    workspace_project_id="project", directory=DIRECTORY,
    baseline_fingerprint="0" * 64, input_version=1,
)


def intent(phase: str = "pending") -> Any:
    return SimpleNamespace(
        phase=phase, assignment=ASSIGNMENT, baseline=object(), preparation_id="prep",
        grant_context_key="authority", environment=SimpleNamespace(environment_revision="env"),
    )


class Store:
    def __init__(self) -> None:
        self.context = SessionContext(
            workspace_id="local", session_id="session", turn_id="turn",
            context=ContextSnapshot(
                messages=(Message(role="user", content="work"),), sources=(),
                policy=ContextPolicy(), tool_fingerprint="tools", builder_fingerprint="builder",
                input_bytes=4, estimated_tokens=1, source_fingerprint="source",
            ),
        )

    async def snapshot(self, run_id: str) -> Any:
        return SimpleNamespace(
            session_context=self.context,
            run=SimpleNamespace(status="running", stop_requested=False),
            request=SimpleNamespace(text="work"), events=[], target={},
        )


def loop_for(store: Any, *, lookup: Any, prepared: Any, complete: Any, project: Any = None) -> Any:
    async def scope(run_id: str, check: Any, budget: Any) -> Any:
        check()
        return DevelopmentRunScope(object(), SimpleNamespace(run_id=run_id), None)

    async def cleanup(run_id: str) -> None:
        return None

    return DevelopmentSDKLoop(
        store, object(), object(), Settings(development_history_compaction=False),
        resolve_scope=scope, repositories=SimpleNamespace(operations=object()),
        cleanup_run=cleanup, descriptor={}, approval_projection=project,
        workspace_intent=lookup, workspace_prepared=prepared,
        complete_workspace_preparation=complete,
    )


@pytest.mark.parametrize("phase", ["pending", "ready"])
async def test_peer_is_registered_before_relocation_and_sdk(monkeypatch, phase):
    import krim_agent.runtime.sdk_loop as module

    order = []
    selected = intent(phase)
    snapshot = SimpleNamespace(
        assignment=selected.assignment, baseline=selected.baseline,
        authority_key=selected.grant_context_key, environment_revision="env",
    )

    async def lookup(run_id):
        order.append("intent")
        return selected

    async def prepared(run_id):
        order.append("ready")
        return snapshot

    async def complete(run_id):
        order.append("register")
        return snapshot

    async def bootstrap(**kwargs):
        assert kwargs["executor"] is original
        assert kwargs["task_id"] == "prep"
        assert kwargs["assignment"] == ASSIGNMENT
        order.append("bootstrap")

    original, derived = object(), SimpleNamespace(registry=SimpleNamespace(schemas=lambda: []))

    def relocate(executor, directory):
        assert executor is original and directory == DIRECTORY
        order.append("relocate")
        return derived

    async def execute(plan):
        assert plan.executor is derived
        order.append("sdk")

    monkeypatch.setattr(module, "prepare_isolated_workspace", bootstrap)
    monkeypatch.setattr(module, "isolated_executor", relocate)
    monkeypatch.setattr(module, "execute_sdk", execute)
    loop = loop_for(Store(), lookup=lookup, prepared=prepared, complete=complete)
    runtime = SimpleNamespace(executor=original, _registry_hash=None)
    await loop.run(
        "run", object(), execution_budget=ExecutionBudget(None),
        executor=original, run_tools=runtime,
    )
    assert order == (["intent", "bootstrap", "register", "relocate", "sdk"]
                     if phase == "pending" else ["intent", "ready", "relocate", "sdk"])
    assert runtime.executor is derived and runtime._registry_hash is not None


@pytest.mark.parametrize("failure", ["register", "assignment", "authority", "environment"])
async def test_failed_or_drifted_registration_never_samples(monkeypatch, failure):
    import krim_agent.runtime.sdk_loop as module

    selected = intent()

    async def lookup(run_id):
        return selected

    async def complete(run_id):
        if failure == "register":
            raise ServiceError("permission_denied", 403)
        return SimpleNamespace(
            assignment=None if failure == "assignment" else selected.assignment,
            baseline=selected.baseline,
            authority_key="changed" if failure == "authority" else selected.grant_context_key,
            environment_revision="changed" if failure == "environment" else "env",
        )

    async def bootstrap(**kwargs):
        return None

    async def never(*args, **kwargs):
        pytest.fail("A failed preparation must not reach the model")

    monkeypatch.setattr(module, "prepare_isolated_workspace", bootstrap)
    monkeypatch.setattr(module, "execute_sdk", never)
    loop = loop_for(Store(), lookup=lookup, prepared=never, complete=complete)
    with pytest.raises(ServiceError):
        await loop.run("run", object(), execution_budget=ExecutionBudget(None))


async def test_peer_bootstrap_approval_stays_at_project_root():
    selected = intent()
    seen = []

    async def lookup(run_id):
        return selected

    async def never(*args):
        pytest.fail("Pending bootstrap has no prepared workspace or SDK checkpoint")

    async def bootstrap_projection(invocation, data, value):
        assert value is selected
        seen.append(invocation)
        return {**data, "workspace": {"phase": "prepare", "cwd": "."}}

    loop = loop_for(Store(), lookup=lookup, prepared=never, complete=never, project=never)
    loop.bootstrap_approval_projection = bootstrap_projection
    invocation = Invocation(
        run_id="run", call_id="bootstrap-run", span_id="span", step_index=0,
        name="shell", arguments_json=encoded({"command": "fixed"}), tool_hash="0" * 64,
    )
    projected = await loop.development_approval_projection(invocation, {"name": "shell"})
    assert seen == [invocation]
    assert parse_json(seen[0].arguments_json) == {"command": "fixed"}
    assert projected["workspace"] == {"phase": "prepare", "cwd": "."}


@pytest.mark.parametrize("repaired", [False, True])
async def test_terminal_pending_is_settled_before_recovery_lookup(monkeypatch, repaired):
    import krim_agent.runtime.sdk_loop as module

    selected = intent("pending")
    order = []
    original = SimpleNamespace(registry=SimpleNamespace(schemas=lambda: []))
    ready = SimpleNamespace(
        assignment=selected.assignment, baseline=selected.baseline,
        authority_key=selected.grant_context_key, environment_revision="env",
    )

    async def lookup(run_id):
        order.append("intent")
        if selected.phase == "pending":
            selected.phase = "unknown"  # a terminal old Run, unsettled callback
        # Production returns immutable, separately loaded intent snapshots.
        return SimpleNamespace(**vars(selected))

    async def recover(run_id):
        order.append("recovery")
        assert selected.phase == "unknown"
        if repaired:
            selected.phase = "ready"
            return None
        return {"original_run_id": "old-run"}

    async def prepared(run_id):
        order.append("ready")
        return ready

    async def facts(run_id):
        return {"classification": "unknown", "replay_forbidden": True}

    async def execute(plan):
        assert plan.executor is original
        order.append("sdk")

    async def no_bootstrap(**kwargs):
        pytest.fail("An old bootstrap must not be dispatched again")

    monkeypatch.setattr(module, "prepare_isolated_workspace", no_bootstrap)
    monkeypatch.setattr(module, "isolated_executor", lambda executor, directory: executor)
    monkeypatch.setattr(module, "execute_sdk", execute)
    loop = loop_for(Store(), lookup=lookup, prepared=prepared, complete=no_bootstrap)
    loop.peer_workspace_recovery = recover
    loop.peer_workspace_facts = facts
    runtime = SimpleNamespace(executor=original, _registry_hash=None, visible=None)
    await loop.run("run", object(), execution_budget=ExecutionBudget(None),
                   executor=original, run_tools=runtime)
    assert order == (["intent", "recovery", "intent", "ready", "sdk"]
                     if repaired else ["intent", "recovery", "sdk"])


async def test_pending_peer_cannot_project_an_arbitrary_tool():
    async def lookup(run_id):
        return intent()

    async def never(*args):
        pytest.fail("An arbitrary pending tool must not reach display or execution")

    loop = loop_for(Store(), lookup=lookup, prepared=never, complete=never, project=never)
    invocation = Invocation(
        run_id="run", call_id="model-call", span_id="span", step_index=0,
        name="write", arguments_json=encoded({"path": "app.py"}), tool_hash="0" * 64,
    )
    with pytest.raises(ServiceError, match="workspace_contract_required"):
        await loop.development_approval_projection(invocation, {"name": "write"})
