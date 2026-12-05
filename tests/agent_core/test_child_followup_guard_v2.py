"""Follow-up guard over real task/activation rows, including queued COMMIT replay.

This is a transaction-unit test. The parent source resolver is an injected
boundary here; the full peer/grant chain is covered by the host integration
fixture rather than being claimed by these exact replay regressions.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import create_async_engine
from test_child_facts_adapters_v2 import real_facts

from krim_agent.collaboration.execution.child_followup_guard import check_followup_in_transaction
from krim_agent.collaboration.execution.source_views import ChildWorkspaceFacts
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.security import Membership, PrincipalContext
from krim_agent.storage.models import metadata, runs, sessions, turns
from krim_agent.storage.subagent_models import (
    subagent_activations,
    subagent_members,
    subagent_tasks,
    subagent_trees,
)


@asynccontextmanager
async def guard_world(tmp_path):
    facts = await real_facts(tmp_path, "shared_read_only")
    actor = PrincipalContext("owner", 1, (Membership(workspace_id="workspace"),))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: metadata.create_all(sync, tables=[
            runs, sessions, turns, subagent_trees, subagent_members,
            subagent_activations, subagent_tasks,
        ]))
        await conn.execute(insert(sessions).values(
            id="session", workspace_id="workspace", owner_id="owner", create_key="session",
            request_hash="a" * 64, title="parent", target_key="target-development", target={},
            context_policy={}, revision=1, status="open", dispatch_paused=False, created_at=1.0,
        ))
        await conn.execute(insert(runs).values(
            id="parent-run", request_key="parent-run", request_hash="a" * 64,
            request={}, target={}, status="running", trace_id="a" * 32,
            root_span_id="a" * 16, created_at=1.0, stop_requested=False,
        ))
        await conn.execute(insert(turns).values(
            id="parent-turn", session_id="session", workspace_id="workspace", owner_id="owner",
            request_key="parent-turn", request_hash="a" * 64, text="work", status="running",
            ordinal=1, accepted_revision=1, run_id="parent-run", projection_version="test/1",
            created_at=1.0,
        ))
        await conn.execute(insert(subagent_trees).values(
            id="tree", session_id="session", root_turn_id="parent-turn", root_run_id="parent-run",
            workspace_id="workspace", owner_id="owner", project_id=facts.source_view.project_id,
            request_key="tree", request_hash="a" * 64, input_version=1, revision=1,
            status="open", notify_cursor=0, created_at=1.0,
        ))
        for identifier, parent, role, depth in (("parent", None, "root", 0),
                                                ("child", "parent", "agent", 1)):
            await conn.execute(insert(subagent_members).values(
                id=identifier, tree_id="tree", parent_id=parent, path="lead" + "/child" * depth,
                role=role, provider="sdk_session", profile="worker", provider_version="1",
                profile_version="1", depth=depth, status="active", inbox_cursor=0,
                notify_cursor=0, revision=1, request_key=identifier,
                request_hash="a" * 64, created_at=1.0,
            ))
        await conn.execute(insert(subagent_activations).values(
            id="activation", agent_id="child", tree_id="tree", instance=1, status="resident",
            provider_version="1", created_at=1.0,
        ))
        for identifier, ordinal, status in (("old-task", 1, "completed"),
                                             ("new-task", 2, "accepted")):
            body = {"child_workspace": facts.model_dump(mode="json"),
                    "profile_snapshot": {"provider": "sdk_session",
                                         "workspace": "shared_read_only"},
                    "text": identifier}
            await conn.execute(insert(subagent_tasks).values(
                id=identifier, agent_id="child", tree_id="tree", ordinal=ordinal,
                status=status, run_id=None, parent_run_id="parent-run", source_version=1,
                provider_version="1", profile_version="1", input=body,
                input_hash=fingerprint(body), request_key=identifier, request_hash="a" * 64,
                revision=1, input_closed=False, created_at=float(ordinal),
            ))
        await conn.execute(update(subagent_members).where(subagent_members.c.id == "child").values(
            current_task_id="new-task",
        ))
    state = {"actor": actor, "source": facts.source_view, "checks": 0}

    class Host:
        execution = SimpleNamespace(collaboration=SimpleNamespace(
            resolve_principal=lambda principal_id: state["actor"],
        ))

        def _available(self):
            return None

        async def _parent(self, conn, scope, *, active):
            assert active is False and scope.run_id == "parent-run"
            state["checks"] += 1
            return None, None, None, state["source"]

    caller = SimpleNamespace(member={"agent_id": "parent"}, tree={"tree_id": "tree"},
                             scope=SimpleNamespace(actor=actor, check=lambda: None))
    target = {"agent_id": "child", "tree_id": "tree"}
    try:
        async with engine.begin() as conn:
            yield SimpleNamespace(conn=conn, host=Host(), facts=facts, caller=caller,
                                  target=target, state=state)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_queued_new_task_without_run_can_confirm_exact_persisted_facts(tmp_path):
    async with guard_world(tmp_path) as world:
        await check_followup_in_transaction(
            world.host, world.conn, caller=world.caller, target=world.target,
            facts=world.facts, replay=True, task_id="new-task",
        )
        assert world.state["checks"] == 1


@pytest.mark.asyncio
async def test_replay_does_not_reselect_latest_old_task_or_recapture_snapshot(tmp_path):
    async with guard_world(tmp_path) as world:
        await check_followup_in_transaction(
            world.host, world.conn, caller=world.caller, target=world.target,
            facts=world.facts, replay=False,
        )
        changed = ChildWorkspaceFacts.model_validate({
            **world.facts.model_dump(mode="python"),
            "target_view": {**world.facts.target_view.model_dump(mode="python"),
                            "id": "other-copy"},
        })
        with pytest.raises(ServiceError, match="facts_corrupt"):
            await check_followup_in_transaction(
                world.host, world.conn, caller=world.caller, target=world.target,
                facts=changed, replay=True, task_id="new-task",
            )


@pytest.mark.asyncio
async def test_replay_rejects_stale_activation_and_revoked_generation(tmp_path):
    async with guard_world(tmp_path) as world:
        await world.conn.execute(update(subagent_activations).values(status="released"))
        with pytest.raises(ServiceError, match="permission_denied"):
            await check_followup_in_transaction(
                world.host, world.conn, caller=world.caller, target=world.target,
                facts=world.facts, replay=True, task_id="new-task",
            )
        await world.conn.execute(update(subagent_activations).values(status="resident"))
        world.state["actor"] = replace(world.state["actor"], generation=2)
        with pytest.raises(ServiceError, match="permission_denied"):
            await check_followup_in_transaction(
                world.host, world.conn, caller=world.caller, target=world.target,
                facts=world.facts, replay=True, task_id="new-task",
            )


@pytest.mark.asyncio
async def test_replay_rejects_wrong_task_and_parent_source_change(tmp_path):
    async with guard_world(tmp_path) as world:
        with pytest.raises(ServiceError, match="facts_corrupt"):
            await check_followup_in_transaction(
                world.host, world.conn, caller=world.caller, target=world.target,
                facts=world.facts, replay=True, task_id="not-this-task",
            )
        world.state["source"] = world.facts.source_view.model_copy(update={"id": "changed-view"})
        with pytest.raises(ServiceError, match="target_binding_changed"):
            await check_followup_in_transaction(
                world.host, world.conn, caller=world.caller, target=world.target,
                facts=world.facts, replay=True, task_id="new-task",
            )
