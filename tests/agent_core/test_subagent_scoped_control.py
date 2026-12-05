"""Exact child control freezes real rows and never reaches a sibling activation."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import insert, select, update
from test_subagent_api import WORKSPACE, client_for, seed_tree
from test_subagent_scoped_history import started

from krim_agent.contracts import ServiceError
from krim_agent.security import LOCAL, Membership, PrincipalContext
from krim_agent.sessions.types import SessionCreate
from krim_agent.storage.interaction_models import interaction_requests
from krim_agent.storage.models import runs
from krim_agent.storage.subagent_models import subagent_activations
from krim_agent.subagents.scoped import ScopedSubagents
from krim_agent.subagents.scoped_control import (
    ChildHandle,
    control_domain,
    interactions,
    require_handle,
)
from krim_agent.subagents.storage import SubagentStore
from krim_agent.subagents.types import AcceptSpawn, ReserveAgent


async def none() -> None:
    return None


@pytest.mark.asyncio
async def test_interrupt_freezes_descendants_and_pending_without_touching_sibling(tmp_path: Path):
    async with client_for(tmp_path / "stop.sqlite") as (app, _):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-stop",
                title="stop",
                target_key="target-http",
            ),
        )
        tree, member, task, lead_id = await seed_tree(app, session.id)
        repo = SubagentStore(app.store)
        aid = member["agent"]["agent_id"]
        run = await started(app, tree, member, task["task_id"], "stop-parent")
        descendants = []
        for name, parent in (("research.deep", aid), ("sibling", lead_id)):
            reserved = await repo.reserve_agent(
                ReserveAgent(
                    tree_id=tree["tree_id"],
                    path=name,
                    provider="sdk_session",
                    profile="worker",
                    provider_version="v1",
                    profile_version="p1",
                    parent_id=parent,
                    request_key="stop-" + name,
                )
            )
            accepted = await repo.accept_spawn(
                AcceptSpawn(
                    agent_id=reserved["agent"]["agent_id"],
                    activation_id=reserved["activation"]["activation_id"],
                    input={"text": name},
                    parent_run_id=run,
                )
            )
            child_run = await started(app, tree, reserved, accepted["task_id"], "stop-" + name)
            descendants.append((reserved, child_run))
        child, child_run = descendants[0]
        sibling, sibling_run = descendants[1]
        requests = []

        async def waiting(conn: Any):
            for rid in (run, child_run, sibling_run):
                identity = str(uuid.uuid4())
                requests.append(identity)
                await conn.execute(
                    insert(interaction_requests).values(
                        id=identity,
                        session_id=session.id,
                        workspace_id="local",
                        owner_id="local",
                        turn_id="test-turn",
                        run_id=rid,
                        request_key="wait-" + rid,
                        kind="user_input",
                        status="pending",
                        revision=1,
                        mode_revision=0,
                        payload={"questions": []},
                        response=None,
                        created_at=time.time(),
                        updated_at=time.time(),
                    )
                )

        await app.store.work_write(waiting, none)
        reader = ScopedSubagents(app, LOCAL, "local", session.id, aid)
        scope = await reader.scope()
        handle = ChildHandle(
            fence=scope["fence"], activation_id=scope["activation_id"], task_id=scope["task_id"]
        )
        cancelled, disposed = [], []

        async def cancel(rid):
            cancelled.append(rid)

        async def dispose(identity):
            disposed.append(identity)
            return {"activation_id": identity, "released": False}

        async def publish(identity):
            return None

        async def authorize(*args, **kwargs):
            await app.sessions.get(LOCAL, "local", session.id, write=True)

        domain = SimpleNamespace(
            authorize_session=authorize,
            repository=repo,
            store=app.store,
            _lock=app.subagents._lock,
            budgets=app.subagents.budgets,
            runtime=SimpleNamespace(cancel_delegate=cancel),
            dispose=dispose,
            wakeups=SimpleNamespace(publish=publish),
        )

        async def guard(conn):
            await require_handle(reader, conn, handle)

        result = await control_domain(
            domain,
            LOCAL,
            "local",
            session.id,
            aid,
            action="interrupt",
            activation_id=handle.activation_id,
            task_id=handle.task_id,
            guard=guard,
        )
        assert result["interrupted"]
        assert set(cancelled) == {run, child_run}
        assert sibling_run not in cancelled
        assert set(disposed) == {handle.activation_id, child["activation"]["activation_id"]}

        async def verify(conn):
            states = dict(
                (
                    await conn.execute(
                        select(runs.c.id, runs.c.stop_requested).where(
                            runs.c.id.in_((run, child_run, sibling_run)),
                        )
                    )
                ).all()
            )
            pending = dict(
                (
                    await conn.execute(
                        select(interaction_requests.c.id, interaction_requests.c.status)
                    )
                ).all()
            )
            return states, pending

        states, pending = await app.store.work_read(verify)
        assert states == {run: True, child_run: True, sibling_run: False}
        assert [pending[key] for key in requests] == ["cancelled", "cancelled", "pending"]
        # Reading cannot restore an activation closed by interruption.
        after = await reader.scope()
        assert after["capabilities"]["write"] is False
        with pytest.raises(ServiceError):
            await app.store.work_read(guard)
        assert (await repo.get_agent(sibling["agent"]["agent_id"]))["status"] == "active"


@pytest.mark.asyncio
async def test_write_membership_does_not_grant_approval_and_run_questions_are_scoped(
    tmp_path: Path,
):
    async with client_for(tmp_path / "approve.sqlite") as (app, _):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-approve",
                title="approve",
                target_key="target-http",
            ),
        )
        tree, member, task, _ = await seed_tree(app, session.id)
        run = await started(app, tree, member, task["task_id"], "approve-parent")
        actor = PrincipalContext(
            "local", 1, (Membership(workspace_id="local", approve=False),), True
        )
        reader = ScopedSubagents(app, actor, "local", session.id, member["agent"]["agent_id"])
        scope = await reader.scope(run)
        assert scope["capabilities"] == {"read": True, "write": True, "approve": False}
        handle = ChildHandle(
            fence=scope["fence"], activation_id=scope["activation_id"], task_id=scope["task_id"]
        )
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.store.work_read(
                lambda conn: require_handle(
                    reader,
                    conn,
                    handle,
                    run_id=run,
                    operation="approve",
                )
            )

        async def create(conn):
            for rid in (run, "other-run"):
                await conn.execute(
                    insert(interaction_requests).values(
                        id=str(uuid.uuid4()),
                        session_id=session.id,
                        workspace_id="local",
                        owner_id="local",
                        turn_id="test-turn",
                        run_id=rid,
                        request_key="question-" + rid,
                        kind="user_input",
                        status="pending",
                        revision=1,
                        mode_revision=0,
                        payload={"questions": []},
                        response=None,
                        created_at=time.time(),
                        updated_at=time.time(),
                    )
                )

        await app.store.work_write(create, none)
        questions = await interactions(reader, run)
        assert len(questions["pending"]) == 1
        assert questions["pending"][0]["run_id"] == run


@pytest.mark.asyncio
async def test_activation_history_two_instances_and_stale_fence(tmp_path: Path):
    async with client_for(tmp_path / "activations.sqlite") as (app, client):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="two-instances",
                title="activations",
                target_key="target-http",
            ),
        )
        _, member, _, _ = await seed_tree(app, session.id)
        aid = member["agent"]["agent_id"]
        reader = ScopedSubagents(app, LOCAL, "local", session.id, aid)
        old = await reader.scope()

        async def release(conn):
            await conn.execute(
                update(subagent_activations)
                .where(
                    subagent_activations.c.id == old["activation_id"],
                )
                .values(status="released")
            )

        await app.store.work_write(release, none)
        await SubagentStore(app.store).begin_activation(
            aid, provider_version="v1", expected_instance=1
        )
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{aid}"
        page = (await client.get(base + "/history/activations", params={"limit": 1})).json()
        assert page["activations"][0]["instance"] == 1
        next_page = (
            await client.get(base + "/history/activations", params={"cursor": page["next_cursor"]})
        ).json()
        assert next_page["activations"][0]["instance"] == 2
        handle = ChildHandle(
            fence=old["fence"], activation_id=old["activation_id"], task_id=old["task_id"]
        )
        with pytest.raises(ServiceError):
            await app.store.work_read(lambda conn: require_handle(reader, conn, handle))
